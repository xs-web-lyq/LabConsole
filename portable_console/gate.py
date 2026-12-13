"""Recover IFEO rules left by older releases; new startup gates are retired.

The historical plan helpers remain available with an explicitly supplied test
registry so old recovery fixtures can still be verified without touching HKLM.
"""
import hashlib
import json
import ntpath
import os
from pathlib import Path
import subprocess
import sys
import winreg

BASE = r"SOFTWARE\Microsoft\Windows NT\CurrentVersion\Image File Execution Options"
NAMES = {"fluent.exe", "runwb2.exe"}
FLAGS = winreg.KEY_READ | winreg.KEY_WRITE | winreg.KEY_WOW64_64KEY


def normalize(path):
    if not isinstance(path, str) or not path or "\x00" in path:
        return ""
    return ntpath.normcase(ntpath.normpath(path))


def same_program(argument, target):
    """Whether the command line's program name refers to the gated target.

    Windows matched the image itself (IFEO + FilterFullPath); argv[0] is only how the caller spelled it:
    an 8.3 short path, a bare "fluent" from a batch script, or another path to the same file.
    """
    spelled, expected = normalize(argument), normalize(target)
    if not spelled or not expected:
        return False
    if spelled == expected:
        return True
    try:
        if os.path.isfile(argument) and os.path.samefile(argument, target):
            return True
    except OSError:
        pass
    name = ntpath.basename(spelled)
    return (name if name.endswith(".exe") else name+".exe") == ntpath.basename(expected)


class Registry:
    def get(self, path, name):
        try:
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, path, 0, winreg.KEY_READ | winreg.KEY_WOW64_64KEY) as key:
                return winreg.QueryValueEx(key, name)
        except FileNotFoundError:
            return None

    def set(self, path, name, value, kind):
        with winreg.CreateKeyEx(winreg.HKEY_LOCAL_MACHINE, path, 0, FLAGS) as key:
            winreg.SetValueEx(key, name, 0, kind, value)

    def children(self, path):
        try:
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, path, 0, winreg.KEY_READ | winreg.KEY_WOW64_64KEY) as key:
                return [winreg.EnumKey(key, i) for i in range(winreg.QueryInfoKey(key)[0])]
        except FileNotFoundError:
            return []

    def values(self, path):
        try:
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, path, 0, winreg.KEY_READ | winreg.KEY_WOW64_64KEY) as key:
                return [winreg.EnumValue(key, i)[0] for i in range(winreg.QueryInfoKey(key)[1])]
        except FileNotFoundError:
            return []

    def delete_value(self, path, name):
        try:
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, path, 0, FLAGS) as key:
                winreg.DeleteValue(key, name)
        except FileNotFoundError:
            pass

    def delete_key(self, path):
        try:
            winreg.DeleteKeyEx(winreg.HKEY_LOCAL_MACHINE, path, winreg.KEY_WOW64_64KEY, 0)
        except FileNotFoundError:
            pass


def save(folder, value):
    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    temporary = folder/"gate-state.tmp"
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")
    temporary.replace(folder/"gate-state.json")


def read(folder):
    path = Path(folder)/"gate-state.json"
    return json.loads(path.read_text(encoding="utf-8-sig")) if path.exists() else {}


def make_plan(targets, launcher, registry):
    entries = []
    for target in dict.fromkeys(targets):
        normalized = normalize(target)
        name = ntpath.basename(normalized)
        if name not in NAMES or not ntpath.isabs(target):
            raise ValueError("仅支持选择 fluent.exe 和 RunWB2.exe 的完整路径")
        base = BASE + "\\" + name
        if registry.get(base, "Debugger"):
            raise ValueError(f"{name} 已有其他启动调试规则，未作修改")
        previous_filter = registry.get(base, "UseFilter")
        if previous_filter and previous_filter[1] != winreg.REG_DWORD:
            raise ValueError(f"{name} 的已有路径过滤类型异常，未作修改")
        for child in registry.children(base):
            existing = registry.get(base+"\\"+child, "FilterFullPath")
            if existing and normalize(existing[0]) == normalized:
                raise ValueError(f"{name} 的所选路径已有启动规则，请先解除原规则")
        key = base+"\\LabConsole_"+hashlib.sha256(normalized.encode()).hexdigest()[:16]
        debugger = gate_command(launcher, target)
        entries.append(dict(base=base, key=key, target=str(target), debugger=debugger, previous_filter=previous_filter))
    if not entries:
        raise ValueError("请至少选择一个实际存在的 ANSYS 启动程序")
    return dict(version=2, enabled=False, launcher=str(launcher), entries=entries)


