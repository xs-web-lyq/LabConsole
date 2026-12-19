"""All writes are confined to a temporary ledger and a scheduler test double."""
import hashlib
import sys
from types import SimpleNamespace as NS

import pytest

from portable_console import autostart, entry, legacy_boot as boot, live_migration as live
from test_live_migration import KEY, legacy, copy, start
from test_solver_ledger import OWNER, START, event, register, seconds

OLD = autostart.MACHINE_NAME


def task(root, name, content, args):
    digest = hashlib.sha256(content).hexdigest()
    path = root / "runtime" / digest[:16] / "LabConsole.exe"
    path.parent.mkdir()
    path.write_bytes(content)
    action = NS(Type=0, Path=str(path), Arguments=args, WorkingDirectory=str(path.parent))
    trigger = NS(Type=8, Enabled=True)
    principal = NS(UserId="S-1-5-18", LogonType=5)
    definition = NS(Actions=NS(Count=1, Item=lambda i: action),
                    Triggers=NS(Count=1, Item=lambda i: trigger), Principal=principal)
    class Task:
        State = 4
        Path = "\\" + name
        Definition = definition
        enabled = True
        writes = 0

        @property
        def Enabled(self):
            return self.enabled

        @Enabled.setter
        def Enabled(self, value):
            assert name == OLD and value is False
            self.writes += 1
            self.enabled = value

    return Task()


@pytest.fixture
def migrated(tmp_path, monkeypatch):
    old, row = legacy(tmp_path)
    folder, info = copy(tmp_path)
    service = start(folder)
    marker = tmp_path / "runtime" / live.MARKER
    marker.write_text(KEY)
    previous = task(tmp_path, OLD, b"old", "--host")
    current = task(tmp_path, live.TASK, b"new", "--live-host " + KEY)
    tasks = {OLD: previous, live.TASK: current}
    monkeypatch.setattr(boot, "LEGACY_IMAGES", {hashlib.sha256(b"old").hexdigest()})
    monkeypatch.setattr(live, "_task_folder", lambda: (object(), NS(GetTask=tasks.__getitem__)))
    status = service.dispatch_session(OWNER, {"action":"upgrade_status"}, 1, "auth")
    status["version"] = "2.6.5"
    monkeypatch.setattr(live, "_probe", lambda root: status)
    try:
        yield NS(root=tmp_path, marker=marker, previous=previous, current=current, tasks=tasks,
                 status=status, ledger=service.ledger, old=old, row=row, folder=folder, info=info)
    finally:
        service.close()


def test_only_a_known_running_legacy_image_can_back_up_a_busy_probe(migrated):
    m=migrated
    tasks=NS(GetTask=m.tasks.__getitem__)
    assert boot.verified_running_legacy(tasks,m.root)
    m.previous.State=3
    assert not boot.verified_running_legacy(tasks,m.root)
    m.previous.State=4
    m.previous.Definition.Actions.Item(1).Arguments="--ui"
    assert not boot.verified_running_legacy(tasks,m.root)
    assert m.previous.writes == 0


def test_retry_during_live_batch_is_read_only_for_both_ledgers(migrated):
    m = migrated
    clock = [START]
    m.ledger.clock = lambda: clock[0]
    lab = m.ledger, clock, m.folder
    reg = register(lab, "New")
    event(lab, reg, "running", 0)
    event(lab, reg, "running", 10, instance="i2")
    event(lab, reg, "running", 20, seq=2)
    a = m.ledger.export(m.folder)
    assert boot.retire(m.root)[0]
    assert not m.previous.Enabled and m.previous.State == 4 and m.current.Enabled
    assert autostart.legacy_boot_status() == ("已禁用", True)
    m.old.start(OWNER, "extra", "Legacy", now=START+20)
    assert "无需重复" in boot.retire(m.root)[1]
    b = m.ledger.export(m.folder)
    assert (a["facts_hash"], a["ledger_revision"]) == (b["facts_hash"], b["ledger_revision"])
    assert m.previous.writes == 1 and m.marker.read_text() == KEY
    assert not (m.folder / "restart.json").exists()
    event(lab, reg, "stopped", 30, seq=3)
    event(lab, reg, "stopped", 40, instance="i2", seq=2)
    assert seconds(lab, reg) == 40
    assert len(m.ledger.registrations(True)) == 3


@pytest.mark.parametrize("bad", ["marker", "live", "monitor", "device", "imported", "db",
                                "enabled", "state", "key", "host", "action", "trigger",
                                "principal", "path", "hash", "workdir", "image", "role", "nested"])
