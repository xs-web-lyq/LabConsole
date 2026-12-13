"""Request state tests use mocked IPC; the Tk fixture owns only its tiny window."""
from collections import deque
import logging
import os
from pathlib import Path
import subprocess
import sys
import threading
from types import SimpleNamespace

import pytest

from portable_console import app as ui
from portable_console import client_diagnostics


class Widget:
    def __init__(self):
        self.state = "normal"
        self.history = []

    def configure(self, **options):
        if "state" in options:
            self.state = options["state"]
            self.history.append(self.state)


class Variable:
    def __init__(self):
        self.value = ""

    def set(self, value):
        self.value = value

    def get(self):
        return self.value


class Root:
    def __init__(self):
        self.callbacks = deque()

    def after(self, delay, callback, *args):
        self.callbacks.append((callback, args))

    def complete_one(self):
        callback, args = self.callbacks.popleft()
        callback(*args)

    def complete_all(self):
        while self.callbacks:
            self.complete_one()


def configure_app(root, start, end, name):
    app = ui.ConsoleApp.__new__(ui.ConsoleApp)
    app.root, app.pipe = root, "LabConsole.Test.UIRequests"
    app.start_button, app.end_button, app.name_box = start, end, name
    app.busy = app.polling = app.mutating = False
    app.pending_mutation = None
    app.awaiting_readback = False
    app.connected = app.registered = app.first_response = True
    app.current = {"original-entry"}
    app.auto_setup = True
    app.setup_attempted = app.setup_running = False
    app.connection_error = ""
    app.status = Variable()
    app.notices, app.repairs = [], []
    app.card = lambda *values: app.notices.append(("card", values))
    app.set_pill = lambda *values: app.notices.append(("pill", values))
    app.set_gate_banner = lambda *values: app.notices.append(("gate", values))
    app.setup = lambda **options: app.repairs.append(options)
    return app


@pytest.fixture
def requests(monkeypatch):
    root = Root()
    start, end, name = Widget(), Widget(), Widget()
    name.master = SimpleNamespace(grid_slaves=lambda row: [start, name])
    app = configure_app(root, start, end, name)
    app.update_action_state()
    calls, responses, messages, logs = [], deque(), [], []
    def call(pipe, body, **options):
        assert pipe == "LabConsole.Test.UIRequests"
        calls.append(dict(body))
        result = responses.popleft() if responses else {"ok": True}
        if isinstance(result, BaseException):
            raise result
        return result
    class InlineThread:
        def __init__(self, target, **options):
            self.target = target
        def start(self):
            self.target()
    original_diagnostic = client_diagnostics.record_request_error
    monkeypatch.setattr(ui, "call", call)
    monkeypatch.setattr(ui.threading, "Thread", InlineThread)
    monkeypatch.setattr(ui.messagebox, "showerror", lambda *args, **kwargs: messages.append(args))
    monkeypatch.setattr(ui.autostart, "auto_repair_allowed", lambda: True)
    monkeypatch.setattr(client_diagnostics, "record_request_error",
                        lambda action: logs.append(action) or Path("fixture-client.log"))
    return SimpleNamespace(app=app, root=root, calls=calls, responses=responses,
                           messages=messages, logs=logs, original_diagnostic=original_diagnostic)


def test_background_refresh_preserves_confirmed_button_state(requests):
    h = requests
    h.app.end_button.history.clear()
    h.app.request({"action": "list"}, lambda result: None)
    assert h.app.busy and not h.app.mutating
    assert h.app.end_button.state == "normal"
    assert "disabled" not in h.app.end_button.history
    h.root.complete_all()
    assert not h.app.busy and h.app.end_button.state == "normal"


def test_slow_verified_list_read_has_bounded_extended_wait_and_stays_connected(requests, monkeypatch):
    h = requests
    received = []
    def slow_verified_call(pipe, body, **options):
        # A synthetic eight-second service pass models the observed workload.
        # No wall-clock sleep or production process is needed for this boundary.
        if options.get("timeout_ms", 5000) < 8000:
            raise TimeoutError("fictional verification took eight seconds")
        assert body == {"action": "list"} and options["timeout_ms"] == 30000
        return {"verified": True}
    monkeypatch.setattr(ui, "call", slow_verified_call)
    h.app.connected = False
    h.app.request({"action": "list"}, received.append)
    h.root.complete_all()
    assert received == [{"verified": True}] and h.app.connected
    assert not h.messages and not h.logs and not h.app.repairs


