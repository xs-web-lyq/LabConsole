"""Bind logon-token prefixes to the kernel boot GUID, never wall-clock uptime.

The optional numeric-prefix migration reads only saved process identities and
their original Job membership. It never adopts, controls or moves a process,
changes a registration token, or guesses boot equality from a time tolerance.
"""
from __future__ import annotations

import ctypes
import math
import re
import uuid


class BootIdentityError(RuntimeError):
    """Boot continuity could not be established without changing history."""


BOOT_TABLE_SQL = """CREATE TABLE IF NOT EXISTS console_boot_identity(
    singleton INTEGER PRIMARY KEY CHECK(singleton=1),
    boot_guid TEXT NOT NULL,token_prefix TEXT NOT NULL)"""


def normalize_boot_guid(value):
    try:
        parsed = uuid.UUID(str(value))
    except (ValueError, TypeError, AttributeError) as error:
        raise BootIdentityError("Windows 开机标识格式无效；未迁移原登记") from error
    if not parsed.int:
        raise BootIdentityError("Windows 返回空开机标识；未迁移原登记")
    return str(parsed)


def windows_boot_guid():
    """Read SystemBootEnvironmentInformation (90) through dynamic linking.

    BootIdentifier is a GUID independent of wall-clock adjustments. Query
    failure must stop startup before EntriesTracker can migrate any history.
    Layout: https://github.com/winsiderss/phnt/blob/master/ntexapi.h
    API: https://learn.microsoft.com/windows/win32/api/winternl/nf-winternl-ntquerysysteminformation
    """
    class BootEnvironment(ctypes.Structure):
        _fields_ = [("BootIdentifier", ctypes.c_ubyte * 16),
                    ("FirmwareType", ctypes.c_uint32), ("BootFlags", ctypes.c_uint64)]

    try:
        query = ctypes.WinDLL("ntdll").NtQuerySystemInformation
        query.argtypes = (ctypes.c_uint32, ctypes.c_void_p, ctypes.c_uint32,
                          ctypes.POINTER(ctypes.c_uint32))
        query.restype = ctypes.c_int32
        information = BootEnvironment()
        returned = ctypes.c_uint32()
        status = query(90, ctypes.byref(information), ctypes.sizeof(information), ctypes.byref(returned))
        if status < 0 or not 16 <= returned.value <= ctypes.sizeof(information):
            raise BootIdentityError("无法读取可靠的 Windows 开机标识；未迁移原登记")
        return normalize_boot_guid(uuid.UUID(bytes_le=bytes(information.BootIdentifier)))
    except BootIdentityError:
        raise
    except (AttributeError, OSError, ValueError) as error:
        raise BootIdentityError("无法读取可靠的 Windows 开机标识；未迁移原登记") from error


def _token_parts(value):
    parts = value.split(":", 2) if isinstance(value, str) else []
    if len(parts) != 3 or not parts[0] or not parts[1].isdigit() or not parts[2]:
        raise BootIdentityError("原登记的登录标识不完整；请管理员核查，未迁移原登记")
    return parts[0], int(parts[1]), parts[2]


def _valid_prefix(prefix, guid):
    return bool(isinstance(prefix, str) and
                (re.fullmatch(r"[1-9][0-9]{0,15}", prefix) or prefix == "winboot-" + guid))


