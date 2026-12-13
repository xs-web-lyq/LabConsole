"""Windows job membership for a newly authorised launch, without process limits.

The caller must attach the verified root before it can create children (the gate
does this while the initial debugger event blocks the new process).  These jobs
only retain ownership.  They never terminate processes or change resource limits.

Microsoft documents that ordinary CreateProcess descendants inherit membership,
and that a job is destroyed after both its final handle and final process leave:
https://learn.microsoft.com/en-us/windows/win32/procthread/job-objects

WMI/service-launched children and incompatible pre-existing job hierarchies need
separate verification.  Assignment/query failures must remain visible to callers;
an empty successful membership result is different from an unavailable query.
"""

from __future__ import annotations

import ctypes
from ctypes import wintypes
import hashlib
import math
import os
from pathlib import Path
import subprocess
import sys
import threading
import time

import psutil
import pywintypes
import win32api
import win32con
import win32event
import win32job
import win32process


class ProcessGroupError(RuntimeError):
    """Native membership could not be established or reliably queried."""

    def __init__(self, message, *, winerror=None, diagnostics=None):
        super().__init__(message)
        self.winerror = winerror
        # The caller may safely log or send these explicitly selected facts.
        # They contain no executable arguments, environment, user or credentials.
        self.diagnostics = dict(diagnostics or {})


class ProcessIdentityError(ProcessGroupError):
    """The supplied PID no longer identifies the authorised process."""


_QUERY_PROCESS = 0x1000  # PROCESS_QUERY_LIMITED_INFORMATION
_SYNCHRONIZE = 0x100000
_SET_QUOTA = 0x100
_TERMINATE_ACCESS = 0x1  # Required by AssignProcessToJobObject; never exercised.
_JOB_ACCESS = 0x1 | 0x4  # JOB_OBJECT_ASSIGN_PROCESS | JOB_OBJECT_QUERY
_kernel = ctypes.WinDLL("kernel32", use_last_error=True)
_is_in_job = _kernel.IsProcessInJob
_is_in_job.argtypes = (wintypes.HANDLE, wintypes.HANDLE, ctypes.POINTER(wintypes.BOOL))
_is_in_job.restype = wintypes.BOOL


def _belongs(process, job):
    result = wintypes.BOOL()
    if not _is_in_job(int(process), int(job), ctypes.byref(result)):
        raise ctypes.WinError(ctypes.get_last_error())
    return bool(result.value)


def _native_error(exc):
    """Retain the original Windows code across RuntimeError wrappers."""
    seen = set()
    while exc is not None and id(exc) not in seen:
        seen.add(id(exc))
        value = getattr(exc, "winerror", None)
        if isinstance(value, int):
            return value
        exc = exc.__cause__
    return None


def _session_id(pid):
    try:
        return int(win32process.ProcessIdToSessionId(pid))
    except (AttributeError, OSError, pywintypes.error):
        # Diagnostics must not become an additional launch prerequisite.
        session = wintypes.DWORD()
        if _kernel.ProcessIdToSessionId(int(pid), ctypes.byref(session)):
            return int(session.value)
        return None


