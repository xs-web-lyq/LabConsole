"""Read-only ANSYS launcher discovery; never execute discovered programs."""
import os
from pathlib import Path
import re
import winreg

import psutil
import win32api
import win32con
import win32file


_VERSION = re.compile(r"v\d{3,4}", re.I)
_ENV_ROOT = re.compile(r"AWP_ROOT\d+|ANSYS\d+_DIR|FLUENT_INC", re.I)
_WORKER = re.compile(r"[23]d(?:dp|sp)?_(?:host|node)", re.I)
_LAUNCHERS = {
    "fluent.exe": Path("fluent/ntbin/win64/fluent.exe"),
    "runwb2.exe": Path("Framework/bin/Win64/RunWB2.exe"),
}
_SKIP = {"doc", "docs", "help", "examples", "tutorials", "licensing", ".git"}


def _path_key(path):
    return os.path.normcase(os.path.abspath(path))


def _unique_paths(paths):
    seen = set()
    result = []
    for path in paths:
        path = Path(path)
        key = _path_key(path)
        if key not in seen:
            seen.add(key)
            result.append(path)
    return result


def _version_parent(path):
    return next((parent for parent in (path, *path.parents)
                 if _VERSION.fullmatch(parent.name)), None)


def _running_version_roots():
    """Read executable paths only; never attach to or control a solver."""
    roots = []
    try:
        for process in psutil.process_iter(["exe"], ad_value=None):
            try:
                executable = process.info.get("exe")
                if not executable:
                    continue
                path = Path(executable)
                name = path.name.casefold()
                if name not in {"fluent.exe", "runwb2.exe", "cortex.exe"} and not re.fullmatch(r"cx\d{3,6}\.exe", name):
                    continue
                version = _version_parent(path.parent)
                if version is not None:
                    roots.append(version)
            except (OSError, psutil.Error):
                continue
    except (OSError, psutil.Error):
        pass
    return _unique_paths(roots)


def _path_value(value, environment=None):
    if not isinstance(value, str):
        return None
    value = value.strip().strip('"').strip()
    if not value:
        return None
    if environment is not None:
        # Registry REG_EXPAND_SZ may refer to variables that are newer than this
        # process's environment. Expand against the read-only registry snapshot.
        for _ in range(10):
            expanded = re.sub(r"%([^%]+)%", lambda match: environment.get(match[1].casefold(), match[0]), value)
            if expanded == value:
                break
            value = expanded
        if re.search(r"%[^%]+%", value):
            return None
    return Path(value) if value.strip() else None


def _registry_environment_roots():
    environment = {key.casefold(): value for key, value in os.environ.items()}
    candidates = []
    for hive, key in (
        (winreg.HKEY_LOCAL_MACHINE, r"SYSTEM\CurrentControlSet\Control\Session Manager\Environment"),
        (winreg.HKEY_CURRENT_USER, r"Environment"),
    ):
        try:
            with winreg.OpenKey(hive, key, 0, winreg.KEY_READ) as parent:
                for index in range(winreg.QueryInfoKey(parent)[1]):
                    try:
                        name, value, kind = winreg.EnumValue(parent, index)
                    except OSError:
                        continue
                    if kind not in (winreg.REG_SZ, winreg.REG_EXPAND_SZ) or not isinstance(value, str):
                        continue
                    environment[name.casefold()] = value
                    if _ENV_ROOT.fullmatch(name):
                        candidates.append(value)
        except OSError:
            continue
    return _unique_paths(path for value in candidates
                         if (path := _path_value(value, environment)) is not None)


