"""Prepare a local-only Fluent event endpoint for a future permitted launch.

Planning uses the authenticated IPC caller's Windows token and never writes to
the student's profile. Applying runs as that user, immediately before launching.
No server-info contents are read here and no Fluent process is started/contacted.
The host must additionally bind the endpoint's listening PID to its native job.

SHGetFolderPath token semantics:
https://learn.microsoft.com/en-us/windows/win32/api/shlobj_core/nf-shlobj_core-shgetfolderpathw
Fluent's documented -sifile option:
https://fluent.docs.pyansys.com/version/stable/user_guide/session/launching_ansys_fluent.html
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import stat
import uuid

import psutil
import pywintypes
import win32api
import win32con
import win32file
import win32security
from win32com.shell import shell, shellcon


MAX_SERVER_INFO_BYTES = 4096
_REPARSE_POINT = 0x400
_PRIVATE_RIGHTS = 0x1F01FF


class ObservationPlanError(ValueError):
    """The endpoint cannot safely be prepared; messages never include secrets."""


def _arguments(arguments):
    if not isinstance(arguments, (tuple, list)) or not arguments or not all(
            isinstance(item, str) and "\x00" not in item for item in arguments):
        raise ObservationPlanError("invalid_launch_arguments")
    return list(arguments)


def _digest(arguments):
    return hashlib.sha256(json.dumps(arguments, ensure_ascii=False,
        separators=(",", ":")).encode("utf-8")).hexdigest()


def _grant(value):
    try:
        text = str(value)
        parsed = uuid.UUID(text)
        if text not in (parsed.hex, str(parsed)):
            raise ValueError()
        return text, parsed.hex
    except (TypeError, ValueError, AttributeError):
        raise ObservationPlanError("invalid_launch_grant") from None


def _user_context(pid=None):
    """Resolve a real Windows profile, never service/global environment vars."""
    process = token = None
    try:
        process = win32api.OpenProcess(0x1000, False, pid) if pid is not None else win32api.GetCurrentProcess()
        token = win32security.OpenProcessToken(process,
            win32con.TOKEN_QUERY | win32con.TOKEN_IMPERSONATE | win32con.TOKEN_DUPLICATE)
        sid = win32security.ConvertSidToStringSid(
            win32security.GetTokenInformation(token, win32security.TokenUser)[0])
        win32security.ImpersonateLoggedOnUser(token)
        try:
            folder = shell.SHGetFolderPath(0, shellcon.CSIDL_LOCAL_APPDATA, token, 0)
        finally:
            win32security.RevertToSelf()
        cwd = psutil.Process(pid).cwd() if pid is not None else os.getcwd()
        return {"owner_sid": sid, "local_app_data": str(Path(folder)), "cwd": cwd}
    finally:
        if token is not None:
            token.Close()
        if process is not None and pid is not None:
            process.Close()


def _absolute(path):
    filename = Path(path)
    if not filename.is_absolute() or "\x00" in str(filename):
        raise ObservationPlanError("endpoint_path_invalid")
    return filename


def _ancestry(path, *, allow_missing=False):
    """lstat each directory without resolving symlinks or junctions first."""
    path = _absolute(path)
    for current in [*reversed(path.parents), path]:
        try:
            properties = current.lstat()
        except FileNotFoundError:
            if allow_missing:
                return
            raise ObservationPlanError("endpoint_parent_missing") from None
        if not stat.S_ISDIR(properties.st_mode):
            raise ObservationPlanError("endpoint_parent_not_directory")
        if stat.S_ISLNK(properties.st_mode) or getattr(properties, "st_file_attributes", 0) & _REPARSE_POINT:
            raise ObservationPlanError("endpoint_reparse_point")


def _owner_sid(path):
    descriptor = win32security.GetNamedSecurityInfo(str(path), win32security.SE_FILE_OBJECT,
        win32security.OWNER_SECURITY_INFORMATION)
    return win32security.ConvertSidToStringSid(descriptor.GetSecurityDescriptorOwner())


def _sifile(arguments):
    values = []
    for index, argument in enumerate(arguments[1:], 1):
        folded = argument.casefold()
        if folded == "-sifile":
            if index + 1 >= len(arguments) or arguments[index + 1].startswith("-"):
                raise ObservationPlanError("existing_sifile_invalid")
            values.append(arguments[index + 1])
        elif folded.startswith("-sifile="):
            values.append(argument.split("=", 1)[1])
        elif folded.startswith("-sifile"):
            raise ObservationPlanError("existing_sifile_invalid")
    if len(values) > 1:
        raise ObservationPlanError("existing_sifile_duplicate")
    if not values:
        return None
    value = values[0]
    if len(value) >= 2 and value[0] == value[-1] == '"':
        value = value[1:-1]
    if not value or "\x00" in value:
        raise ObservationPlanError("existing_sifile_invalid")
    return value


def _reuse_path(value, context):
    root = _absolute(context["local_app_data"])
    filename = Path(value)
    if filename.drive and not filename.is_absolute():
        raise ObservationPlanError("existing_sifile_invalid")
    if not filename.is_absolute():
        filename = _absolute(context["cwd"]) / filename
    # abspath is lexical: no symlink is followed before ancestry is checked.
    filename = Path(os.path.abspath(filename))
    if not filename.is_relative_to(root):
        # Windows TEMP commonly spells the username with its 8.3 alias.  Expand
        # only the trusted profile prefix, never resolve an untrusted junction.
        try:
            short_root = Path(win32api.GetShortPathName(str(root)))
            if filename.is_relative_to(short_root):
                filename = root / filename.relative_to(short_root)
        except pywintypes.error:
            pass
    if filename == root or not filename.is_relative_to(root):
        raise ObservationPlanError("existing_sifile_outside_profile")
    if any(re.search(r'[<>:"|?*\x00-\x1f]', part) or part.endswith((".", " "))
            or re.fullmatch(r"(?:CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])(?:\..*)?", part, re.IGNORECASE)
            for part in filename.parts[1:]):
        raise ObservationPlanError("existing_sifile_invalid")
    _ancestry(filename.parent)
    try:
        properties = filename.lstat()
    except FileNotFoundError:
        return filename
    if (not stat.S_ISREG(properties.st_mode) or stat.S_ISLNK(properties.st_mode)
            or getattr(properties, "st_file_attributes", 0) & _REPARSE_POINT
            or properties.st_size > MAX_SERVER_INFO_BYTES):
        raise ObservationPlanError("existing_sifile_not_regular")
    if _owner_sid(filename) != context["owner_sid"]:
        raise ObservationPlanError("existing_sifile_owner_mismatch")
    return filename


def plan(target, arguments, grant_id, client_pid):
    """Return None for internal/non-Fluent launches, otherwise a serializable plan.

    ``arguments`` includes argv[0], as supplied by the existing IFEO wrapper.
    An unavailable plan has ``available=False`` and a fixed non-secret reason;
    it must never be used to start an event observer.
    """
    if Path(target).name.casefold() != "fluent.exe":
        return None
    arguments = _arguments(arguments)
    if any(re.match(r"^-(?:host|node)(?:=|$)", arg, re.IGNORECASE) for arg in arguments[1:]):
        return None
    text, directory = _grant(grant_id)
    result = {"session_id": text, "available": False, "added": False}
    if type(client_pid) is not int or client_pid <= 0:
        result["reason"] = "client_process_invalid"
        return result
    try:
        existing = _sifile(arguments)
        context = _user_context(client_pid)
        root = _absolute(context["local_app_data"])
        _ancestry(root)
        if existing is not None:
            endpoint = _reuse_path(existing, context)
        else:
            endpoint = root / "LabConsole" / "fluent-events" / directory / "serverinfo.txt"
            _ancestry(endpoint.parent, allow_missing=True)
        result.update(available=True, added=existing is None,
            server_info_file=str(endpoint), owner_sid=context["owner_sid"],
            local_app_data=str(root), arguments_sha256=_digest(arguments))
    except ObservationPlanError as exc:
        result["reason"] = str(exc)
    except (OSError, pywintypes.error, psutil.Error):
        result["reason"] = "client_profile_unavailable"
    return result


def _private_directory(path, sid):
    """Create with the protected DACL from birth; never weaken existing ACLs."""
    attributes = pywintypes.SECURITY_ATTRIBUTES()
    attributes.SECURITY_DESCRIPTOR = win32security.ConvertStringSecurityDescriptorToSecurityDescriptor(
        f"O:{sid}D:P(A;OICI;FA;;;{sid})(A;OICI;FA;;;SY)(A;OICI;FA;;;BA)", 1)
    try:
        win32file.CreateDirectory(str(path), attributes)
        return True
    except pywintypes.error as exc:
        if exc.winerror != 183:
            raise
        _ancestry(path)
        return False


def _verify_private_directory(path, sid):
    descriptor = win32security.GetNamedSecurityInfo(str(path), win32security.SE_FILE_OBJECT,
        win32security.OWNER_SECURITY_INFORMATION | win32security.DACL_SECURITY_INFORMATION)
    if win32security.ConvertSidToStringSid(descriptor.GetSecurityDescriptorOwner()) != sid:
        raise ObservationPlanError("endpoint_directory_owner_mismatch")
    control, _ = descriptor.GetSecurityDescriptorControl()
    acl = descriptor.GetSecurityDescriptorDacl()
    if not control & 0x1000 or acl is None:
        raise ObservationPlanError("endpoint_directory_permissions_invalid")
    allowed = {sid, "S-1-5-18", "S-1-5-32-544"}
    seen = set()
    for index in range(acl.GetAceCount()):
        ace = acl.GetAce(index)
        ace_sid = win32security.ConvertSidToStringSid(ace[2])
        if ace[0][0] != win32security.ACCESS_ALLOWED_ACE_TYPE or ace_sid not in allowed or ace[1] != _PRIVATE_RIGHTS:
            raise ObservationPlanError("endpoint_directory_permissions_invalid")
        seen.add(ace_sid)
    if seen != allowed:
        raise ObservationPlanError("endpoint_directory_permissions_invalid")


def apply(observation_plan, arguments):
    """Prepare an approved endpoint as the launching user, without global env edits.

    Existing -sifile launches are left exactly as supplied.  Their endpoint is
    revalidated, including relative-path resolution against the actual cwd.
    """
    arguments = _arguments(arguments)
    if not observation_plan or not observation_plan.get("available"):
        return arguments, {}
    try:
        text, directory = _grant(observation_plan["session_id"])
        context = _user_context()
        root = _absolute(context["local_app_data"])
        if (context["owner_sid"] != observation_plan["owner_sid"]
                or root != Path(observation_plan["local_app_data"])
                or _digest(arguments) != observation_plan["arguments_sha256"]):
            raise ObservationPlanError("launch_observation_identity_mismatch")
        endpoint = _absolute(observation_plan["server_info_file"])
        existing = _sifile(arguments)
        if not observation_plan["added"]:
            if existing is None or _reuse_path(existing, context) != endpoint:
                raise ObservationPlanError("launch_observation_path_mismatch")
            return arguments, {}
        expected = root / "LabConsole" / "fluent-events" / directory / "serverinfo.txt"
        if endpoint != expected or existing is not None:
            raise ObservationPlanError("launch_observation_path_mismatch")
        _ancestry(root)
        for folder in (root / "LabConsole", root / "LabConsole" / "fluent-events", endpoint.parent):
            _ancestry(folder.parent)
            _private_directory(folder, context["owner_sid"])
        _ancestry(endpoint.parent)
        _verify_private_directory(endpoint.parent, context["owner_sid"])
        if any(endpoint.parent.iterdir()):
            raise ObservationPlanError("endpoint_directory_not_empty")
        return [*arguments, "-sifile=" + str(endpoint)], {"REMOTING_SERVER_ADDRESS": "127.0.0.1"}
    except ObservationPlanError:
        raise
    except (KeyError, TypeError, OSError, pywintypes.error, psutil.Error):
        raise ObservationPlanError("launch_observation_unavailable") from None