def validate_entry(entry):
    import re
    name = ntpath.basename(entry["base"]).lower()
    if name not in NAMES or entry["base"].lower() != (BASE+"\\"+name).lower():
        raise ValueError("门禁备份中的目标注册表路径不正确")
    if not re.fullmatch(re.escape(entry["base"])+r"\\LabConsole_[0-9a-f]{16}", entry["key"]):
        raise ValueError("门禁备份中的子项不正确")


def restore(plan, registry):
    for entry in plan.get("entries", []):
        validate_entry(entry)
        current = registry.get(entry["key"], "Debugger")
        marker = registry.get(entry["key"], "LabConsoleOwner")
        path_filter = registry.get(entry["key"], "FilterFullPath")
        if current and current[0] != entry["debugger"]:
            raise ValueError("门禁规则已被其他程序修改，未覆盖，请管理员检查")
        if marker and marker[0] != "v2":
            raise ValueError("门禁规则归属异常，未删除")
        if path_filter and normalize(path_filter[0]) != normalize(entry["target"]):
            raise ValueError("门禁路径过滤已被其他程序修改，未删除")
        if current or marker:
            # Only our exact subkey; never delete the parent image's other settings.
            registry.delete_key(entry["key"])
        other_filters = any(registry.get(entry["base"]+"\\"+child, "FilterFullPath") for child in registry.children(entry["base"]))
        if not other_filters and registry.get(entry["base"], "UseFilter") == (1, winreg.REG_DWORD):
            old = entry["previous_filter"]
            if old is None:
                registry.delete_value(entry["base"], "UseFilter")
            else:
                registry.set(entry["base"], "UseFilter", old[0], old[1])


def enable(folder, targets, launcher, registry=None):
    if registry is None or isinstance(registry, Registry):
        raise ValueError("启动门禁已退役；监控故障不得阻止 Fluent 或 Workbench 计算")
    if read(folder).get("entries"):
        raise ValueError("已有门禁配置，请先解除门禁再重新选择路径")
    plan = make_plan(targets, launcher, registry)
    save(folder, plan)  # Save recovery metadata before the first registry write.
    try:
        for entry in plan["entries"]:
            registry.set(entry["key"], "LabConsoleOwner", "v2", winreg.REG_SZ)
            registry.set(entry["key"], "FilterFullPath", entry["target"], winreg.REG_SZ)
            registry.set(entry["key"], "Debugger", entry["debugger"], winreg.REG_SZ)
            registry.set(entry["base"], "UseFilter", 1, winreg.REG_DWORD)
        plan["enabled"] = True
        save(folder, plan)
    except Exception:
        restore(plan, registry)
        save(folder, {})
        raise


def gate_command(launcher, target):
    return subprocess.list2cmdline([str(launcher), "--gate-target", str(target), "--gate"])


def retarget(folder, launcher, registry=None):
    """Point existing gate rules at the current support EXE after an update.

    The rule stores the EXE path that existed when the gate was enabled; without
    this, double-clicking ANSYS keeps running the old wrapper code forever.
    Returns the number of rules changed.
    """
    if registry is None or isinstance(registry, Registry):
        raise ValueError("启动门禁已退役；请修复服务以清理旧规则")
    plan = read(folder)
    changed = 0
    for entry in plan.get("entries", []):
        validate_entry(entry)
        wanted = gate_command(launcher, entry["target"])
        if entry["debugger"] == wanted:
            continue
        current = registry.get(entry["key"], "Debugger")
        if current and current[0] not in (entry["debugger"], wanted):
            raise ValueError("门禁规则已被其他程序修改，未更新，请管理员检查")
        if current:
            registry.set(entry["key"], "Debugger", wanted, winreg.REG_SZ)
        entry["debugger"] = wanted
        plan["launcher"] = str(launcher)
        save(folder, plan)  # After each rule, so recovery always matches the registry.
        changed += 1
    return changed