@pytest.mark.parametrize("body,mutation", [
    ({"action": "start"}, True), ({"action": "finish", "id": "original-entry"}, True),
    ({"action": "legacy_handoff", "id": "original-entry"}, True),
    ({"action": "report", "month": "2026-11"}, False),
    ({"action": "list"}, True),
])
def test_only_read_only_list_extends_timeout(requests, monkeypatch, body, mutation):
    h = requests
    options_seen = []
    def call(pipe, sent_body, **options):
        options_seen.append(options)
        return {"ok": True}
    monkeypatch.setattr(ui, "call", call)
    h.app.request(body, lambda result: None, mutation)
    h.root.complete_all()
    assert len(options_seen) == 1 and "timeout_ms" not in options_seen[0]


def test_periodic_ui_refresh_is_30_seconds_without_changing_event_refresh(requests):
    h = requests
    scheduled, reads = [], []
    h.app.root.after = lambda delay, callback, *args: scheduled.append((delay, callback))
    h.app.refresh = lambda: reads.append("read")
    h.app.tick()
    assert reads == ["read"] and scheduled[0][0] == 30000
    h.app.polling = True
    h.app.tick()
    assert reads == ["read"] and scheduled[1][0] == 30000


def test_start_button_also_remains_available_during_read_only_refresh(requests):
    h = requests
    h.app.registered, h.app.current = False, set()
    h.app.update_action_state()
    h.app.request({"action": "list"}, lambda result: None)
    assert h.app.start_button.state == "normal" and h.app.end_button.state == "disabled"
    h.root.complete_all()
    assert h.app.start_button.state == "normal"


def test_legacy_handoff_keeps_end_available_and_blocks_new_start(requests):
    h = requests
    h.app.registered = False
    h.app.legacy_pending = True
    h.app.update_action_state()
    assert h.app.start_button.state == "disabled" and h.app.end_button.state == "normal"


def test_legacy_handoff_confirmation_explains_unbound_case_timing(requests, monkeypatch):
    h=requests
    h.app.selected=lambda:{"id":"original-entry","student":"旧学生","student_id":"OLD","tracked":0}
    prompts=[]
    monkeypatch.setattr(ui.messagebox,"askyesno",lambda title,text,**kw:prompts.append(text) or False)
    h.app.finish()
    assert "交接后不能继续自动计入" in prompts[0] and "不会关闭已有 Fluent" in prompts[0]
    assert not h.calls


@pytest.mark.parametrize("version", ["2.3", "2.5.4", "2.5.5", None])
def test_upgrade_fix_requires_fixed_backend(monkeypatch, version):
    monkeypatch.setattr(ui, "VERSION", "2.5.6")
    assert not ui.compatible_backend(version)
    assert ui.compatible_backend("2.5.6")


def test_mutation_waits_for_inflight_list_and_is_submitted_exactly_once(requests):
    h = requests
    results = []
    h.app.request({"action": "list"}, lambda result: results.append("list"))
    body = {"action": "finish", "id": "original-entry"}
    h.app.request(body, lambda result: results.append("finish"), True)
    body["id"] = "later-mutated-body"
    assert h.calls == [{"action": "list"}]
    assert h.app.pending_mutation and h.app.end_button.state == "disabled"
    # A second click while queued does not replace or duplicate the first one.
    h.app.request({"action": "finish", "id": "duplicate"}, lambda result: None, True)
    h.root.complete_one()
    assert h.calls == [{"action": "list"}, {"action": "finish", "id": "original-entry"}]
    assert h.app.mutating and h.app.end_button.state == "disabled"
    h.root.complete_all()
    assert results == ["list", "finish"] and len(h.calls) == 2


def test_mutation_in_progress_disables_controls_and_never_queues_a_replay(requests):
    h = requests
    h.app.request({"action": "finish", "id": "original-entry"}, lambda result: None, True)
    assert h.app.mutating and h.app.start_button.state == h.app.end_button.state == "disabled"
    h.app.request({"action": "finish", "id": "duplicate"}, lambda result: None, True)
    assert h.app.pending_mutation is None and len(h.calls) == 1
    h.root.complete_all()
    assert len(h.calls) == 1