def test_refuse_unverified_or_ambiguous_tasks(migrated, bad, monkeypatch):
    m = migrated
    d = m.previous.Definition
    a = d.Actions.Item(1)
    if bad == "marker": m.marker.unlink()
    if bad == "live": monkeypatch.setattr(live, "_probe", lambda root: None)
    if bad == "monitor": m.status["monitor_only"] = False
    if bad == "device": m.status["device_id"] = "foreign"
    if bad == "imported": m.status["imported_rows"] += 1
    if bad == "db": (m.folder / "import.json").write_text("{}")
    if bad == "enabled": m.current.enabled = False
    if bad == "state": m.current.State = 3
    if bad == "key": m.current.Definition.Actions.Item(1).Arguments = "--live-host " + "b"*32
    if bad == "host": a.Arguments = "--host --ui"
    if bad == "action": d.Actions.Count = 2
    if bad == "trigger": d.Triggers.Item(1).Type = 9
    if bad == "principal": d.Principal.UserId = "Student"
    if bad == "path": a.Path = str(m.root/"LabConsole.exe")
    if bad == "hash": boot.LEGACY_IMAGES.clear()
    if bad == "workdir": a.WorkingDirectory = str(m.root)
    if bad == "image": boot.Path(a.Path).write_bytes(b"other")
    if bad == "role": m.status["version"] = "2.5.11"
    if bad == "nested": m.previous.Path = "\\foreign\\" + OLD
    assert not boot.retire(m.root)[0]
    assert m.previous.Enabled and m.previous.writes == m.current.writes == 0


def test_missing_task_and_access_denied_are_distinct(migrated, monkeypatch):
    m = migrated
    def get(name):
        if name == live.TASK:
            return m.current
        raise error
    monkeypatch.setattr(live, "_task_folder", lambda: (None, NS(GetTask=get)))
    error = OSError()
    error.hresult = -2147024894
    assert boot.retire(m.root)[0]
    error.hresult = -2147024891
    assert not boot.retire(m.root)[0]
    assert not autostart.legacy_boot_status()[1]
    error.hresult = -2147352567
    error.excepinfo = (0, None, None, None, 0, -2147024894)
    assert boot.retire(m.root)[0]
    assert autostart.legacy_boot_status() == ("未找到旧任务", True)
    error.excepinfo = (0, None, None, None, 0, -2147024891)
    assert not boot.retire(m.root)[0]
    assert autostart.legacy_boot_status() == ("需管理员核验", False)
    assert not m.previous.writes


@pytest.mark.parametrize("when", ["before", "readback", "key-rotated"])
def test_readback_and_task_change_never_write_a_replacement(migrated, monkeypatch, when):
    m = migrated
    foreign = task(m.root, OLD, b"foreign", "--host")
    reads = []
    def get(name):
        if name == live.TASK:
            return m.current
        reads.append(name)
        if when == "key-rotated" and len(reads) == 2: m.marker.write_text("f"*32)
        return foreign if len(reads) == {"before":2, "readback":3}.get(when) else m.previous
    monkeypatch.setattr(live, "_task_folder", lambda: (None, NS(GetTask=get)))
    assert not boot.retire(m.root)[0]
    assert not foreign.writes and m.previous.writes == int(when == "readback")


def test_cli_exclusive(monkeypatch):
    monkeypatch.setattr(sys, "argv", ["LabConsole.exe", "--disable-legacy-boot", "--setup-host"])
    with pytest.raises(ValueError, match="混用"):
        entry.main()


@pytest.mark.parametrize("mode", ["fresh", "repair", "retry", "failed", "busy"])
def test_migration_order_and_standalone_mode(migrated, mode, monkeypatch):
    import win32api
    import win32event
    from portable_console import platform
    m = migrated
    calls = []
    (m.root / ".console-data").write_bytes(b"LabConsole-v2")
    monkeypatch.setattr(live, "sys", NS(frozen=True))
    monkeypatch.setattr(platform, "admin", lambda: True)
    monkeypatch.setattr(live, "data_dir", lambda: m.root)
    monkeypatch.setattr(live, "known_folder", lambda code: m.root.parent)
    monkeypatch.setattr(live, "validate_protected_tree", lambda root, other: calls.append("protected"))
    monkeypatch.setattr(win32event, "CreateMutex", lambda *a: NS(Close=lambda: calls.append("unlock")))
    monkeypatch.setattr(win32api, "GetLastError", lambda: 183 if mode == "busy" else 0)
    def handover(root):
        assert root == m.root and m.previous.Enabled
        calls.append("handover")
        if mode == "failed":
            raise ValueError("failed")
        return m.info
    monkeypatch.setattr(live, "_handover", handover)
    if mode in ("failed", "busy"):
        with pytest.raises((ValueError, RuntimeError)):
            live.migrate()
        assert m.previous.Enabled and calls[-1] == "unlock"
        return
    if mode == "repair":
        m.current.enabled = False
    result = live.migrate(disable_only=mode == "retry")
    assert calls == (["protected", "unlock"] if mode == "retry" else ["protected", "handover", "unlock"])
    assert result["legacy_boot"][0] == (mode != "repair")
    assert m.previous.Enabled == (mode == "repair")
    if mode != "retry":
        assert result["rows"] == 2


def test_partial_success_warning_does_not_retry_a_completed_import(monkeypatch):
    from tkinter import messagebox
    notes = []
    monkeypatch.setattr(messagebox, "showwarning", lambda *args: notes.append(args))
    monkeypatch.setattr(live, "migrate", lambda **kw: dict(rows=2, legacy_boot=(False, "核验失败")))
    assert entry._migration_result() == 0
    assert entry._migration_result(disable_only=True) == 1
    assert len(notes) == 2 and all("核验失败" in n[1] for n in notes)
