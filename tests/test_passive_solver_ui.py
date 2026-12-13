"""Passive UI contract tests: mocked IPC, fake widgets, no real installations."""
from types import SimpleNamespace

import pytest

from portable_console import app as ui, people
from portable_console.solver_usage_dialog import (
    SolverUsageWindow, ConfirmationWindow, batch_id, confirmation_body, period_body,
    current_friday, selected_registration,
)
from local_usage.store import parse_stamp
from test_ui_requests import requests, Variable, Widget


def variable(value=""):
    result = Variable()
    result.set(value)
    return result


def test_start_ignores_past_purpose_and_keeps_identity_only(requests, monkeypatch):
    host = requests.app
    host.registered = False
    host.fields = {"student": variable(" Synthetic "), "student_id": variable(" A "),
                   "purpose": variable("must not be resubmitted")}
    host.load_people = lambda: None
    host.refresh = lambda: None
    remembered = []
    monkeypatch.setattr(people, "remember", lambda *values: remembered.append(values))
    host.start()
    requests.root.complete_all()
    assert requests.calls == [{"action": "start", "student": "Synthetic", "student_id": "A", "purpose": ""}]
    assert remembered == [("Synthetic", "A", "")]


def test_recent_identity_does_not_restore_an_old_purpose():
    host = ui.ConsoleApp.__new__(ui.ConsoleApp)
    host.fields = {"student": variable(), "student_id": variable()}
    host.fill_person({"student": "Synthetic", "student_id": "A", "purpose": "old case"})
    assert {key: value.get() for key, value in host.fields.items()} == {"student": "Synthetic", "student_id": "A"}


def test_passive_archive_is_available_for_old_logon_and_never_stops_a_batch(requests, monkeypatch):
    host = requests.app
    host.solver_mode = True
    host.current = host.finishable = set()
    host.archiveable = {"old"}
    host.registered = False
    host.selected = lambda: {"id": "old", "student": "Synthetic", "student_id": "A", "tracked": 1,
                              "pending_review": True, "archived": False}
    host.refresh = lambda: None
    prompts = []
    monkeypatch.setattr(ui.messagebox, "askyesno", lambda title, text, **kwargs: prompts.append(text) or True)
    monkeypatch.setattr(ui.uuid, "uuid4", lambda: SimpleNamespace(hex="one-user-submission"))
    host.update_action_state()
    assert host.end_button.state == "normal"
    host.finish()
    requests.root.complete_all()
    assert requests.calls == [{"action": "archive_registration", "id": "old", "request_id": "one-user-submission"}]
    assert "不会停止计算" in prompts[0] and "继续运行并归原使用人" in prompts[0]


def test_legacy_archive_explains_manual_accounting_is_not_solver_end(requests, monkeypatch):
    host = requests.app
    host.solver_mode = True
    host.selected = lambda: {"id": "old", "student": "Synthetic", "student_id": "A", "legacy": True, "tracked": 0}
    prompts = []
    monkeypatch.setattr(ui.messagebox, "askyesno", lambda title, text, **kwargs: prompts.append(text) or False)
    host.finish()
    assert not requests.calls
    assert "原起止口径" in prompts[0] and "归档时间不能证明求解结束" in prompts[0]
    assert "不自动补算" in prompts[0]


def test_legacy_pending_does_not_block_a_new_passive_registration(requests):
    host = requests.app
    host.solver_mode = True
    host.registered = False
    host.legacy_pending = True
    host.archiveable = {"old"}
    host.update_action_state()
    assert host.start_button.state == host.end_button.state == "normal"


def test_archive_status_does_not_claim_the_solver_has_stopped():
    host = ui.ConsoleApp.__new__(ui.ConsoleApp)
    host.solver_mode, host.current = True, set()
    assert host.row_status({"id": "a", "archived": True, "ended": 100}, 0) == "已归档 · 原任务继续跟踪"
    assert host.row_status({"id": "b", "pending_review": True}, 0).startswith("▲ 待核实")


def test_request_failure_callback_is_delivered_without_replaying(requests):
    errors = []
    requests.responses.append(ValueError("synthetic validation rejected"))
    requests.app.request({"action": "solver_list"}, lambda result: pytest.fail("failed read succeeded"), failure=errors.append)
    requests.root.complete_all()
    assert len(errors) == 1 and errors[0].startswith("synthetic validation rejected")
    assert requests.calls == [{"action": "solver_list"}]