def _registry_owned_entries(folder, registry):
    """Derive ownership from protected registry values, never directory content."""
    import re
    entries, conflicts = {}, []
    runtime = normalize(str(Path(folder)/"runtime")) + "\\"
    for name in sorted(NAMES):
        base = BASE + "\\" + name
        for child in registry.children(base):
            key = base + "\\" + child
            if not re.fullmatch(r"LabConsole_[0-9a-f]{16}", child):
                continue
            marker = registry.get(key, "LabConsoleOwner")
            path_filter = registry.get(key, "FilterFullPath")
            command = registry.get(key, "Debugger")
            if marker != ("v2", winreg.REG_SZ):
                continue
            if not path_filter or path_filter[1] != winreg.REG_SZ or not command or command[1] != winreg.REG_SZ:
                conflicts.append("本程序标记规则不完整，已保留：" + key)
                continue
            target = path_filter[0]
            expected_key = "LabConsole_" + hashlib.sha256(normalize(target).encode()).hexdigest()[:16]
            match = re.match(r'^(?:"([^"]+)"|([^\s"]+)) --gate-target ', str(command[0]))
            launcher = (match[1] or match[2]) if match else ""
            relative = normalize(launcher).removeprefix(runtime)
            if (child != expected_key or not isinstance(target, str) or not ntpath.isabs(target)
                    or ntpath.basename(normalize(target)) != name
                    or not normalize(launcher).startswith(runtime)
                    or not re.fullmatch(r"[0-9a-f]{16}\\labconsole\.exe", relative)
                    or command[0] != gate_command(launcher, target)):
                conflicts.append("本程序标记规则的启动命令已改变，已保留：" + key)
                continue
            entries[key] = dict(base=base, key=key, target=target, debugger=command[0])
    return entries, conflicts


def _remove_owned_values(entry, registry):
    for name in ("Debugger", "FilterFullPath", "LabConsoleOwner"):
        registry.delete_value(entry["key"], name)
    # Foreign settings under the old key must survive cleanup too.
    if hasattr(registry, "values") and not registry.values(entry["key"]) and not registry.children(entry["key"]):
        registry.delete_key(entry["key"])


def retire_registry_owned_only(folder=None, registry=None):
    """Emergency cleanup after an unsafe data directory prevents installation.

    Never reads/writes a file or executes content from that directory. The
    canonical runtime path is a lexical check on protected HKLM values only.
    Parent IFEO settings (including UseFilter) are deliberately left intact.
    """
    from portable_console.platform import data_dir, known_folder
    folder = Path(folder) if folder is not None else data_dir()
    expected = known_folder(0x23)/"LabConsole"
    if not folder.is_absolute() or normalize(str(folder)) != normalize(str(expected)):
        raise ValueError("旧规则清理仅支持本机规范数据目录")
    registry = registry if registry is not None else Registry()
    entries, conflicts = _registry_owned_entries(folder, registry)
    removed = 0
    for entry in entries.values():
        if (registry.get(entry["key"], "Debugger") != (entry["debugger"], winreg.REG_SZ)
                or registry.get(entry["key"], "LabConsoleOwner") != ("v2", winreg.REG_SZ)
                or registry.get(entry["key"], "FilterFullPath") != (entry["target"], winreg.REG_SZ)):
            conflicts.append("旧规则在核验后发生变化，已保留：" + entry["key"])
            continue
        _remove_owned_values(entry, registry)
        removed += 1
    return {"removed": removed, "conflicts": conflicts}


