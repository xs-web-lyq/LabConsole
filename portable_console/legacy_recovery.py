"""Narrow SQLite-only repair for legacy registrations sealed by one migration.

The planner never writes. Applying requires the exact pre-upgrade row and its
matching, latest migration audit; only that registration's manual fields are
restored. No controller, process, session, device identity or whole DB is restored.
The caller is responsible for administrator/version checks and protected paths.
"""
from __future__ import annotations

import json
import math


SEAL_NOTE = "旧版未结束登记已封存；缺少结束观测，未追加未知时长，原始记录保留于升级备份"
RECOVERY_NOTE = "旧版登记恢复：依据升级前备份与迁移审计恢复为未结束手工登记；未关联旧算例。"
_IDENTITY = ("id", "started", "student", "student_id", "owner", "purpose", "session_token")
_SEALED = (*_IDENTITY, "ended", "last_seen", "control_active", "tracked", "note")
_REQUIRED_CURRENT = set(_SEALED)
_REQUIRED_BACKUP = set(_IDENTITY) | {"ended", "note"}


def _rows(db, query, values=()):
    cursor = db.execute(query, values)
    columns = [column[0] for column in cursor.description]
    return [dict(zip(columns, row)) for row in cursor.fetchall()]


def _columns(db, table):
    # Only fixed internal table names are passed here.
    return {row[1] for row in db.execute("PRAGMA table_info(" + table + ")")}


def _legacy(row):
    if row is None:
        return None
    return {**row, "tracked": row.get("tracked", 0), "control_active": row.get("control_active", 0),
            "last_seen": row.get("last_seen")}


def _device(db):
    if db is None or not {"key", "value"}.issubset(_columns(db, "meta")):
        return None
    rows = _rows(db, "SELECT value FROM meta WHERE key='device_id'")
    return rows[0]["value"] if len(rows) == 1 and isinstance(rows[0]["value"], str) and rows[0]["value"].strip() else None


def _preview(row, reason):
    return {"id": row.get("id"), "student": row.get("student"), "student_id": row.get("student_id"),
            "purpose": row.get("purpose"), "started": row.get("started"), "old_ended": row.get("ended"),
            "eligible": reason == "eligible", "reason": reason}


def _same(left, right, fields):
    return all(left.get(field) == right.get(field) for field in fields)


def _finite(value):
    return type(value) in (int, float) and math.isfinite(value)


def _check(db, backup, row, original, same_device):
    if backup is None:
        return "backup_missing"
    if not same_device:
        return "device_mismatch"
    if row is None:
        return "current_entry_missing"
    if original is None:
        return "backup_entry_missing"
    if original["tracked"] != 0 or original["control_active"] != 0:
        return "backup_not_legacy_manual"
    if original["ended"] is not None:
        return "backup_registration_closed"
    if row["tracked"] != 0:
        return "current_not_legacy_manual"
    if not _same(row, original, _IDENTITY):
        return "registration_identity_mismatch"
    if row["ended"] is None:
        return "already_open"
    if row["note"] != SEAL_NOTE:
        return "current_not_migration_sealed"
    if (not _finite(row["started"]) or not _finite(row["ended"]) or
            row["ended"] != row["last_seen"] or row["ended"] < row["started"] or row["control_active"] != 0):
        return "sealed_fields_mismatch"
    if original["last_seen"] is not None and (not _finite(original["last_seen"]) or original["last_seen"] < original["started"]):
        return "backup_observation_invalid"
    if not {"id", "entry_id", "changed", "before_json", "after_json", "actor"}.issubset(_columns(db, "audit")):
        return "migration_audit_missing"
    audits = _rows(db, "SELECT * FROM audit WHERE entry_id=? ORDER BY id DESC", (row["id"],))
    if not audits:
        return "migration_audit_missing"
    audit = audits[0]
    if audit["actor"] != original["owner"]:
        return "latest_audit_not_original_migration"
    try:
        before = _legacy(json.loads(audit["before_json"]))
        after = _legacy(json.loads(audit["after_json"]))
    except (ValueError, TypeError):
        return "migration_audit_invalid"
    if not isinstance(before, dict) or not isinstance(after, dict):
        return "migration_audit_invalid"
    if before.get("ended") is not None or not _same(before, original, _SEALED):
        return "latest_audit_not_original_migration"
    if not _same(after, row, _SEALED) or after.get("note") != SEAL_NOTE:
        return "latest_audit_not_original_migration"
    if not _finite(audit["changed"]) or audit["changed"] < row["ended"]:
        return "migration_audit_invalid"
    expected_end = max(before["started"], min(before["last_seen"] or before["started"], audit["changed"]))
    if expected_end != row["ended"]:
        return "sealed_fields_mismatch"
    for table, reason in (("entry_intervals", "has_usage_intervals"),
                          ("entry_processes", "has_process_binding"),
                          ("usage_sessions", "has_session_binding"),
                          ("launch_grants", "has_launch_grant"),
                          ("ownership_groups", "has_ownership_group"),
                          ("launch_process_groups", "has_ownership_group"),
                          ("task_metadata", "has_task_metadata")):
        if "entry_id" in _columns(db, table):
            if db.execute("SELECT 1 FROM " + table + " WHERE entry_id=? LIMIT 1", (row["id"],)).fetchone():
                return reason
    if db.execute("""SELECT 1 FROM entries WHERE id!=? AND student_id=? AND purpose=? AND ended IS NULL
            AND (tracked=0 OR control_active=1) LIMIT 1""", (row["id"], row["student_id"], row["purpose"])).fetchone():
        return "active_registration_conflict"
    # An old manual entry cannot be reopened across a later handoff. Different
    # students, purposes, boot/session tokens, and already closed registrations
    # still prove that this Windows operator has registered after migration.
    # Python casefold also covers owner names beyond SQLite's ASCII NOCASE.
    later = _rows(db, "SELECT owner FROM entries WHERE id!=? AND started>=?",
                  (row["id"], audit["changed"]))
    if any(other["owner"].casefold() == row["owner"].casefold() for other in later):
        return "subsequent_registration_requires_review"
    if not isinstance(original["note"], str):
        return "backup_note_invalid"
    return "eligible"