class ProcessGroups:
    """Stable named jobs, recoverable while any member remains alive.

    ``namespace`` should identify the installation and Windows boot.  Job names
    use the current Windows session's Local namespace; the SYSTEM backend must
    reopen them in its original session.  ``close`` only releases our handles.
    The opaque key can identify a legacy entry or an independent launch chain;
    the historical ``entry_id`` argument name and naming scheme stay compatible.
    """

    def __init__(self, namespace):
        if namespace is None or not str(namespace).strip():
            raise ValueError("A stable, non-empty process-group namespace is required")
        self._namespace = hashlib.sha256(str(namespace).encode("utf-8")).hexdigest()[:24]
        self._handles = {}
        self._keepers = {}
        self._lock = threading.RLock()
        self._closed = False

    def name(self, entry_id):
        if entry_id is None or not str(entry_id).strip():
            raise ValueError("An entry identity is required")
        entry = hashlib.sha256(str(entry_id).encode("utf-8")).hexdigest()[:32]
        return f"Local\\LabConsole.Usage.{self._namespace}.{entry}"

    @staticmethod
    def _unlimited(handle):
        # Do not attach to a colliding/pre-existing job with destructive limits.
        try:
            info = win32job.QueryInformationJobObject(
                handle, win32job.JobObjectExtendedLimitInformation)
            ui = win32job.QueryInformationJobObject(handle, win32job.JobObjectBasicUIRestrictions)
        except pywintypes.error as exc:
            raise ProcessGroupError(f"Cannot inspect ownership job: {exc}") from exc
        if info["BasicLimitInformation"]["LimitFlags"] or ui["UIRestrictionsClass"]:
            raise ProcessGroupError("The ownership job has unexpected limits; assignment refused")

    def _job(self, entry_id, *, create=False):
        if self._closed:
            raise ProcessGroupError("Process-group handles have been closed")
        name = self.name(entry_id)
        if name in self._handles:
            return self._handles[name]
        try:
            handle = win32job.OpenJobObject(_JOB_ACCESS, False, name)
        except pywintypes.error as exc:
            if exc.winerror != 2:  # Only absent object means no recoverable group.
                raise ProcessGroupError(f"Cannot reopen ownership job: {exc}") from exc
            if not create:
                return None
            try:
                handle = win32job.CreateJobObject(None, name)
            except pywintypes.error as create_exc:
                raise ProcessGroupError(f"Cannot create ownership job: {create_exc}") from create_exc
        try:
            self._unlimited(handle)
        except Exception:
            handle.Close()
            raise
        self._handles[name] = handle
        return handle

    def attach(self, entry_id, pid, created):
        """Assign exactly this newly authorised process; propagate any failure.

        The open process handle is retained throughout validation and assignment.
        Its PID cannot be recycled while we hold that object reference.  Creation
        time is queried with psutil's same representation as the grant validator.
        """
        if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
            raise ProcessIdentityError("A valid process identity is required")
        try:
            created = float(created)
        except (TypeError, ValueError) as exc:
            raise ProcessIdentityError("A valid process creation time is required") from exc
        if not math.isfinite(created) or created <= 0:
            raise ProcessIdentityError("A valid process creation time is required")
        with self._lock:
            process = None
            diagnostic = {
                "operation": "open_process", "pid": pid,
                "expected_created": created, "observed_created": None,
                "group_name": self.name(entry_id),
                "caller_pid": os.getpid(), "caller_session": _session_id(os.getpid()),
                "process_session": _session_id(pid),
                "process_in_any_job": None, "process_in_target_job": None,
            }
            try:
                process = win32api.OpenProcess(
                    _QUERY_PROCESS | _SYNCHRONIZE | _SET_QUOTA | _TERMINATE_ACCESS,
                    False, int(pid))
                diagnostic["operation"] = "validate_identity"
                if win32event.WaitForSingleObject(process, 0) != 258:
                    raise ProcessIdentityError("The authorised root has already exited")
                actual = psutil.Process(int(pid)).create_time()
                diagnostic["observed_created"] = actual
                if actual != created:
                    raise ProcessIdentityError("Process creation time differs; PID reuse rejected")
                diagnostic["operation"] = "open_group"
                handle = self._job(entry_id, create=True)
                diagnostic["operation"] = "query_membership"
                diagnostic["process_in_any_job"] = _belongs(process, 0)
                diagnostic["process_in_target_job"] = _belongs(process, handle)
                if not diagnostic["process_in_target_job"]:
                    diagnostic["operation"] = "assign_process_to_job"
                    win32job.AssignProcessToJobObject(handle, process)
                diagnostic["operation"] = "confirm_membership"
                if not _belongs(process, handle):
                    raise ProcessGroupError("Windows did not confirm ownership-job membership")
                diagnostic["process_in_target_job"] = True
                diagnostic["operation"] = "preserve_group_name"
                self._keep_name(entry_id, handle)
                return self.name(entry_id)
            except ProcessGroupError as exc:
                exc.winerror = _native_error(exc)
                exc.diagnostics = {**diagnostic, **exc.diagnostics}
                raise
            except (OSError, pywintypes.error, psutil.Error) as exc:
                raise ProcessGroupError(f"Cannot establish process ownership: {exc}",
                    winerror=_native_error(exc), diagnostics=diagnostic) from exc
            finally:
                if process is not None:
                    process.Close()

    def _keep_name(self, entry_id, handle):
        """A minimal independent owner preserves the name across host crashes.

        Although the job object itself survives with living members, Windows
        removes its name after the last handle closes.  Retaining an independent
        handle is therefore required for reliable OpenJobObject recovery.
        """
        name = self.name(entry_id)
        if name in self._keepers and self._keepers[name].poll() is None:
            return
        ready = win32event.CreateEvent(None, True, False, None)
        copies = []
        try:
            current = win32api.GetCurrentProcess()
            for source in (handle, ready):
                copies.append(win32api.DuplicateHandle(
                    current, source, current, 0, True, win32con.DUPLICATE_SAME_ACCESS))
            startup = subprocess.STARTUPINFO()
            startup.lpAttributeList = {"handle_list": [int(value) for value in copies]}
            command = self._keeper_command()
            command.extend(str(int(value)) for value in copies)
            environment = {key: value for key, value in os.environ.items()
                if not key.startswith("_PYI_")}
            environment["PYINSTALLER_RESET_ENVIRONMENT"] = "1"
            keeper = subprocess.Popen(command,
                cwd=str(Path(__file__).resolve().parents[1]),
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                startupinfo=startup, close_fds=True, env=environment,
                creationflags=subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP)
            if win32event.WaitForSingleObject(ready, 30000) != 0:
                raise ProcessGroupError("The ownership keeper did not confirm its inherited job handle")
            if keeper.poll() is not None:
                raise ProcessGroupError("The ownership keeper exited before launch confirmation")
            self._keepers[name] = keeper
        except ProcessGroupError:
            raise
        except (OSError, pywintypes.error) as exc:
            raise ProcessGroupError(f"Cannot preserve ownership-job identity: {exc}") from exc
        finally:
            for copy in copies:
                copy.Close()
            ready.Close()

    @staticmethod
    def _keeper_command():
        if getattr(sys, "frozen", False):
            return [sys.executable, "--usage-group-keeper"]
        return [sys.executable, "-m", "portable_console.process_group", "--keep"]

    def members(self, entry_id):
        """Return living, handle-verified members, including orphaned children.

        A process may exit between enumeration and opening.  Those exits are
        skipped.  Access denial or other uncertainty is raised, never translated
        to an empty list that could incorrectly settle a student's usage.
        """
        with self._lock:
            handle = self._job(entry_id)
            if handle is None:
                return []
            try:
                pids = win32job.QueryInformationJobObject(
                    handle, win32job.JobObjectBasicProcessIdList)
            except pywintypes.error as exc:
                raise ProcessGroupError(f"Cannot enumerate ownership job: {exc}") from exc
            result = []
            for pid in pids:
                process = None
                try:
                    process = win32api.OpenProcess(_QUERY_PROCESS | _SYNCHRONIZE, False, pid)
                    if win32event.WaitForSingleObject(process, 0) != 258 or not _belongs(process, handle):
                        continue
                    fact = psutil.Process(pid)
                    created, parent = fact.create_time(), fact.ppid()
                    if win32event.WaitForSingleObject(process, 0) == 258:
                        result.append({"pid": pid, "created": created, "ppid": parent})
                except psutil.NoSuchProcess:
                    continue
                except pywintypes.error as exc:
                    if exc.winerror in (87, 1168):  # Process vanished before OpenProcess.
                        continue
                    raise ProcessGroupError(f"Cannot query ownership-job member {pid}: {exc}") from exc
                except (OSError, psutil.Error) as exc:
                    raise ProcessGroupError(f"Cannot query ownership-job member {pid}: {exc}") from exc
                finally:
                    if process is not None:
                        process.Close()
            return result

    def exists(self, entry_id):
        """Confirm a usable native group still exists, without creating one.

        A missing named object is different from an existing, successfully
        queried empty group.  Recovery must freeze unknown usage in the former
        case; only the latter can positively confirm all members have exited.
        Access denial and invalid cached handles remain explicit failures.
        """
        with self._lock:
            handle = self._job(entry_id)
            if handle is None:
                return False
            try:
                win32job.QueryInformationJobObject(
                    handle, win32job.JobObjectBasicAccountingInformation)
            except pywintypes.error as exc:
                raise ProcessGroupError(f"Cannot confirm ownership job: {exc}") from exc
            return True

    def close(self):
        """Release handles only.  No terminate API and no kill-on-close flag."""
        with self._lock:
            for handle in self._handles.values():
                handle.Close()
            self._handles.clear()
            self._closed = True


def keeper_main(job_handle, ready_handle):
    """Internal entry point; holds only explicitly inherited native handles.

    A frozen executable must route ``--usage-group-keeper JOB READY`` here before
    setup/UI handling.  This process never opens a PID, writes data or controls a
    member.  It exits naturally as soon as the group has no living processes.
    """
    job_handle, ready_handle = int(job_handle), int(ready_handle)
    try:
        ProcessGroups._unlimited(job_handle)
        # Prove the inherited handle is usable before the caller resumes its root.
        win32job.QueryInformationJobObject(job_handle, win32job.JobObjectBasicAccountingInformation)
        win32event.SetEvent(ready_handle)
        while win32job.QueryInformationJobObject(
                job_handle, win32job.JobObjectBasicAccountingInformation)["ActiveProcesses"]:
            time.sleep(0.5)
        return 0
    finally:
        win32api.CloseHandle(ready_handle)
        win32api.CloseHandle(job_handle)


if __name__ == "__main__":
    if len(sys.argv) != 4 or sys.argv[1] != "--keep":
        raise SystemExit("This is an internal ownership-handle keeper")
    raise SystemExit(keeper_main(sys.argv[2], sys.argv[3]))