def test_period_contract_matches_monitoring_friday_week():
    assert period_body("solver_report", "week", "2026-12-11") == {
        "action": "solver_report", "period": "week", "week_ending": "2026-12-11"}
    assert period_body("solver_export", "month", "2026-12") == {
        "action": "solver_export", "period": "month", "month": "2026-12"}
    for kind, value in (("week", "2026-12-07"), ("week", "2026-2-6"),
                        ("month", "2026-13"), ("month", "2026-2")):
        with pytest.raises(ValueError):
            period_body("solver_report", kind, value)


def test_current_week_defaults_to_its_friday():
    from datetime import datetime
    from local_usage.store import TZ
    assert current_friday(datetime(2026, 12, 5, tzinfo=TZ)) == "2026-12-11"
    assert current_friday(datetime(2026, 12, 11, tzinfo=TZ)) == "2026-12-11"
    assert current_friday(datetime(2026, 12, 12, tzinfo=TZ)) == "2026-12-18"


def test_manual_confirmation_accepts_an_older_registration_id_outside_recent_choices():
    choices = {f"Synthetic · {number}": f"recent-{number}" for number in range(200)}
    assert selected_registration("Synthetic · 199", choices) == "recent-199"
    assert selected_registration("  older-registration-201  ", choices) == "older-registration-201"
    assert selected_registration("   ", choices) == ""


@pytest.mark.parametrize("version", ["2.3", "2.5.8", "unknown", None])
def test_unsafe_old_backend_is_readonly_and_cannot_submit_legacy_mutations(requests, monkeypatch, version):
    host = requests.app
    host.old_backend_readonly = ui.backend_mode(version) == "readonly"
    host.registered = False
    host.finishable = {"old"}
    host.selected = lambda: {"id": "old", "student": "Synthetic", "student_id": "A"}
    host.update_action_state()
    host.start()
    host.finish()
    assert host.start_button.state == host.end_button.state == "disabled"
    assert requests.calls == []
    assert "修复 / 更新旁路后台" in host.status.get()
    monkeypatch.setattr(ui, "VERSION", "2.6.0")
    assert ui.compatible_backend("2.6.0")
    assert not ui.compatible_backend("2.5.11")


@pytest.mark.parametrize("version", ["2.5.9", "2.5.10", "2.5.11"])
def test_legacy_compatibility_keeps_registration_and_safe_finish_available(requests, monkeypatch, version):
    host = requests.app
    mode = ui.backend_mode(version)
    assert mode == "legacy"
    host.old_backend_readonly, host.solver_mode = mode == "readonly", mode == "solver"
    host.registered, host.legacy_pending = False, False
    host.fields = {"student": variable("Synthetic"), "student_id": variable("A")}
    host.current = host.finishable = {"old"}
    row = {"id": "old", "student": "Synthetic", "student_id": "A", "tracked": 1}
    host.selected = lambda: row
    host.load_people = host.refresh = lambda: None
    monkeypatch.setattr(people, "remember", lambda *values: None)
    monkeypatch.setattr(ui.messagebox, "askyesno", lambda *args, **kwargs: True)
    host.update_action_state()
    assert host.start_button.state == host.end_button.state == "normal"
    host.start()
    requests.root.complete_all()
    host.awaiting_readback = False
    requests.responses.append({"entry": row, "continued": True})
    host.finish()
    requests.root.complete_all()
    host.archive_row(row)
    assert requests.calls == [{"action": "start", "student": "Synthetic", "student_id": "A", "purpose": ""},
                              {"action": "finish", "id": "old"}]
    assert "旧后台请使用“结束旧版登记”" in host.status.get()


def test_passive_backend_requires_current_version_and_every_declared_capability(monkeypatch):
    monkeypatch.setattr(ui, "VERSION", "2.6.0")
    capabilities = sorted(ui.PASSIVE_CAPABILITIES)
    assert ui.backend_mode("2.6.0", capabilities) == "solver"
    for missing in capabilities:
        assert ui.backend_mode("2.6.0", [item for item in capabilities if item != missing]) == "readonly"
    assert ui.backend_mode("2.6.0", None) == "readonly"
    assert ui.backend_mode("2.5.11", capabilities) == "legacy"


