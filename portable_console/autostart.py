"""Login autostart of the registration window.

The background service starts at boot through the SYSTEM task created by the
administrator setup, which also writes the all-users Run value. Students without
administrator rights can still enable the window for their own account (HKCU).
"""
import subprocess
import sys
import winreg

from portable_console.platform import command

RUN = r"Software\Microsoft\Windows\CurrentVersion\Run"
APPROVED = r"Software\Microsoft\Windows\CurrentVersion\Explorer\StartupApproved\Run"
MACHINE_NAME = "LabConsolePortable"
USER_NAME = "LabConsole"


def _read(hive, key, name):
    try:
        with winreg.OpenKey(hive, key, 0, winreg.KEY_READ) as handle:
            return winreg.QueryValueEx(handle, name)[0]
    except OSError:
        return None


def _approved(hive, name):
    """Task Manager marks a disabled startup entry with an odd first byte."""
    value = _read(hive, APPROVED, name)
    return not (isinstance(value, bytes) and value and value[0] & 1)


def status():
    machine = _read(winreg.HKEY_LOCAL_MACHINE, RUN, MACHINE_NAME)
    user = _read(winreg.HKEY_CURRENT_USER, RUN, USER_NAME)
    # Either hive can hold the Task Manager flag for an HKLM entry.
    machine_on = bool(machine) and _approved(winreg.HKEY_LOCAL_MACHINE, MACHINE_NAME) and _approved(winreg.HKEY_CURRENT_USER, MACHINE_NAME)
    return {
        "machine": bool(machine),
        "machine_enabled": machine_on,
        "user": bool(user) and _approved(winreg.HKEY_CURRENT_USER, USER_NAME),
    }


def describe(info):
    if info["machine_enabled"]:
        return "已开启 · 全部用户"
    if info["user"]:
        return "已开启 · 当前账号"
    if info["machine"]:
        return "被任务管理器禁用"
    return "未开启"


def boot_status():
    """Read the machine task independently of the per-login Run values."""
    try:
        from pathlib import Path
        from win32com.client import Dispatch
        from portable_console.platform import data_dir
        scheduler = Dispatch("Schedule.Service")
        scheduler.Connect()
        from portable_console.live_migration import TASK, active_key
        migration=active_key(data_dir())
        task = scheduler.GetFolder("\\").GetTask(TASK if migration else MACHINE_NAME)
        definition = task.Definition
        actions = definition.Actions
        if actions.Count != 1:
            return "任务配置待核实", False
        action = actions.Item(1)
        executable = Path(action.Path)
        if (executable.name.lower() != "labconsole.exe" or
                executable.parent.parent != data_dir()/"runtime" or
                action.Arguments.strip() != ("--live-host "+migration if migration else "--host")):
            return "任务归属待核实", False
        triggers = definition.Triggers
        boot = any(triggers.Item(i).Type == 8 and triggers.Item(i).Enabled for i in range(1, triggers.Count+1))
        if not task.Enabled or not boot:
            return "开机任务未启用", False
        return "已配置开机任务", True
    except Exception:
        # A user desktop may lack task read permissions. It is unsafe to
        # infer installation or task health from an HKLM Run value alone.
        return "开机任务待核实", False


def legacy_boot_status():
    """Read-only display. Access denied is common for a non-admin client."""
    try:
        from portable_console import live_migration
        from portable_console.legacy_boot import _get
        scheduler, tasks = live_migration._task_folder()
        task = _get(tasks, MACHINE_NAME)
        if task is None:
            return "未找到旧任务", True
        if not task.Enabled:
            return "已禁用", True
        return "已启用 · 待核验", False
    except Exception:
        return "需管理员核验", False


def user_command():
    return subprocess.list2cmdline(command()+["--ui"])


def set_user(enabled):
    with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, RUN, 0, winreg.KEY_SET_VALUE) as handle:
        if enabled:
            winreg.SetValueEx(handle, USER_NAME, 0, winreg.REG_SZ, user_command())
        else:
            try:
                winreg.DeleteValue(handle, USER_NAME)
            except FileNotFoundError:
                pass
    if enabled:
        # Re-enabling here also clears an earlier Task Manager "disabled" mark.
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, APPROVED, 0, winreg.KEY_SET_VALUE) as handle:
                winreg.DeleteValue(handle, USER_NAME)
        except OSError:
            pass


PREFERENCE = r"Software\LabConsole"


def remember_choice():
    with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, PREFERENCE, 0, winreg.KEY_SET_VALUE) as handle:
        winreg.SetValueEx(handle, "AutostartChosen", 0, winreg.REG_DWORD, 1)


def first_run_default():
    """Turn the login window on once by default; a later opt-out is respected."""
    if not getattr(sys, "frozen", False) or _read(winreg.HKEY_CURRENT_USER, PREFERENCE, "AutostartChosen"):
        return
    if not status()["machine"]:
        set_user(True)
    remember_choice()


def tidy():
    """Keep one login entry: drop the per-user copy once all-users is active, and
    follow the EXE if the portable file was moved."""
    info = status()
    if info["machine_enabled"] and _read(winreg.HKEY_CURRENT_USER, RUN, USER_NAME):
        set_user(False)
    elif info["user"] and getattr(sys, "frozen", False) and _read(winreg.HKEY_CURRENT_USER, RUN, USER_NAME) != user_command():
        set_user(True)
    return status()


AUTO_REPAIR_PAUSE = 6*3600


def auto_repair_allowed(now=None):
    import time
    failed = _read(winreg.HKEY_CURRENT_USER, PREFERENCE, "AutoRepairFailedAt")
    return not failed or (now or time.time())-int(failed) > AUTO_REPAIR_PAUSE


def record_auto_repair_failure(clear=False):
    import time
    try:
        with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, PREFERENCE, 0, winreg.KEY_SET_VALUE) as handle:
            if clear:
                try:
                    winreg.DeleteValue(handle, "AutoRepairFailedAt")
                except FileNotFoundError:
                    pass
            else:
                winreg.SetValueEx(handle, "AutoRepairFailedAt", 0, winreg.REG_DWORD, int(time.time()))
    except OSError:
        pass