def _uninstall_roots():
    roots = []
    for hive in (winreg.HKEY_LOCAL_MACHINE,winreg.HKEY_CURRENT_USER):
        for view in (winreg.KEY_WOW64_64KEY,winreg.KEY_WOW64_32KEY):
            try:
                with winreg.OpenKey(hive,r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall",0,winreg.KEY_READ|view) as parent:
                    for index in range(winreg.QueryInfoKey(parent)[0]):
                        try:
                            with winreg.OpenKey(parent,winreg.EnumKey(parent,index)) as child:
                                name=winreg.QueryValueEx(child,"DisplayName")[0]
                                if "ansys" not in str(name).lower():
                                    continue
                                location=winreg.QueryValueEx(child,"InstallLocation")[0]
                                path = _path_value(location)
                                if path is not None:
                                    roots.append(path)
                        except OSError:
                            continue
            except OSError:
                pass
    return roots


def _fixed_drives():
    """Classify local drive roots without inspecting network or removable disks."""
    try:
        drives = win32api.GetLogicalDriveStrings().split("\0")
    except (OSError, win32api.error):
        return []
    fixed = []
    for drive in drives:
        if not re.fullmatch(r"[a-z]:[\\/]", drive, re.I):
            continue
        try:
            if win32file.GetDriveType(drive) == win32con.DRIVE_FIXED:
                fixed.append(Path(drive))
        except (OSError, win32api.error):
            continue
    return _unique_paths(fixed)


def _fixed_installation_roots():
    roots = []
    for drive in _fixed_drives():
        roots.extend(drive / relative for relative in (
            "Program Files/ANSYS Inc", "Program Files (x86)/ANSYS Inc", "ANSYS Inc", "ANSYS",
        ))
        # Only inspect immediate vNNN children. Never put a whole drive into the
        # recursive fallback, even if no standard installation path exists.
        roots.extend(_version_roots(drive))
    return _unique_paths(roots)


def _automatic_root_allowed(path, drive_types):
    # Reject UNC, relative paths and whole-drive records before any filesystem
    # probe. A stale registry path must not connect to a share or scan a disk.
    anchor = path.anchor
    if not re.fullmatch(r"[a-z]:[\\/]", anchor, re.I) or not path.is_absolute():
        return False
    if _path_key(path) == _path_key(anchor):
        return False
    key = anchor.casefold()
    if key not in drive_types:
        try:
            drive_types[key] = win32file.GetDriveType(anchor)
        except (OSError, win32api.error):
            drive_types[key] = None
    return drive_types[key] == win32con.DRIVE_FIXED


def installation_roots():
    environment = {key.casefold(): value for key, value in os.environ.items()}
    roots = []
    for key, value in os.environ.items():
        if _ENV_ROOT.fullmatch(key):
            path = _path_value(value, environment)
            if path is not None:
                roots.append(path)
    roots.extend(_registry_environment_roots())
    for key in ("programfiles", "programw6432", "programfiles(x86)"):
        path = _path_value(environment.get(key), environment)
        if path is not None:
            roots.append(path / "ANSYS Inc")
    roots.extend(_uninstall_roots())
    roots.extend(_fixed_installation_roots())
    # Running executables are supplementary; a cold machine must not need a
    # Fluent session just to locate its installed launcher.
    roots.extend(_running_version_roots())
    expanded=[]
    for root in roots:
        # Environment variables sometimes point into a solver subdirectory.
        version = _version_parent(root)
        if version is not None:
            expanded.append(version)
        expanded.append(root)
    drive_types = {}
    return _unique_paths(path for path in expanded if _automatic_root_allowed(path, drive_types))


def _plain_directory(path):
    try:
        return path.is_dir() and not path.is_symlink() and not path.is_junction()
    except OSError:
        return False


def _version_roots(root):
    version = _version_parent(root)
    if version is not None:
        return [version]
    # Inspect only the immediate children: do not walk unrelated ANSYS products
    # to identify the version folders of an ANSYS Inc installation root.
    try:
        return sorted((path for path in root.iterdir()
                       if _VERSION.fullmatch(path.name) and _plain_directory(path)),
                      key=lambda path: path.name.casefold())
    except OSError:
        return []


def _standard_launcher(version, relative):
    candidate = version / relative
    # Direct checks must obey the same no-link rule as the recursive fallback.
    for parent in candidate.parents:
        if not _plain_directory(parent):
            return None
        if parent == version:
            break
    try:
        return candidate if candidate.is_file() and not candidate.is_symlink() else None
    except OSError:
        return None


def discover(roots=None, max_directories=12000):
    """Find launchers without executing them or modifying installation state.

    Known version layouts are checked before the bounded recursive fallback.
    ``searched`` counts fallback directories; complete standard installations
    need no recursive search, regardless of the fallback directory budget.
    """
    roots = _unique_paths(installation_roots() if roots is None else roots)
    found={"fluent.exe":[],"runwb2.exe":[]}
    versions = []
    fallback = []
    for root in roots:
        if not _plain_directory(root):
            continue
        candidates = _version_roots(root)
        versions.extend(candidates)
        if not candidates:
            fallback.append(root)
    # Probe every known candidate before any root can exhaust the walk budget.
    complete = set()
    for version in _unique_paths(versions):
        present = 0
        for name, relative in _LAUNCHERS.items():
            candidate = _standard_launcher(version, relative)
            if candidate is not None:
                found[name].append(str(candidate.absolute()))
                present += 1
        if present == len(_LAUNCHERS):
            complete.add(_path_key(version))
        else:
            fallback.append(version)
    visited=set()
    scanned=0
    truncated=False
    for root in _unique_paths(fallback):
        if not _plain_directory(root):
            continue
        for directory,dirs,files in os.walk(root,followlinks=False):
            path=Path(directory)
            normalized=_path_key(path)
            if normalized in visited or normalized in complete:
                dirs[:]=[]
                continue
            visited.add(normalized)
            scanned+=1
            if scanned>max_directories:
                truncated=True
                break
            dirs[:]=[d for d in dirs if d.lower() not in _SKIP and _plain_directory(path/d)]
            for name in files:
                lower=name.lower()
                if lower not in found:
                    continue
                candidate=path/name
                if candidate.is_symlink():
                    continue
                if lower=="fluent.exe" and any(_WORKER.fullmatch(part) for part in path.parts):
                    continue # solver worker, not the Fluent launcher
                found[lower].append(str(candidate.absolute()))
        if truncated:
            break
    def rank(path):
        version=max([int(v) for v in re.findall(r"(?:^|[\\/])v(\d{3,4})(?:[\\/]|$)",path,re.I)] or [0])
        launcher="ntbin" in path.lower()
        return (-version,-int(launcher),path.casefold())
    for name in found:
        found[name]=sorted({_path_key(path): path for path in found[name]}.values(),key=rank)
    return {"programs":found,"truncated":truncated,"searched":scanned}