def test_successful_mutation_waits_for_fresh_readback_before_reenabling_actions(requests):
    h = requests
    h.app.request({"action": "finish", "id": "original-entry"}, lambda result: None, True)
    h.root.complete_all()
    assert h.app.awaiting_readback and h.app.end_button.state == "disabled"
    h.app.request({"action": "list"}, lambda result: None)
    assert h.app.end_button.state == "disabled"
    h.root.complete_all()
    assert not h.app.awaiting_readback and h.app.end_button.state == "normal"
    assert [body["action"] for body in h.calls] == ["finish", "list"]


def test_failed_read_discards_unsent_mutation_with_explicit_notice(requests):
    h = requests
    h.responses.append(TimeoutError("fixture timeout"))
    h.app.request({"action": "list"}, lambda result: None)
    h.app.request({"action": "finish", "id": "original-entry"}, lambda result: None, True)
    h.root.complete_all()
    assert h.calls == [{"action": "list"}]
    assert h.app.pending_mutation is None and not h.app.connected
    assert h.app.end_button.state == "disabled"
    assert any(title == "请求未提交" and "尚未发送" in text for title, text in h.messages)
    h.app.request({"action": "list"}, lambda result: None)
    h.root.complete_all()
    assert h.calls == [{"action": "list"}, {"action": "list"}]
    assert h.app.connected and h.app.end_button.state == "normal"


def test_true_disconnect_disables_then_successful_read_restores_actions(requests):
    h = requests
    error = OSError("fixture pipe disconnected")
    error.winerror = 109
    h.responses.append(error)
    h.app.request({"action": "list"}, lambda result: None)
    h.root.complete_all()
    assert not h.app.connected and h.app.end_button.state == "disabled"
    h.app.request({"action": "list"}, lambda result: None)
    h.root.complete_all()
    assert h.app.connected and h.app.end_button.state == "normal"


@pytest.mark.parametrize("error,expected", [
    (AttributeError("fixture_missing_api"), "客户端通信异常"),
    (TimeoutError("fixture timeout"), "响应超时"),
])
def test_client_error_and_timeout_log_action_without_auto_repair(requests, error, expected):
    h = requests
    h.app.first_response = False
    h.responses.append(error)
    h.app.request({"action": "list", "student_id": "secret-student", "task_title": "secret-title"}, lambda result: None)
    h.root.complete_all()
    assert h.logs == ["list"] and h.app.repairs == []
    assert expected in h.app.status.get() and "fixture-client.log" in h.app.status.get()
    assert not h.app.connected and h.app.end_button.state == "disabled"


def test_sent_mutation_timeout_requires_readback_and_is_never_retried(requests):
    h = requests
    h.responses.append(TimeoutError("fixture timeout after request was sent"))
    h.app.request({"action": "finish", "id": "original-entry"}, lambda result: None, True)
    h.root.complete_all()
    assert len(h.calls) == 1 and h.app.pending_mutation is None
    assert any(title == "操作结果待确认" and "避免重复提交" in text for title, text in h.messages)
    h.app.request({"action": "list"}, lambda result: None)
    h.root.complete_all()
    assert [body["action"] for body in h.calls] == ["finish", "list"]


@pytest.mark.parametrize("version,compatible", [("2.5.4", True), ("2.5.5", True), ("2.5.3", False), (None, False)])
def test_compatible_backend_does_not_force_upgrade_of_running_254(monkeypatch, version, compatible):
    monkeypatch.setattr(ui, "VERSION", "2.5.5")
    assert ui.compatible_backend(version) is compatible


@pytest.mark.parametrize("version,compatible", [
    ("2.5.9", True), ("2.5.10", True), ("2.5.8", False),
    ("2.3", False), ("unknown", False), (None, False),
])
def test_client_timeout_fix_keeps_running_259_backend(monkeypatch, version, compatible):
    monkeypatch.setattr(ui, "VERSION", "2.5.10")
    assert ui.compatible_backend(version) is compatible


