"""Read launch core counts only from an existing task's pinned identities.

No discovery, process control, CPU inference, ownership adoption or ledger write
is performed here. The returned plan is suitable for review before a caller
updates only previously unknown auxiliary metadata.
"""
from __future__ import annotations

import math
import ntpath
import re

import psutil


def bound_session_cores(executable, arguments):
    """Parse an already-bound local Fluent wrapper, including -host/-node.

    This must not be used for launch authorization or deciding whether a new
    window needs a title. Internal wrappers are eligible only after the caller
    proves their original task identity.
    """
    if not isinstance(executable, str) or ntpath.basename(executable).casefold() != "fluent.exe":
        return None, "not_fluent"
    if (not isinstance(arguments, list) or not arguments or
            any(not isinstance(value, str) or "\0" in value for value in arguments)):
        return None, "invalid_arguments"
    args = arguments[1:]
    if any(re.match(r"^-(?:cnf|ssh|rsh|scheduler|machine|hosts?file)", value, re.I) for value in args):
        return None, "remote_arguments"
    values = []
    for index, argument in enumerate(args):
        if argument == "-t":
            value = args[index + 1] if index + 1 < len(args) else ""
        elif argument.startswith("-t"):
            value = argument[2:]
        else:
            continue
        if not re.fullmatch(r"[1-9][0-9]{0,5}", value) or not 1 <= int(value) <= 4096:
            return None, "invalid_cores"
        values.append(int(value))
    if not values:
        return None, "missing_cores"
    if len(values) != 1:
        return None, "conflicting_cores"
    return values[0], "verified_launch_cores"


def probe_bound_process(pid, created):
    """Hold a query-only Windows handle while reading this exact live process.

    Keeping the original process object referenced prevents its PID from being
    recycled during exe/cmdline reads. Both waits refer to that same handle, and
    neither process termination rights nor resource-setting rights are opened.
    Arbitrary command lines and paths never leave this function.
    """
    if (type(pid) is not int or pid <= 0 or type(created) not in (int, float)
            or not math.isfinite(created) or created <= 0):
        return {"status": "rejected", "cores": None, "reason": "invalid_identity"}
    import win32api
    import win32event
    import pywintypes

    handle = None
    try:
        handle = win32api.OpenProcess(0x1000 | 0x100000, False, pid)
        if win32event.WaitForSingleObject(handle, 0) != 258:
            return {"status": "gone", "cores": None, "reason": "process_exited"}
        process = psutil.Process(pid)
        if process.create_time() != created:
            return {"status": "rejected", "cores": None, "reason": "identity_changed"}
        cores, reason = bound_session_cores(process.exe(), process.cmdline())
        if win32event.WaitForSingleObject(handle, 0) != 258:
            return {"status": "gone", "cores": None, "reason": "process_exited"}
        return {"status": "verified", "cores": cores, "reason": reason}
    except psutil.NoSuchProcess:
        return {"status": "gone", "cores": None, "reason": "process_exited"}
    except (psutil.Error, OSError, pywintypes.error) as error:
        gone = getattr(error, "winerror", None) in (87, 1168)
        return {"status": "gone" if gone else "unreadable", "cores": None,
                "reason": "process_exited" if gone else "process_unreadable"}
    finally:
        if handle is not None:
            handle.Close()


def _rows(connection, query, parameters=()):
    cursor = connection.execute(query, parameters)
    names = [column[0] for column in cursor.description]
    return [dict(zip(names, row)) for row in cursor.fetchall()]


def collect_core_backfill(connection, *, probe=probe_bound_process, task_ids=None):
    """Return a SELECT-only plan for currently unknown per-task launch cores.

    Each plan contains task_id, registration_id, cores, reason, candidates and
    verified evidence. Candidate identities come exclusively from this task's
    original database links, never all members of a registration's shared Job.
    ``probe(pid, created)`` is injectable for entirely synthetic tests.
    """
    if isinstance(task_ids, str):
        raise ValueError("task_ids must be a collection of task identifiers")
    selected = None if task_ids is None else set(task_ids)
    result = []
    cache = {}
    for task in _rows(connection, "SELECT id,entry_id FROM task_metadata WHERE cores IS NULL ORDER BY id"):
        if selected is not None and task["id"] not in selected:
            continue
        plan = {"task_id": task["id"], "registration_id": task["entry_id"], "cores": None,
                "reason": "no_open_session", "candidates": [], "evidence": []}
        sessions = _rows(connection, """SELECT s.* FROM usage_sessions s JOIN task_sessions t
            ON t.session_id=s.id WHERE t.task_id=? AND s.entry_id=? AND s.closed=0""",
            (task["id"], task["entry_id"]))
        if not sessions:
            result.append(plan)
            continue
        candidates = {(row["pid"], row["created"]) for row in _rows(connection, """SELECT a.pid,a.created
            FROM task_anchors a JOIN entry_processes p ON p.pid=a.pid AND p.created=a.created
            WHERE a.task_id=? AND p.entry_id=? AND p.ended IS NULL""", (task["id"], task["entry_id"]))}
        for session in sessions:
            for prefix in ("root", "server"):
                if session.get(prefix + "_pid") is not None and session.get(prefix + "_created") is not None:
                    candidates.add((session[prefix + "_pid"], session[prefix + "_created"]))
        plan["candidates"] = [{"pid": pid, "created": created} for pid, created in sorted(candidates)]
        blockers = set()
        reasons = set()
        for pid, created in sorted(candidates):
            key = (pid, created)
            if key not in cache:
                try:
                    cache[key] = probe(pid, created)
                except Exception:
                    cache[key] = {"status": "unreadable", "cores": None, "reason": "process_unreadable"}
            observation = cache[key]
            reason = observation.get("reason", "process_unreadable")
            reasons.add(reason)
            if reason in {"remote_arguments", "conflicting_cores", "invalid_cores", "invalid_arguments"}:
                blockers.add(reason)
            cores = observation.get("cores")
            if observation.get("status") == "verified" and type(cores) is int and 1 <= cores <= 4096:
                plan["evidence"].append({"pid": pid, "created": created, "cores": cores})
        values = {observation["cores"] for observation in plan["evidence"]}
        if blockers:
            plan["reason"] = sorted(blockers)[0]
        elif len(values) == 1:
            plan["cores"], plan["reason"] = values.pop(), "verified_launch_cores"
        elif len(values) > 1:
            plan["reason"] = "conflicting_evidence"
        elif not candidates:
            plan["reason"] = "no_bound_candidate"
        elif "identity_changed" in reasons:
            plan["reason"] = "identity_changed"
        elif "process_unreadable" in reasons:
            plan["reason"] = "process_unreadable"
        else:
            plan["reason"] = "no_verified_core_argument"
        result.append(plan)
    return result