def _legacy_continuity(db, rows, scanner, groups):
    """Require an exact saved live identity, original Job, owner and logon."""
    tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if "entry_processes" not in tables:
        return False
    for row in rows:
        _, session, authentication = _token_parts(row["session_token"])
        saved = {(item["pid"], item["created"]) for item in db.execute(
            "SELECT pid,created FROM entry_processes WHERE entry_id=? AND ended IS NULL", (row["id"],))
            if type(item["pid"]) is int and item["pid"] > 0 and
            type(item["created"]) in (int, float) and math.isfinite(item["created"]) and item["created"] > 0}
        descriptors = []
        if "ownership_groups" in tables:
            old = db.execute("SELECT group_name FROM ownership_groups WHERE entry_id=?", (row["id"],)).fetchone()
            if old and old[0] == groups.name(row["id"]):
                descriptors.append((row["id"], saved))
        if {"launch_process_groups", "process_group_members"} <= tables:
            for group in db.execute("SELECT group_id,group_name FROM launch_process_groups WHERE entry_id=?", (row["id"],)):
                if group["group_name"] != groups.name(group["group_id"]):
                    continue
                members = {(item[0], item[1]) for item in db.execute(
                    "SELECT pid,created FROM process_group_members WHERE group_id=?", (group["group_id"],))}
                descriptors.append((group["group_id"], saved & members))
        for key, original in descriptors:
            if not original:
                continue
            try:
                if not groups.exists(key):
                    continue
                live = {(member["pid"], member["created"]) for member in groups.members(key)}
                for pid, created in original & live:
                    identity = scanner.identity({"pid":pid,"created":created})
                    if (identity and identity[0].casefold() == row["owner"].casefold()
                            and identity[1] == session and str(identity[2]) == authentication):
                        return True
            except (OSError, RuntimeError):
                continue
    return False


def resolve_boot_prefix(store, *, boot_guid=None, scanner=None, groups=None):
    """Choose one immutable token prefix for this verified kernel boot.

    A matching protected marker is sufficient after the initial migration.
    A different recorded kernel GUID proves a reboot. Without such a marker,
    unresolved numeric records stop startup instead of being mistaken for a
    reboot. All existing registration and authentication tokens stay intact.
    """
    guid = normalize_boot_guid(windows_boot_guid() if boot_guid is None else boot_guid)
    own_groups = None
    try:
        with store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute(BOOT_TABLE_SQL)
            marker = db.execute("SELECT boot_guid,token_prefix FROM console_boot_identity WHERE singleton=1").fetchone()
            if marker:
                old_guid = normalize_boot_guid(marker["boot_guid"])
                if not _valid_prefix(marker["token_prefix"], old_guid):
                    raise BootIdentityError("持久开机绑定无效；未迁移原登记")
                if old_guid == guid:
                    return marker["token_prefix"]
                prefix = "winboot-" + guid
            else:
                rows = [dict(row) for row in db.execute(
                    "SELECT id,owner,session_token FROM entries WHERE tracked=1 AND ended IS NULL")]
                prefixes = {_token_parts(row["session_token"])[0] for row in rows}
                numeric = {value for value in prefixes if re.fullmatch(r"[1-9][0-9]{0,15}", value)}
                stable = {value for value in prefixes if value.startswith("winboot-")}
                for value in prefixes - numeric:
                    if value not in stable or value != "winboot-" + normalize_boot_guid(value[8:]):
                        raise BootIdentityError("原登记含未知开机标识；未迁移原登记")
                if len(numeric) > 1 or (numeric and stable):
                    raise BootIdentityError("存在多个原开机前缀；请管理员逐项核查，未迁移原登记")
                prefix = "winboot-" + guid
                if numeric:
                    if scanner is None:
                        from portable_console.usage import ProcessScanner
                        scanner = ProcessScanner()
                    if groups is None:
                        from portable_console.process_group import ProcessGroups
                        own_groups = groups = ProcessGroups(store.meta["device_id"])
                    if not _legacy_continuity(db, rows, scanner, groups):
                        raise BootIdentityError("缺少原进程、归属组与登录会话的同次开机证据；请管理员核查，未迁移原登记")
                    prefix = next(iter(numeric))
            db.execute("INSERT OR REPLACE INTO console_boot_identity(singleton,boot_guid,token_prefix) VALUES(1,?,?)",
                       (guid, prefix))
            return prefix
    finally:
        if own_groups is not None:
            own_groups.close()
