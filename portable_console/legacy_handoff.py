"""Read-only eligibility for explicitly handing off old manual registrations.

Windows owner identity is supplied by authenticated IPC, never request fields.
This narrow path does not grant launch permission or adopt any existing task.
"""
from __future__ import annotations


HANDOFF_NOTE = "旧版手工登记已手动交接；按当前时刻结束手工登记计时（不是算例计算时长）；已有 Fluent 未停止，旧算例未重新归属"
_BINDINGS = ("entry_intervals", "entry_processes", "usage_sessions", "launch_grants",
             "ownership_groups", "launch_process_groups", "task_metadata")


def _columns(db, table):
    # All table names originate from this fixed internal list.
    return {row[1] for row in db.execute("PRAGMA table_info(" + table + ")")}


def rejection(db, row, owner):
    """Return a fixed reason, or None for an unbound same-owner legacy row."""
    if not row:
        return "missing_registration"
    if not isinstance(owner, str) or row["owner"].casefold() != owner.casefold():
        return "different_windows_owner"
    if row["tracked"] != 0:
        return "managed_registration"
    if row["ended"] is not None:
        return "registration_already_ended"
    if row["control_active"] != 0:
        return "legacy_control_state_unknown"
    for table in _BINDINGS:
        if "entry_id" not in _columns(db, table):
            return "binding_schema_unknown"
        if db.execute("SELECT 1 FROM " + table + " WHERE entry_id=? LIMIT 1", (row["id"],)).fetchone():
            return "registration_has_binding"
    # Group members normally link through the group/entry tables above. Reject
    # a direct legacy-key association too, rather than overlooking a malformed
    # hybrid record. No PID is opened and no group is queried here.
    for table in ("process_group_members", "launch_group_roots"):
        if "group_id" not in _columns(db, table):
            return "binding_schema_unknown"
        if db.execute("SELECT 1 FROM " + table + " WHERE group_id=? LIMIT 1", (row["id"],)).fetchone():
            return "registration_has_binding"
    return None


def candidates(db, owner):
    """Allowlisted IDs only; old tokens are never returned or reassigned."""
    rows = [dict(row) for row in db.execute("SELECT * FROM entries WHERE tracked=0 AND ended IS NULL ORDER BY started,id")
            if isinstance(owner, str) and row["owner"].casefold() == owner.casefold()]
    return {"legacy_pending_ids": [row["id"] for row in rows],
            "legacy_handoff_ids": [row["id"] for row in rows if rejection(db, row, owner) is None]}


def require_eligible(db, row, owner):
    reason = rejection(db, row, owner)
    if reason:
        messages = {
            "missing_registration": "旧版手工登记不存在",
            "different_windows_owner": "只能交接当前 Windows 账号的旧版手工登记",
            "managed_registration": "此记录是新版跟踪登记，请使用原有让出操作功能",
            "registration_already_ended": "该旧版手工登记已结束，不能重复交接",
            "legacy_control_state_unknown": "旧版手工登记状态待核实，未进行交接",
            "binding_schema_unknown": "旧版手工登记的关联结构无法核实，未进行交接",
            "registration_has_binding": "旧版手工登记存在任务或计时关联，请管理员核对；未交接或停止计算",
        }
        raise ValueError(messages[reason])