def _plan(db, backup_db):
    if not _REQUIRED_CURRENT.issubset(_columns(db, "entries")):
        raise ValueError("Current registration schema is incompatible with this narrow repair")
    current = {row["id"]: _legacy(row) for row in _rows(db, "SELECT * FROM entries")}
    if backup_db is not None:
        if not _REQUIRED_BACKUP.issubset(_columns(backup_db, "entries")):
            raise ValueError("Backup registration schema is incompatible with this narrow repair")
        original = {row["id"]: _legacy(row) for row in _rows(backup_db, "SELECT * FROM entries")}
    else:
        original = {}
    device = _device(db)
    same_device = bool(device and device == _device(backup_db))
    selected = {key for key, row in current.items() if row["note"] == SEAL_NOTE}
    selected.update(key for key, row in original.items() if row["tracked"] == 0 and row["ended"] is None)
    plans = []
    for entry_id in sorted(selected):
        row, before = current.get(entry_id), original.get(entry_id)
        reason = _check(db, backup_db, row, before, same_device)
        plans.append((_preview(row or before, reason), row, before))
    return plans


def plan_recovery(db, backup_db):
    """Return a read-only allowlisted preview; no owner, token or paths escape."""
    return [preview for preview, _, _ in _plan(db, backup_db)]


def apply_recovery(db, backup_db, selected_ids, now):
    """Revalidate under one write transaction and repair only selected safe IDs.

    Unsafe/stale selections are explicitly skipped. Any update/audit failure
    rolls back every applied row. A caller's existing transaction is never
    committed or nested, and no backup table or whole-file state is restored.
    """
    if isinstance(selected_ids, str) or not isinstance(selected_ids, (list, tuple, set, frozenset)):
        raise ValueError("Select registration identifiers explicitly")
    if any(not isinstance(value, str) or not value for value in selected_ids):
        raise ValueError("Select registration identifiers explicitly")
    selected = set(selected_ids)
    if not _finite(now):
        raise ValueError("A finite repair timestamp is required")
    if db.in_transaction:
        raise ValueError("Recovery requires its own transaction")
    db.execute("BEGIN IMMEDIATE")
    try:
        plans = {preview["id"]: (preview, row, original) for preview, row, original in _plan(db, backup_db)}
        applied, skipped, expected = [], [], {}
        for entry_id in sorted(selected):
            if entry_id not in plans:
                skipped.append({"id": entry_id, "eligible": False, "reason": "not_a_recovery_candidate"})
                continue
            preview, row, original = plans[entry_id]
            if not preview["eligible"]:
                skipped.append(preview)
                continue
            if now < row["started"]:
                raise ValueError("Repair timestamp cannot precede registration start")
            note = (original["note"] + "；" if original["note"] else "") + RECOVERY_NOTE
            restored = {**row, "ended": None, "last_seen": original["last_seen"],
                        "control_active": original["control_active"], "note": note}
            count = db.execute("""UPDATE entries SET ended=NULL,last_seen=?,control_active=?,note=?
                WHERE id=? AND tracked=0 AND ended=? AND last_seen=? AND note=?""",
                (restored["last_seen"], restored["control_active"], note, entry_id,
                 row["ended"], row["last_seen"], SEAL_NOTE)).rowcount
            if count != 1:
                raise RuntimeError("Registration changed while applying narrow recovery")
            db.execute("INSERT INTO audit(entry_id,actor,changed,before_json,after_json) VALUES(?,?,?,?,?)",
                       (entry_id, "LabConsole.LegacyRecovery", now,
                        json.dumps(row, ensure_ascii=False), json.dumps(restored, ensure_ascii=False)))
            applied.append(preview)
            expected[entry_id] = restored
        # Verify after all writes, including audit triggers, while the write
        # lock is still held. A later selected row must not silently change an
        # earlier restored registration either.
        for entry_id, restored in expected.items():
            readback = _rows(db, "SELECT * FROM entries WHERE id=?", (entry_id,))
            if len(readback) != 1 or readback[0] != restored:
                raise RuntimeError("Recovered registration readback did not match the exact intended row")
        db.commit()
        return {"applied": applied, "skipped": skipped, "recovery_verified": bool(applied)}
    except BaseException:
        db.rollback()
        raise
