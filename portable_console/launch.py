"""Compatibility launcher for an IFEO rule left by an older installation.

New installations remove our IFEO rules. Until that repair has run,
DEBUG_ONLY_THIS_PROCESS prevents recursive interception by an old rule. This
wrapper never asks the monitoring service for permission or changes solver
arguments, and preserves the caller's redirection, wait and exit code.
"""
import ctypes
from ctypes import wintypes
import os
from pathlib import Path
import subprocess
import sys
import time

import win32api
import win32event
import win32process


class DebugEvent(ctypes.Structure):
    _fields_ = [("code", wintypes.DWORD), ("pid", wintypes.DWORD), ("tid", wintypes.DWORD), ("data", ctypes.c_uint64*20)]


def standard_handles():
    """Hand the caller's stdin/stdout/stderr to the original program.

    A batch script such as `fluent 3ddp -g -i run.jou > run.log` starts this
    wrapper instead of Fluent; without this the redirection would be lost.
    The wrapper opens its pipe and process handles non-inheritable, so these
    three duplicates are what the program receives.
    """
    import win32con
    startup = win32process.STARTUPINFO()
    current = win32api.GetCurrentProcess()
    duplicated = []
    for slot, which in (("hStdInput", win32api.STD_INPUT_HANDLE), ("hStdOutput", win32api.STD_OUTPUT_HANDLE), ("hStdError", win32api.STD_ERROR_HANDLE)):
        try:
            handle = win32api.GetStdHandle(which)
            if not handle or int(handle) in (0, -1):
                continue
            copy = win32api.DuplicateHandle(current, handle, current, 0, True, win32con.DUPLICATE_SAME_ACCESS)
        except Exception:
            continue  # No console or redirection (e.g. double-clicked icon).
        setattr(startup, slot, copy)
        duplicated.append(copy)
    if duplicated:
        startup.dwFlags |= win32con.STARTF_USESTDHANDLES
    return startup, duplicated


def launch_detached(target, arguments, wait=True, timeout=20, on_started=None, environment_overrides=None):
    """Bypass a remaining old IFEO rule, detach, and wait for the original program.

    The optional historical callback runs only after the process is released;
    its failure or refusal has no effect on the computation. Production gate
    compatibility calls do not supply it or environment overrides.
    """
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.WaitForDebugEvent.argtypes = [ctypes.POINTER(DebugEvent), wintypes.DWORD]
    kernel.ContinueDebugEvent.argtypes = [wintypes.DWORD, wintypes.DWORD, wintypes.DWORD]
    kernel.DebugActiveProcessStop.argtypes = [wintypes.DWORD]
    kernel.DebugSetProcessKillOnExit.argtypes = [wintypes.BOOL]
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    environment = {k:v for k,v in os.environ.items() if not k.startswith("_PYI_") and k not in ("_MEIPASS2", "PYINSTALLER_RESET_ENVIRONMENT")}
    if environment_overrides:
        environment.update(environment_overrides)
    frozen = getattr(sys, "frozen", False)
    startup, inherited = standard_handles()
    if frozen:
        kernel.SetDllDirectoryW(None)
    try:
        process, thread, pid, _ = win32process.CreateProcess(str(target), subprocess.list2cmdline(arguments), None, None, bool(inherited), 2 | 0x400, environment, None, startup)
    finally:
        if frozen:
            kernel.SetDllDirectoryW(str(sys._MEIPASS))
        for handle in inherited:
            handle.Close()
    attached = True
    try:
        # Windows creates the debug object with CreateProcess; this call cannot
        # be made before that object exists.
        if not kernel.DebugSetProcessKillOnExit(False):
            raise ctypes.WinError(ctypes.get_last_error())
        deadline = time.monotonic()+timeout
        while time.monotonic() < deadline:
            event = DebugEvent()
            if not kernel.WaitForDebugEvent(ctypes.byref(event), 500):
                if ctypes.get_last_error() == 121:
                    continue
                raise ctypes.WinError(ctypes.get_last_error())
            if event.code in (3, 6) and event.data[0]:
                kernel.CloseHandle(event.data[0])
            exception = event.data[0] & 0xffffffff if event.code == 1 else None
            initial_breakpoint = exception == 0x80000003
            result = 0x00010002 if event.code != 1 or initial_breakpoint else 0x80010001
            if not kernel.ContinueDebugEvent(event.pid, event.tid, result):
                raise ctypes.WinError(ctypes.get_last_error())
            if event.code == 5:
                attached = False
                break
            if initial_breakpoint:
                if not kernel.DebugActiveProcessStop(pid):
                    raise ctypes.WinError(ctypes.get_last_error())
                attached = False
                break
        if attached:
            raise TimeoutError("程序启动调试阶段超时，请管理员核对兼容性")
        if on_started:
            try:
                import psutil
                on_started(pid, psutil.Process(pid).create_time())
            except Exception:
                # Retained for callers of the old helper, never an admission
                # check. In particular, do not stop or suspend this process.
                record_failure("兼容观察回调", target, arguments)
        if wait:
            win32event.WaitForSingleObject(process, win32event.INFINITE)
            return win32process.GetExitCodeProcess(process)
        return pid
    finally:
        if attached:
            # Never terminate a permitted computation on wrapper failure.
            kernel.DebugSetProcessKillOnExit(False)
            kernel.DebugActiveProcessStop(pid)
        thread.Close()
        process.Close()