def test_manual_confirmation_is_explicit_and_keeps_idempotency_key():
    body = confirmation_body({"batch_id": "batch-a"}, "registration-a", "2026-12-10 10:00:00",
                             "2026-12-10 11:00:00", " verified output ", "submission-a")
    assert body == {"action": "solver_confirm", "batch_id": "batch-a", "registration_id": "registration-a",
                    "started": parse_stamp("2026-12-10 10:00:00"), "ended": parse_stamp("2026-12-10 11:00:00"),
                    "note": "verified output", "request_id": "submission-a"}
    known = confirmation_body({"id": "batch-b", "registration_id": "immutable-owner"}, "someone-else",
                              "2026-12-10 10:00:00", "2026-12-10 11:00:00", "verified", "submission-b")
    assert "registration_id" not in known
    assert batch_id({"batch_id": "batch-a", "id": "other"}) == "batch-a"


@pytest.mark.parametrize("registration,start,end,note", [
    (None, "2026-12-10 10:00:00", "2026-12-10 11:00:00", "verified"),
    ("r", "2026-12-10 11:00:00", "2026-12-10 10:00:00", "verified"),
    ("r", "2026-12-10 10:00:00", "2026-12-10 11:00:00", ""),
    ("r", "2026-12-10 10:00:00", "2026-12-10 11:00:00", "bad\nnote"),
])
def test_confirmation_never_invents_missing_times_owner_or_evidence(registration, start, end, note):
    with pytest.raises(ValueError):
        confirmation_body({"id": "b"}, registration, start, end, note, "request")


def test_history_read_failure_releases_its_ui_busy_state(requests):
    view = SolverUsageWindow.__new__(SolverUsageWindow)
    view.app = requests.app
    view.app.solver_mode = True
    view.window = SimpleNamespace(winfo_exists=lambda: True)
    view.busy, view.buttons, view.status = False, [Widget()], variable()
    requests.responses.append(ValueError("synthetic unavailable"))
    assert view.request({"action": "solver_list"}, lambda result: None)
    assert view.busy and view.buttons[0].state == "disabled"
    requests.root.complete_all()
    assert not view.busy and view.buttons[0].state == "normal"
    assert "synthetic unavailable" in view.status.get()


def test_export_uses_backend_action_not_gui_file_generation():
    view = SolverUsageWindow.__new__(SolverUsageWindow)
    view.window = None
    view.period, view.period_value, view.status = variable("month"), variable("2026-12"), variable()
    sent = []
    def request(body, done):
        sent.append(body)
        done({"directory": "C:/synthetic/reports", "files": ["summary.csv", "details.csv"]})
    view.request = request
    view.export_report()
    assert sent == [{"action": "solver_export", "period": "month", "month": "2026-12"}]
    assert "C:/synthetic/reports" in view.status.get()


