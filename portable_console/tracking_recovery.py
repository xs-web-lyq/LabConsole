"""Narrow repair of tracked sessions sealed by an incorrect reboot decision.

This module only reads/writes the SQLite connections supplied by its caller.
It never imports Windows process, Job, GUI, service, or ledger constructors.
The caller must verify protected paths/backups, obtain administrator consent,
pause only the exact console host, and provide fresh read-only Windows evidence.
No process may be attached, moved, resumed, stopped, or otherwise controlled.

Evidence is private input, never a report. Its shape is::

    {"checked_at": epoch, "administrator": True, "backend_paused": True,
     "boot_guid": canonical_lowercase_guid, "entries": {
       registration_id: {"owner_sid": sid, "processes": [
         {"pid": pid, "created": epoch, "alive": True, "owner": account,
          "owner_sid": sid, "session_id": session, "auth_id": auth}],
         "groups": [{"group_id": id_or_none, "name": original_job_name,
          "reopened": True, "query_only": True,
          "members": [{"pid": pid, "created": epoch}]}]}}}

The provider must resolve the original account to a SID and read each process's
actual Windows token SID/session/authentication ID and creation time. Job facts
must come from opening the original named object with query access only and
handle-verifying membership; names/CPU/process lists alone are insufficient.
The provider is called again with the database write lock held. Callers must
not cache its facts or treat missing/denied queries as positive evidence.
"""
from __future__ import annotations

from contextlib import contextmanager
import hashlib
import json
import math
import re
import sqlite3
import uuid


SEAL_NOTE = "Windows 已重启；按最后确认时段封存，实际停止时刻待核实"
RECOVERY_NOTE = "已核实并恢复原任务归属；服务中断未知间隔不计时，等待新的可靠计算观测"
_ACTOR = "LabConsole.TrackingRecovery"
_ENTRY_IDENTITY = ("id", "student_id", "student", "owner", "purpose", "started", "session_token", "tracked")
_SESSION_IDENTITY = ("id", "entry_id", "root_pid", "root_created", "observer_file", "group_id", "server_pid", "server_created")
_REQUIRED = {
    "meta": {"key", "value"},
    "entries": set(_ENTRY_IDENTITY) | {"ended", "last_seen", "control_active", "note"},
    "audit": {"id", "entry_id", "actor", "changed", "before_json", "after_json"},
    "entry_intervals": {"id", "entry_id", "started", "ended", "last_seen"},
    "entry_processes": {"entry_id", "pid", "created", "last_seen", "ended"},
    "usage_sessions": set(_SESSION_IDENTITY) | {"state", "event", "closed", "observed_at", "ever_running"},
    "ownership_groups": {"entry_id", "group_name"},
    "launch_process_groups": {"group_id", "entry_id", "group_name", "target", "parent_group_id"},
    "process_group_members": {"group_id", "pid", "created"},
    "task_metadata": {"id", "entry_id", "title", "cores", "started", "last_seen", "published"},
    "task_sessions": {"task_id", "session_id"},
    "task_anchors": {"pid", "created", "task_id"},
}


class TrackingRecoveryError(ValueError):
    """A fixed, non-secret reason code suitable for a public recovery report."""

    def __init__(self, code):
        self.code = code
        super().__init__(code)


def _reject(code):
    raise TrackingRecoveryError(code)


def _finite(value):
    return type(value) in (int, float) and math.isfinite(value)


def _same(left, right, fields):
    return all(left.get(key) == right.get(key) for key in fields)