def test_diagnostic_contains_traceback_but_no_request_payload(requests, monkeypatch, tmp_path):
    h = requests
    from portable_console import platform
    monkeypatch.setattr(platform, "known_folder", lambda csidl: tmp_path)
    monkeypatch.setattr(client_diagnostics, "record_request_error", h.original_diagnostic)
    logger = logging.getLogger("LabConsole.client")
    previous_handlers, previous_level, previous_propagate = logger.handlers[:], logger.level, logger.propagate
    logger.handlers = []
    try:
        h.responses.append(AttributeError("fixture_missing_api"))
        h.app.request({"action": "list", "student_id": "private-id-9182",
                       "task_title": "private-title-4613", "grant": "private-grant-7921"}, lambda result: None)
        h.root.complete_all()
        text = (tmp_path / "LabConsole/logs/client.log").read_text(encoding="utf-8")
        assert "Traceback" in text and "fixture_missing_api" in text and "action=list" in text
        assert all(secret not in text for secret in ("private-id-9182", "private-title-4613", "private-grant-7921"))
    finally:
        for handler in logger.handlers:
            handler.close()
        logger.handlers = previous_handlers
        logger.setLevel(previous_level)
        logger.propagate = previous_propagate


def test_real_tk_delayed_mock_refresh_keeps_end_button_enabled_then_submits_once():
    # A production client owns one Tk interpreter in one process. Keep this
    # native integration separate from the tray test's destroyed interpreter
    # and unrelated background-thread garbage collection in the full suite.
    script = Path(__file__).resolve()
    code = ("import runpy,pytest; values=runpy.run_path(" + repr(str(script)) + "); "
            "mp=pytest.MonkeyPatch(); "
            "values['_exercise_real_tk_refresh'](mp); mp.undo()")
    result = subprocess.run([sys.executable, "-B", "-X", "utf8", "-c", code],
                            cwd=script.parents[1], env=dict(os.environ),
                            capture_output=True, text=True, encoding="utf-8", timeout=15)
    assert result.returncode == 0, result.stdout + result.stderr


def _exercise_real_tk_refresh(monkeypatch):
    import tkinter as tk
    from tkinter import ttk
    root = tk.Tk()
    root.title("LabConsole fictional request-state test")
    root.geometry("440x130")
    frame = ttk.Frame(root)
    frame.pack(fill="both", expand=True)
    name = ttk.Entry(frame)
    start, end = ttk.Button(frame, text="开始使用"), ttk.Button(frame, text="结束选中使用")
    name.grid(row=2, column=0)
    start.grid(row=2, column=1)
    # Production places this action outside the registration form's row 2.
    end.grid(row=3, column=2)
    app = configure_app(root, start, end, name)
    app.update_action_state()
    release, observed, calls, failures = threading.Event(), threading.Event(), [], []
    def call(pipe, body, **options):
        assert pipe == "LabConsole.Test.UIRequests"
        calls.append(dict(body))
        if body["action"] == "list":
            observed.set()
            assert release.wait(3)
        return {"ok": True}
    monkeypatch.setattr(ui, "call", call)
    def inspect_and_queue():
        try:
            assert observed.is_set() and app.busy and not app.mutating
            assert "disabled" not in end.state()
            app.request({"action": "finish", "id": "original-entry"}, lambda result: None, True)
            assert "disabled" in end.state() and len(calls) == 1
            release.set()
            root.after(200, verify)
        except BaseException as error:
            failures.append(error)
            release.set()
            root.destroy()
    def verify():
        try:
            assert calls == [{"action": "list"}, {"action": "finish", "id": "original-entry"}]
            assert not app.busy and not app.mutating and app.pending_mutation is None
            assert app.awaiting_readback and "disabled" in end.state()
            app.request({"action": "list"}, lambda result: None)
            root.after(150, verify_readback)
        except BaseException as error:
            failures.append(error)
            root.destroy()
    def verify_readback():
        try:
            assert [body["action"] for body in calls] == ["list", "finish", "list"]
            assert not app.awaiting_readback and "disabled" not in end.state()
        except BaseException as error:
            failures.append(error)
        finally:
            root.destroy()
    try:
        app.request({"action": "list"}, lambda result: None)
        root.after(150, inspect_and_queue)
        root.after(4000, root.destroy)
        root.mainloop()
    finally:
        release.set()
        try:
            root.destroy()
        except tk.TclError:
            pass
    assert not failures, failures