ERROR_ELEVATION_REQUIRED = 740


def launch_elevated(target, arguments, grant=None):
    """The program demands administrator rights (manifest or "run as administrator").

    Windows cannot elevate a process created under the debugger flag, so ask UAC
    to start an elevated copy of this compatibility wrapper. Old grant arguments
    are accepted by the helper but no longer checked or forwarded.
    """
    import win32event
    from portable_console.platform import elevated
    try:
        # UAC starts the helper in its own folder; carry the caller's working directory.
        flags = ["--gate-elevated", "--gate-cwd", os.getcwd(), "--gate-target", str(target)]
        handle = elevated([*flags, "--gate", *arguments])
    except PermissionError:
        raise ValueError("已取消 Windows 管理员确认，ANSYS 未启动。\n该程序设置为需要管理员权限运行，请在确认窗口中选择“是”。") from None
    if not handle:
        raise RuntimeError("管理员启动窗口未返回进程")
    try:
        win32event.WaitForSingleObject(handle, win32event.INFINITE)
        return win32process.GetExitCodeProcess(handle)
    finally:
        handle.Close()


def gate_elevated(target, arguments, cwd=None, grant=None):
    """Start the original program after Windows has granted elevation."""
    from portable_console.gate import same_program
    from portable_console.platform import admin
    if not admin():
        raise PermissionError("此启动方式仅用于管理员确认后的 ANSYS 启动")
    if not arguments or not same_program(arguments[0], target):
        raise ValueError(mismatch(target, arguments))
    if cwd and os.path.isdir(cwd):
        os.chdir(cwd)  # Journals and case files use paths relative to where the user started.
    return launch_detached(target, arguments)


def launch_permitted(target,arguments,pipe,permission):
    """Historical API: old grants and observation plans no longer gate a start."""
    return launch_detached(target,arguments)


def record_failure(step, target, arguments):
    """Append the traceback to a per-user log; never fails the caller."""
    try:
        import traceback
        from datetime import datetime
        base = Path(os.environ.get("LOCALAPPDATA") or Path.home()/"AppData"/"Local")/"LabConsole"
        base.mkdir(parents=True, exist_ok=True)
        log = base/"gate-error.log"
        if log.exists() and log.stat().st_size > 256*1024:
            log.replace(log.with_suffix(".old.log"))
        with log.open("a", encoding="utf-8") as handle:
            handle.write(f"\n=== {datetime.now():%Y-%m-%d %H:%M:%S} 步骤：{step}\n程序：{sys.executable}\n目标：{target}\n参数：{subprocess.list2cmdline(arguments)}\n")
            handle.write(traceback.format_exc())
        return log
    except Exception:
        return None


def mismatch(target, arguments):
    shown = arguments[0] if arguments else "（无）"
    return (f"兼容启动参数中的程序不一致，未启动。\n\n目标程序：{target}\n实际启动：{shown}\n\n"
            "请管理员使用新版控制台的“修复 / 更新服务”清理旧启动规则。")


def gate_launch(target, arguments, pipe, silent=False):
    """Pass through an old IFEO invocation without depending on monitoring."""
    from portable_console.gate import same_program
    step = "检查启动参数"
    try:
        if not arguments or not same_program(arguments[0], target):
            raise ValueError(mismatch(target, arguments))
        step = "启动程序"
        try:
            return launch_detached(target, arguments)
        except Exception as exc:
            if getattr(exc, "winerror", None) != ERROR_ELEVATION_REQUIRED:
                raise
        step = "以管理员身份启动程序"
        return launch_elevated(target, arguments)
    except Exception as exc:
        if isinstance(exc, ValueError):
            error = str(exc)
        else:
            detail = f"{type(exc).__name__}: {exc}"
            log = record_failure(step, target, arguments)
            error = (f"ANSYS 未能启动（步骤：{step}）。\n\n原因：{detail}\n\n"
                     "请先在控制台点“修复 / 更新服务”后重试；仍失败请把此窗口截图交给管理员。"
                     + (f"\n详细记录：{log}" if log else ""))
    if not silent:
        from tkinter import messagebox
        messagebox.showwarning("ANSYS 兼容启动", error)
    return 2