def _canonical(value):
    if isinstance(value, bytes):
        return {"sqlite_blob": value.hex()}
    if isinstance(value, dict):
        return {key: _canonical(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_canonical(item) for item in value]
    return value


def _encoded(value):
    return json.dumps(_canonical(value), sort_keys=True, ensure_ascii=False,
                      separators=(",", ":"), allow_nan=False)


def _digest(value):
    return hashlib.sha256(_encoded(value).encode("utf-8")).hexdigest()


def _rows(db, sql, args=()):
    cursor = db.execute(sql, args)
    names = [column[0] for column in cursor.description]
    return [dict(zip(names, row)) for row in cursor.fetchall()]


def _capture(db):
    # Quoted names come only from sqlite_master, never from a request body.
    schema = _rows(db, "SELECT type,name,tbl_name,sql FROM sqlite_master WHERE name NOT LIKE 'sqlite_%' ORDER BY type,name")
    tables = {}
    for item in schema:
        if item["type"] == "table":
            name = item["name"]
            tables[name] = sorted(_rows(db, 'SELECT * FROM "' + name.replace('"', '""') + '"'), key=_encoded)
    return {"schema": schema, "tables": tables}


@contextmanager
def _read_transaction(db):
    own = not db.in_transaction
    if own:
        db.execute("BEGIN")
    try:
        yield
    finally:
        if own:
            db.rollback()


def _schema(db, *, legacy_groups=False):
    tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    for table, required in _REQUIRED.items():
        if legacy_groups and table in ("launch_process_groups", "process_group_members") and table not in tables:
            continue
        if legacy_groups and table == "usage_sessions":
            required = required - {"group_id"}
        if not required.issubset({row[1] for row in db.execute("PRAGMA table_info(" + table + ")")}):
            _reject("schema_incompatible")


def _backup_snapshot(db):
    snapshot = _capture(db)
    # Old shared-Job databases predate the independent-group columns/tables.
    # Project defaults in memory only; never initialise/migrate the backup.
    for session in snapshot["tables"]["usage_sessions"]:
        session.setdefault("group_id", None)
    snapshot["tables"].setdefault("launch_process_groups", [])
    snapshot["tables"].setdefault("process_group_members", [])
    return snapshot


def _by_id(rows):
    return {row["id"]: row for row in rows}


def _select_ids(values):
    if (not isinstance(values, (list, tuple, set, frozenset)) or not values or len(values) > 100
            or any(not isinstance(value, str) or not value or len(value) > 128
                   or any(ord(c) < 32 for c in value) for value in values)):
        _reject("explicit_selection_required")
    return sorted(set(values))


def _evidence(evidence, ids, now):
    if not _finite(now) or now <= 0:
        _reject("invalid_recovery_time")
    if (not isinstance(evidence, dict) or evidence.get("administrator") is not True
            or evidence.get("backend_paused") is not True):
        _reject("administrator_and_paused_backend_required")
    checked = evidence.get("checked_at")
    if not _finite(checked) or not -1 <= now - checked <= 5:
        _reject("fresh_evidence_required")
    guid = evidence.get("boot_guid")
    try:
        if not isinstance(guid, str) or str(uuid.UUID(guid)) != guid or uuid.UUID(guid).int == 0:
            _reject("kernel_boot_identity_required")
    except (ValueError, AttributeError):
        _reject("kernel_boot_identity_required")
    if not isinstance(evidence.get("entries"), dict) or set(evidence["entries"]) != set(ids):
        _reject("complete_evidence_required")


def _device(snapshot):
    rows = [row["value"] for row in snapshot["tables"]["meta"] if row["key"] == "device_id"]
    return rows[0] if len(rows) == 1 and isinstance(rows[0], str) and rows[0] else None


def _job_name(device, key):
    namespace = hashlib.sha256(device.encode("utf-8")).hexdigest()[:24]
    group = hashlib.sha256(key.encode("utf-8")).hexdigest()[:32]
    return "Local\\LabConsole.Usage." + namespace + "." + group


def _stable_evidence(evidence):
    result = {key: evidence[key] for key in ("administrator", "backend_paused", "boot_guid")}
    result["entries"] = {}
    for entry_id, private in evidence["entries"].items():
        groups = [{**group, "members": sorted(group["members"], key=_encoded)} for group in private["groups"]]
        result["entries"][entry_id] = {**private, "processes": sorted(private["processes"], key=_encoded),
                                       "groups": sorted(groups, key=_encoded)}
    return result


def _entry_check(current, backup, entry_id, evidence, now):
    tables, old = current["tables"], backup["tables"]
    row, original = _by_id(tables["entries"]).get(entry_id), _by_id(old["entries"]).get(entry_id)
    if row is None or original is None:
        _reject("registration_missing")
    if original["tracked"] != 1 or original["ended"] is not None or row["tracked"] != 1:
        _reject("backup_not_open_tracked_registration")
    if not _same(row, original, _ENTRY_IDENTITY):
        _reject("registration_identity_mismatch")
    if (row["note"] != SEAL_NOTE or row["control_active"] != 0 or not _finite(row["started"])
            or not _finite(row["ended"])
            or row["ended"] != row["last_seen"] or row["ended"] < row["started"]):
        _reject("not_reboot_sealed_registration")
    try:
        prefix, session, auth = row["session_token"].split(":", 2)
        session_id = int(session)
    except (ValueError, AttributeError):
        _reject("registration_token_invalid")
    if not re.fullmatch(r"[1-9][0-9]{8,11}", prefix) or session != str(session_id) or session_id < 0 or not auth:
        _reject("registration_token_invalid")
    audits = [item for item in tables["audit"] if item["entry_id"] == entry_id]
    if not audits:
        _reject("reboot_audit_missing")
    audit = max(audits, key=lambda item: item["id"])
    try:
        before, after = json.loads(audit["before_json"]), json.loads(audit["after_json"])
    except (TypeError, ValueError):
        _reject("reboot_audit_invalid")
    if (not isinstance(before, dict) or not isinstance(after, dict) or after != row
            or audit["actor"] != original["owner"] or not _same(before, original, _ENTRY_IDENTITY)
            or before.get("ended") is not None or before.get("control_active") not in (0, 1)
            or not _finite(audit["changed"]) or not row["ended"] <= audit["changed"] <= now
            or not _finite(before.get("last_seen"))
            or row["ended"] != max(before["started"], min(before["last_seen"], audit["changed"]))):
        _reject("latest_audit_not_reboot_seal")
    if not _finite(original["last_seen"]) or not original["started"] <= original["last_seen"] <= before["last_seen"]:
        _reject("backup_observation_invalid")
    for other in tables["entries"]:
        if other["id"] == entry_id:
            continue
        if (other["started"] >= audit["changed"] and other["owner"].casefold() == row["owner"].casefold()):
            _reject("subsequent_registration_requires_review")
        if (other["ended"] is None and (other["tracked"] == 0 or other["control_active"] == 1)
                and other["student_id"] == row["student_id"] and other["purpose"] == row["purpose"]):
            _reject("active_registration_conflict")
    intervals = [span for span in tables["entry_intervals"] if span["entry_id"] == entry_id]
    if not intervals or any(span["ended"] is None for span in intervals):
        _reject("closed_intervals_required")
    by_span = _by_id(intervals)
    for span in old["entry_intervals"]:
        if span["entry_id"] != entry_id:
            continue
        present = by_span.get(span["id"])
        if present is None or not _same(present, span, ("id", "entry_id", "started")):
            _reject("interval_history_changed")
        if span["ended"] is not None and present != span:
            _reject("interval_history_changed")
        if span["ended"] is None and (not _finite(present["ended"]) or present["ended"] > row["ended"]
                                     or present["last_seen"] != present["ended"]):
            _reject("interval_history_changed")
    original_sessions = [item for item in old["usage_sessions"] if item["entry_id"] == entry_id]
    sessions = [item for item in tables["usage_sessions"] if item["entry_id"] == entry_id]
    if not original_sessions or set(_by_id(sessions)) != set(_by_id(original_sessions)):
        _reject("session_binding_changed")
    recovered = [item for item in original_sessions if item["closed"] == 0]
    if not recovered:
        _reject("backup_live_sessions_required")
    now_sessions = _by_id(sessions)
    private = evidence.get(entry_id)
    if not isinstance(private, dict) or not re.fullmatch(r"S-1-[0-9]+(?:-[0-9]+)+", str(private.get("owner_sid", ""))):
        _reject("original_owner_sid_required")
    facts = private.get("processes")
    groups = private.get("groups")
    if not isinstance(facts, list) or not isinstance(groups, list):
        _reject("complete_evidence_required")
    identities = {}
    for fact in facts:
        if (not isinstance(fact, dict) or type(fact.get("pid")) is not int or fact["pid"] <= 0
                or not _finite(fact.get("created")) or fact["created"] <= 0):
            _reject("process_evidence_invalid")
        key = (fact["pid"], fact["created"])
        if key in identities:
            _reject("process_evidence_invalid")
        identities[key] = fact
    group_evidence = {}
    for group in groups:
        if (not isinstance(group, dict) or (group.get("group_id") is not None and not isinstance(group["group_id"], str))
                or group.get("group_id") in group_evidence or not isinstance(group.get("members"), list)):
            _reject("job_evidence_invalid")
        group_evidence[group.get("group_id")] = group
    tasks = {item["id"] for item in old["task_metadata"] if item["entry_id"] == entry_id}
    current_tasks = {item["id"]: item for item in tables["task_metadata"] if item["entry_id"] == entry_id}
    if not tasks or tasks != set(current_tasks):
        _reject("task_binding_changed")
    for metadata in old["task_metadata"]:
        if metadata["id"] in tasks and not _same(metadata, current_tasks[metadata["id"]],
                ("id", "entry_id", "title", "cores", "started", "published")):
            _reject("task_metadata_changed")
    links = [item for item in old["task_sessions"] if item["task_id"] in tasks]
    if links != [item for item in tables["task_sessions"] if item["task_id"] in tasks]:
        _reject("task_binding_changed")
    anchors = [item for item in old["task_anchors"] if item["task_id"] in tasks]
    if anchors != [item for item in tables["task_anchors"] if item["task_id"] in tasks]:
        _reject("task_binding_changed")
    for session_before in original_sessions:
        present = now_sessions[session_before["id"]]
        if session_before["closed"]:
            if present != session_before:
                _reject("closed_session_history_changed")
            continue
        if (not _same(present, session_before, _SESSION_IDENTITY) or present["closed"] != 1
                or present["state"] != "unknown" or present["event"] != "service_recovery"
                or not _finite(present["observed_at"]) or not _finite(session_before["observed_at"])
                or not session_before["observed_at"] <= present["observed_at"] <= audit["changed"]
                or not session_before["ever_running"] <= present["ever_running"] <= 1):
            _reject("not_reboot_sealed_session")
        if not any(link["session_id"] == present["id"] for link in links):
            _reject("task_binding_changed")
        group_id = present["group_id"]
        table, key, value = ("launch_process_groups", "group_id", group_id) if group_id else ("ownership_groups", "entry_id", entry_id)
        bound = [item for item in old[table] if item[key] == value and item["entry_id"] == entry_id]
        if len(bound) != 1 or bound != [item for item in tables[table] if item[key] == value and item["entry_id"] == entry_id]:
            _reject("original_job_binding_changed")
        group = group_evidence.get(group_id)
        expected_name = _job_name(_device(backup), group_id or entry_id)
        if (bound[0]["group_name"] != expected_name or not isinstance(group, dict)
                or group.get("name") != expected_name or group.get("reopened") is not True
                or group.get("query_only") is not True or not isinstance(group.get("members"), list)):
            _reject("original_job_not_verified")
        if (type(present["root_pid"]) is not int or present["root_pid"] <= 0 or not _finite(present["root_created"])
                or not 0 < present["root_created"] <= now
                or (present["server_pid"] is None) != (present["server_created"] is None)
                or (present["server_pid"] is not None and (type(present["server_pid"]) is not int
                    or present["server_pid"] <= 0 or not _finite(present["server_created"])
                    or not 0 < present["server_created"] <= now))):
            _reject("session_process_identity_invalid")
        primary = ((present["server_pid"], present["server_created"]) if present["server_pid"] is not None
                   else (present["root_pid"], present["root_created"]))
        fact = identities.get(primary)
        if not fact or fact.get("alive") is not True:
            _reject("original_process_not_alive")
        if (not isinstance(fact.get("owner"), str) or fact["owner"].casefold() != row["owner"].casefold()
                or fact.get("owner_sid") != private["owner_sid"] or type(fact.get("session_id")) is not int
                or fact["session_id"] != session_id or fact.get("auth_id") != auth):
            _reject("original_process_identity_mismatch")
        if not any(isinstance(member, dict) and (member.get("pid"), member.get("created")) == primary
                   for member in group["members"]):
            _reject("original_process_not_in_job")
        if not any((item["pid"], item["created"]) == primary and item["entry_id"] == entry_id
                   and item["ended"] is None for item in tables["entry_processes"]):
            _reject("live_process_binding_missing")
        if not any((item["pid"], item["created"]) == primary and item["entry_id"] == entry_id
                   and item["ended"] is None for item in old["entry_processes"]):
            _reject("backup_live_process_binding_missing")
        for source in (tables, old):
            membership = [item for item in source["process_group_members"]
                          if (item["pid"], item["created"]) == primary]
            if ((group_id is None and membership) or (group_id is not None and
                    (len(membership) != 1 or membership[0]["group_id"] != group_id))):
                _reject("original_process_group_changed")
    recovered_ids = {item["id"] for item in recovered}
    affected_tasks = {link["task_id"] for link in links if link["session_id"] in recovered_ids}
    return {"row": row, "before": before, "sessions": [now_sessions[item["id"]] for item in recovered],
            "prefix": prefix, "task_count": len(affected_tasks)}


def _plan(db, backup_db, selected_ids, evidence, now):
    ids = _select_ids(selected_ids)
    _evidence(evidence, ids, now)
    _schema(db)
    if backup_db is None:
        _reject("backup_required")
    _schema(backup_db, legacy_groups=True)
    current, backup = _capture(db), _backup_snapshot(backup_db)
    if not _device(current) or _device(current) != _device(backup):
        _reject("device_identity_mismatch")
    plans = [_entry_check(current, backup, entry_id, evidence["entries"], now) for entry_id in ids]
    prefixes = {item["prefix"] for item in plans}
    if len(prefixes) != 1:
        _reject("single_original_boot_prefix_required")
    prefix = next(iter(prefixes))
    marker = current["tables"].get("console_boot_identity", [])
    if marker and marker != [{"singleton": 1, "boot_guid": evidence["boot_guid"], "token_prefix": prefix}]:
        _reject("boot_identity_mapping_conflict")
    # Publishing a mapping must not make the next host invalidate an unrelated
    # registration created with another prefix during the incident.
    if any(row["tracked"] == 1 and row["ended"] is None and not row["session_token"].startswith(prefix + ":")
           for row in current["tables"]["entries"]):
        _reject("other_open_boot_prefix_conflict")
    digest = _digest({"current": current, "backup": backup, "ids": ids, "evidence": _stable_evidence(evidence)})
    preview = {"eligible": True, "reason": "eligible", "digest": digest,
               "registration_count": len(plans), "session_count": sum(len(item["sessions"]) for item in plans),
               "task_count": sum(item["task_count"] for item in plans),
               "entries": [{"id": item["row"]["id"], "session_count": len(item["sessions"]),
                            "task_count": item["task_count"]} for item in plans],
               "unknown_gap_charged": False, "process_control_operations": False}
    return preview, plans, current, prefix


def plan_recovery(db, backup_db, selected_ids, evidence, now):
    """Read-only, private-evidence validation with an allowlisted public digest.

    Connections must already exist; no schema is initialised. Refusals raise a
    fixed TrackingRecoveryError code without names, SIDs, tokens, or paths.
    """
    if backup_db is None:
        _reject("backup_required")
    try:
        with _read_transaction(db), _read_transaction(backup_db):
            return _plan(db, backup_db, selected_ids, evidence, now)[0]
    except sqlite3.Error:
        raise TrackingRecoveryError("recovery_database_error") from None


def apply_recovery(db, backup_db, selected_ids, expected_digest, evidence_provider, now):
    """Re-probe under BEGIN IMMEDIATE, compare the plan, and atomically repair.

    The caller keeps the host paused through commit and only then starts the
    fixed backend. Existing closed accounting intervals, all task metadata,
    original session tokens and native ownership bindings remain unchanged.
    A fresh reliable calculation event may open a *new* interval later. ``now``
    may be a clock callable; it is evaluated after the fresh evidence probe,
    so slow read-only native queries never require a fabricated timestamp.
    """
    if (not isinstance(expected_digest, str) or not re.fullmatch(r"[0-9a-f]{64}", expected_digest)
            or not callable(evidence_provider)):
        _reject("reviewed_plan_required")
    if db.in_transaction or backup_db is None or backup_db.in_transaction:
        _reject("independent_transaction_required")
    db.execute("BEGIN IMMEDIATE")
    try:
        with _read_transaction(backup_db):
            try:
                evidence = evidence_provider()
            except Exception:
                raise TrackingRecoveryError("evidence_probe_failed") from None
            repaired_at = now() if callable(now) else now
            preview, plans, before, prefix = _plan(db, backup_db, selected_ids, evidence, repaired_at)
            if preview["digest"] != expected_digest:
                _reject("reviewed_plan_changed")
            db.execute("""CREATE TABLE IF NOT EXISTS console_boot_identity(
                singleton INTEGER PRIMARY KEY CHECK(singleton=1),boot_guid TEXT NOT NULL,token_prefix TEXT NOT NULL)""")
            db.execute("INSERT OR IGNORE INTO console_boot_identity(singleton,boot_guid,token_prefix) VALUES(1,?,?)",
                       (evidence["boot_guid"], prefix))
            expected_entries, expected_sessions, new_audits = {}, {}, []
            for plan in plans:
                row = plan["row"]
                note = (plan["before"]["note"] + "；" if plan["before"]["note"] else "") + RECOVERY_NOTE
                restored = {**row, "ended": None, "control_active": plan["before"]["control_active"], "note": note}
                db.execute("UPDATE entries SET ended=NULL,control_active=?,note=? WHERE id=?",
                           (restored["control_active"], note, row["id"]))
                expected_entries[row["id"]] = restored
                for session in plan["sessions"]:
                    restored_session = {**session, "closed": 0, "state": "unknown", "event": "service_recovery", "observed_at": repaired_at}
                    db.execute("UPDATE usage_sessions SET closed=0,state='unknown',event='service_recovery',observed_at=? WHERE id=?",
                               (repaired_at, session["id"]))
                    expected_sessions[session["id"]] = restored_session
                audit_before, audit_after = json.dumps(row, ensure_ascii=False), json.dumps(restored, ensure_ascii=False)
                cursor = db.execute("INSERT INTO audit(entry_id,actor,changed,before_json,after_json) VALUES(?,?,?,?,?)",
                                    (row["id"], _ACTOR, repaired_at, audit_before, audit_after))
                new_audits.append({"id": cursor.lastrowid, "entry_id": row["id"], "actor": _ACTOR,
                                   "changed": repaired_at, "before_json": audit_before, "after_json": audit_after})
            expected_tables = {name: list(rows) for name, rows in before["tables"].items()}
            expected_tables["entries"] = [expected_entries.get(row["id"], row) for row in expected_tables["entries"]]
            expected_tables["usage_sessions"] = [expected_sessions.get(row["id"], row) for row in expected_tables["usage_sessions"]]
            expected_tables["audit"].extend(new_audits)
            expected_tables["console_boot_identity"] = [{"singleton": 1, "boot_guid": evidence["boot_guid"], "token_prefix": prefix}]
            after = _capture(db)
            expected_tables = {name: sorted(rows, key=_encoded) for name, rows in expected_tables.items()}
            if after["tables"] != expected_tables:
                _reject("recovery_readback_mismatch")
            # No trigger/index/table may have been changed except the new
            # dedicated boot mapping table created by this transaction.
            old_schema = [item for item in before["schema"] if item["name"] != "console_boot_identity"]
            new_schema = [item for item in after["schema"] if item["name"] != "console_boot_identity"]
            if old_schema != new_schema:
                _reject("recovery_readback_mismatch")
            db.commit()
            return {**preview, "applied": True, "recovery_verified": True, "recovered_at": repaired_at}
    except sqlite3.Error:
        db.rollback()
        raise TrackingRecoveryError("recovery_database_error") from None
    except BaseException:
        db.rollback()
        raise