def retire(folder, registry=None):
    """Remove only provably owned old rules, preserving foreign modifications.

    A saved exact command is recovery evidence. If the saved state is missing,
    additionally require our owner marker, hashed target key and the canonical
    command pointing into this installation's versioned runtime directory.
    Conflicting rules remain recorded for administrator review. No process is
    opened, assigned to a Job, suspended or stopped by this operation.
    """
    registry = registry if registry is not None else Registry()
    folder = Path(folder)
    conflicts = []
    state_readable = True
    try:
        plan = read(folder)
        if not isinstance(plan, dict) or not isinstance(plan.get("entries", []), list):
            raise ValueError("invalid recovery state")
    except (OSError, ValueError, TypeError):
        plan = {}
        state_readable = False
        conflicts.append("旧门禁备份无法读取；仅清理具有完整本程序归属证据的规则")
    entries, invalid_entries = {}, []
    for entry in plan.get("entries", []):
        try:
            validate_entry(entry)
            if entry["debugger"] != gate_command(plan["launcher"], entry["target"]):
                raise ValueError("command mismatch")
            entries[entry["key"]] = entry
        except (ValueError, KeyError, TypeError):
            invalid_entries.append(entry)
            conflicts.append("旧门禁备份中有无效规则，已保留")
    discovered, scan_conflicts = _registry_owned_entries(folder, registry)
    for key, value in discovered.items():
        entries.setdefault(key, value)
    # Saved entries are checked below against their exact old command, so avoid
    # duplicating the scanner warning for those same modified rules.
    conflicts.extend(message for message in scan_conflicts if not any(message.endswith(key) for key in entries))
    remaining, removed = list(invalid_entries), 0
    for entry in entries.values():
        current = registry.get(entry["key"], "Debugger")
        marker = registry.get(entry["key"], "LabConsoleOwner")
        path_filter = registry.get(entry["key"], "FilterFullPath")
        if ((current and current != (entry["debugger"], winreg.REG_SZ))
                or (marker and marker != ("v2", winreg.REG_SZ))
                or (path_filter and path_filter != (entry["target"], winreg.REG_SZ))):
            remaining.append(entry)
            conflicts.append("旧规则已被其他程序修改，已保留：" + entry["key"])
            continue
        _remove_owned_values(entry, registry)
        removed += bool(current or marker or path_filter)
    for entry in entries.values():
        if "previous_filter" not in entry:
            continue  # Without recovery metadata the parent's old value is unknown.
        other_filters = any(registry.get(entry["base"] + "\\" + child, "FilterFullPath")
                            for child in registry.children(entry["base"]))
        if not other_filters and registry.get(entry["base"], "UseFilter") == (1, winreg.REG_DWORD):
            old = entry["previous_filter"]
            if old is None:
                registry.delete_value(entry["base"], "UseFilter")
            else:
                registry.set(entry["base"], "UseFilter", old[0], old[1])
    if state_readable and (plan or entries or conflicts):
        plan.update(enabled=False, retired=True, entries=remaining, retirement_conflicts=conflicts)
        save(folder, plan)
    return {"removed": removed, "conflicts": conflicts}


def disable(folder, registry=None):
    registry = registry or Registry()
    plan = read(folder)
    restore(plan, registry)
    save(folder, {})


def status(folder, registry=None):
    registry = registry or Registry()
    try:
        plan = read(folder)
        entries = plan.get("entries", [])
        valid = bool(plan.get("enabled") and entries)
        for entry in entries:
            validate_entry(entry)
            valid = valid and registry.get(entry["key"], "Debugger") == (entry["debugger"], winreg.REG_SZ) and registry.get(entry["key"], "FilterFullPath") == (entry["target"], winreg.REG_SZ) and registry.get(entry["base"], "UseFilter") == (1, winreg.REG_DWORD)
        return {"enabled": bool(valid), "targets": [e["target"] for e in entries], "needs_recovery": bool(entries and not valid), "launcher": plan.get("launcher", "")}
    except (OSError, ValueError, KeyError, TypeError):
        return {"enabled": False, "targets": [], "needs_recovery": True}