def test_real_tk_passive_views_use_only_mocked_async_actions(monkeypatch):
    """Exercise real widgets while all transport and registry conveniences are fake."""
    import tkinter as tk
    from portable_console.solver_usage_dialog import open_solver_usage
    root = tk.Tk()
    root.withdraw()
    monkeypatch.setattr(ui.ConsoleApp, "update_autostart", lambda self: None)
    monkeypatch.setattr(people, "recent", lambda: [])
    monkeypatch.setattr(ui, "apply_icon", lambda window: None)
    calls = []
    at = parse_stamp("2026-12-10 10:00:00")
    registration = dict(id="current", student="Synthetic", student_id="A", owner="AUDIT\\shared",
                        started=at, ended=None, tracked=1, control_active=1, last_seen=at + 3600,
                        solver_seconds=3600, batch_count=1, pending_review=True, archived=False, purpose="")
    archived = {**registration, "id": "history", "archived": True, "archived_at": at + 20}
    full_history = [registration] + [{**archived, "id": f"history-{number}"} for number in range(200)]
    def call(pipe, body, **options):
        calls.append(dict(body))
        if body["action"] == "list":
            is_history = body.get("include_archived")
            offset, limit = body.get("offset", 0), body.get("limit", 100)
            return dict(owner="AUDIT\\shared", server={"server_name": "Synthetic server"}, version=ui.VERSION,
                        entries=full_history[offset:offset + limit] if is_history else [registration, archived],
                        current_ids=["current"], registered=True, active_count=1,
                        total=len(full_history) if is_history else 1,
                        has_more=bool(is_history and offset + limit < len(full_history)),
                        now=at + 3600, gate={"enabled": False, "targets": [], "needs_recovery": False},
                        capabilities=["solver_usage_v1", "archive_registration", "solver_confirmation"])
        if body["action"] == "solver_list":
            return dict(batches=[dict(batch_id="batch", registration_id="current", state="unknown", started=at,
                                     last_seen=at + 3600, automatic_seconds=3600, manual_seconds=0, pending_review=True)],
                        registrations=full_history[:200], registrations_total=201, registrations_truncated=True,
                        total=1, has_more=False)
        if body["action"] == "solver_report":
            return dict(report=dict(begin=at, end=at + 3600, basis="solver-only-v1", ledger_revision=1,
                                    summary=[dict(student="Synthetic", student_id=f"A{i}", automatic_hours=1,
                                                  manual_hours=0, total_hours=1, pending_review=True) for i in range(200)],
                                    summary_total=250, summary_truncated=True))
        if body["action"] == "solver_export":
            return dict(directory="C:/synthetic/reports", files=["summary.csv", "details.csv"])
        raise AssertionError("unexpected action: " + body["action"])
    class InlineThread:
        def __init__(self, target, **options):
            self.target = target
        def start(self):
            self.target()
    monkeypatch.setattr(ui, "call", call)
    monkeypatch.setattr(ui.threading, "Thread", InlineThread)
    try:
        app = ui.ConsoleApp(root, pipe="LabConsole.Test.PassiveUI", auto_setup=False)
        app.refresh()
        root.update()
        assert set(app.fields) == {"student", "student_id"}
        assert app.tree.get_children() == ("current",)
        assert app.banner_buttons == {}
        assert app.end_button.cget("text") == "结束并归档"
        view = open_solver_usage(app)
        view.window.withdraw()
        root.update()
        assert view.batch_tree.get_children() == ("batch",)
        assert len(view.registrations) == 200
        assert view.history_tree.get_children() == ()
        assert view.period.get() == "周报" and view.period_value.get() == current_friday()
        view.tabs.select(view.history_tab)
        root.update()
        assert len(view.history_tree.get_children()) == 100
        assert view.history_tree.get_children()[0] == "current"
        assert view.history_has_more
        view.next_history_page()
        root.update()
        assert len(view.history_tree.get_children()) == 100 and view.history_offset == 100
        view.next_history_page()
        root.update()
        assert view.history_tree.get_children() == ("history-199",) and not view.history_has_more
        assert "history-199" not in view.registrations
        view.history_tree.selection_set("history-199")
        view.copy_registration_id()
        assert view.window.clipboard_get() == "history-199"
        sent = []
        def confirm(body, done, mutation=False, failed=None):
            sent.append(body)
            return True
        original_request = view.request
        view.request = confirm
        confirmation = ConfirmationWindow(view, {"batch_id": "unbound-batch"})
        confirmation.registration.set("history-199")
        confirmation.started.set("2026-12-10 10:00:00")
        confirmation.ended.set("2026-12-10 11:00:00")
        confirmation.note.set("verified historical batch")
        confirmation.submit()
        assert sent[0]["registration_id"] == "history-199"
        assert sent[0]["action"] == "solver_confirm"
        confirmation.window.destroy()
        view.request = original_request
        view.load_report()
        root.update()
        assert view.report_tree.item("0", "values")[2:5] == ("1.000", "0.000", "1.000")
        assert len(view.report_tree.get_children()) == 200
        assert "仅预览前200名，共250名；导出包含完整汇总" in view.report_note.get()
        assert "仅预览前200名，共250名；导出包含完整汇总" in view.status.get()
        view.export_report()
        root.update()
        assert "C:/synthetic/reports" in view.status.get()
        assert {body["action"] for body in calls} == {"list", "solver_list", "solver_report", "solver_export"}
        history_reads = [body for body in calls if body.get("include_archived") and body["action"] == "list"]
        assert history_reads == [{"action": "list", "include_archived": True, "offset": offset, "limit": 100}
                                 for offset in (0, 100, 200)]
        assert next(body for body in calls if body["action"] == "solver_report")["period"] == "week"
        app.month.set("2026-12")
        app.report_shortcut("month")
        root.update()
        assert view.tabs.select() == str(view.report_tab)
        assert view.period.get() == "月报" and view.period_value.get() == "2026-12"
        assert view.chart.find_all()
        app.history_reports()
        assert view.tabs.select() == str(view.batch_tab)
        app.report_shortcut("week", True)
        root.update()
        assert any(c["action"] == "solver_export" and c["period"] == "week" for c in calls)
        assert app.cards["gate"].get() == "不拦截"
    finally:
        for job in root.tk.call("after", "info"):
            # Toplevel callbacks are owned by that widget, not the root.
            # Cancel timers here and let each widget free its own Tcl commands.
            root.tk.call("after", "cancel", job)
        root.destroy()
