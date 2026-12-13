"""Stop the ANSYS computation of a Windows session once its registration ends.

Only processes of the registering Windows account, in the registering login
session, whose program file lies inside a gated ANSYS installation (plus their
child processes) are terminated. Other users and sessions are never touched.
"""
import ctypes
import ntpath
import os
import re

import psutil

from portable_console.gate import normalize


def install_roots(targets):
    """`...\\ANSYS Inc\\v232\\fluent\\ntbin\\win64\\fluent.exe` -> `...\\ansys inc\\v232\\`.

    The version folder holds Fluent's solver (cx/fl), MPI and Workbench processes.
    Without a version folder only the gated program itself is matched.
    """
    roots = set()
    for target in targets:
        path = normalize(target)
        if not path:
            continue
        parts = path.split("\\")
        for index in range(len(parts)-2, 0, -1):
            if re.fullmatch(r"v\d{3}", parts[index]):
                roots.add("\\".join(parts[:index+1])+"\\")
                break
        else:
            roots.add(path)
    return roots


def session_of(pid):
    value = ctypes.c_ulong()
    return value.value if ctypes.windll.kernel32.ProcessIdToSessionId(pid, ctypes.byref(value)) else None


def matches(exe, roots):
    exe = normalize(exe or "")
    return bool(exe) and any(exe == root or (root.endswith("\\") and exe.startswith(root)) for root in roots)


def find(roots, session_id, owner):
    found = {}
    for process in psutil.process_iter(["exe", "username"]):
        try:
            if process.pid == os.getpid() or not matches(process.info["exe"], roots):
                continue
            if (process.info["username"] or "").casefold() != owner.casefold() or session_of(process.pid) != session_id:
                continue
            found[process.pid] = process
            for child in process.children(recursive=True):
                if child.pid != os.getpid() and session_of(child.pid) == session_id:
                    found.setdefault(child.pid, child)
        except psutil.Error:
            continue
    return list(found.values())


def stop(targets, session_id, owner, wait=2):
    """Terminate the session's ANSYS processes; returns how many were stopped."""
    roots = install_roots(targets)
    if not roots or session_id is None:
        return 0
    processes = find(roots, session_id, owner)
    for process in processes:
        try:
            process.kill()
        except psutil.Error:
            pass
    gone, _ = psutil.wait_procs(processes, timeout=wait)
    return len(gone)
