"""Independent evidence-boundary review; only synthetic processes/temp SQLite."""
from datetime import datetime
import threading
from types import SimpleNamespace

import pytest

from local_usage.store import Store, TZ
from portable_console.monitor_service import MonitorService
from portable_console.passive_monitor import PassiveMonitor
from portable_console.solver_ledger import SolverLedger


START = datetime(2026, 12, 11, 8, tzinfo=TZ).timestamp()
OWNER = r"PC\shared"
TOKEN = "boot:1:auth"


@pytest.fixture
def evidence(tmp_path):
    clock = [START]
    ledger = SolverLedger(Store(tmp_path / "synthetic.db"), "boot", lambda: clock[0])
    registration = ledger.start(OWNER, TOKEN, "A", "synthetic A")
    return SimpleNamespace(ledger=ledger, clock=clock, registration=registration)


def emit(h, state, at, seq, mono=None, **extra):
    h.clock[0] = max(h.clock[0], START + at)
    return h.ledger.consume({"kind": "solver_state", "instance_id": "instance", "batch_id": "batch",
        "registration_id": h.registration["id"], "boot": "boot", "pid": 20, "created": START,
        "state": state, "reason": state, "observed_at": START + at, "sequence": seq,
        "observer_generation": "generation", "monotonic_ns": int((1000 + (at if mono is None else mono)) * 1e9),
        **extra})


def total(h):
    return h.ledger.registrations(True)[0]["solver_seconds"]


def test_forward_clock_step_can_recover_with_fresh_consistent_evidence(evidence):
    h = evidence
    emit(h, "running", 0, 1)
    emit(h, "running", 10, 2)
    # Wall clock changes by an hour while monotonic time advances ten seconds.
    emit(h, "running", 3610, 3, mono=20)
    assert total(h) == 10
    # Later observations have a stable new wall/monotonic relation. Keep the
    # uncertain gap excluded, then permit a new independently observed segment.
    emit(h, "running", 3611, 4, mono=21)
    emit(h, "stopped", 3621, 5, mono=31)
    assert total(h) == 20
    assert h.ledger.instances()[0]["state"] == "stopped"


def test_sequence_gap_opens_new_segment_instead_of_extending_old_segment(evidence):
    h = evidence
    emit(h, "running", 0, 1)
    emit(h, "running", 10, 2)
    emit(h, "running", 100, 6)
    emit(h, "stopped", 110, 7)
    intervals = h.ledger.snapshot()["intervals"]
    assert total(h) == 20
    assert [(row["started"] - START, row["confirmed_until"] - START) for row in intervals] == [(0, 10), (100, 110)]


@pytest.mark.parametrize("running_instance,other_instance", [("i1", "i2"), ("i2", "i1")])
def test_batch_stays_running_until_its_last_running_instance_exits(evidence, running_instance, other_instance):
    h = evidence
    emit(h, "running", 0, 1, instance_id=running_instance)
    emit(h, "running", 0, 1, instance_id=other_instance)
    emit(h, "stopped", 10, 2, instance_id=other_instance, reason="calculations_ended")
    assert h.ledger.batches(True)[0]["state"] == "running"
    emit(h, "stopped", 20, 3, instance_id=other_instance, reason="process_exit")
    assert h.ledger.batches(True)[0]["state"] == "running"
    emit(h, "stopped", 30, 2, instance_id=running_instance, reason="instance_exited")
    batch = h.ledger.batches(True)[0]
    assert batch["state"] == "stopped"
    assert batch["reason"] == "instances_stopped"
    assert all(row["closed"] for row in h.ledger.instances())


@pytest.mark.parametrize("states,expected", [
    (("running", "unknown"), "running"), (("paused", "unknown"), "unknown"),
    (("paused", "loading"), "paused"), (("loading", "ready"), "loading"),
    (("ready", "stopped"), "ready"), (("stopped", "stopped"), "stopped"),
])
def test_batch_aggregates_active_instance_state_priority(evidence, states, expected):
    h = evidence
    for n, state in enumerate(states):
        emit(h, state, 0, 1, instance_id=f"priority-{n}")
    assert h.ledger.batches(True)[0]["state"] == expected


def test_new_unknown_instance_updates_paused_batch_aggregate(evidence):
    h = evidence
    emit(h, "paused", 0, 1)
    h.ledger.consume({"kind": "instance_seen", "batch_id": "batch", "instance_id": "new-instance",
        "registration_id": h.registration["id"], "boot": "boot", "pid": 21,
        "created": START, "observed_at": START})
    assert h.ledger.batches(True)[0]["state"] == "unknown"


def test_terminal_instance_cannot_be_reopened_by_late_same_generation_callback(evidence):
    h = evidence
    emit(h, "running", 0, 1)
    emit(h, "running", 10, 2)
    emit(h, "stopped", 20, 3, reason="process_exit", closed=True)
    assert h.ledger.instances()[0]["closed"]
    assert not emit(h, "running", 30, 4)
    assert h.ledger.instances()[0]["closed"]
    assert total(h) == 10


@pytest.mark.parametrize("exit_reason", ["process_exit", "instance_exited"])
def test_physical_exit_only_counts_last_confirmed_progress(evidence, exit_reason):
    h = evidence
    emit(h, "running", 0, 1)
    emit(h, "running", 10, 2)
    emit(h, "stopped", 100, 3, reason=exit_reason)
    assert total(h) == 10
    interval = h.ledger.snapshot()["intervals"][0]
    assert interval["ended"] == interval["confirmed_until"] == START + 10
    gap = h.ledger.snapshot()["gaps"][0]
    assert gap["reason"] == "process_exit_unobserved"
    assert (gap["started"], gap["ended"]) == (START + 10, START + 100)
    instance = h.ledger.instances()[0]
    assert instance["closed"] and instance["last_seen"] == START + 100
    assert h.ledger.batches(True)[0]["pending_review"]


@pytest.mark.parametrize("state,reason", [("stopped", "calculations_ended"), ("paused", "calculations_paused")])
def test_solver_stop_or_pause_is_reliable_end_evidence(evidence, state, reason):
    h = evidence
    emit(h, "running", 0, 1)
    emit(h, "running", 10, 2)
    emit(h, state, 100, 3, reason=reason)
    assert total(h) == 100
    assert not h.ledger.instances()[0]["closed"]
    assert not h.ledger.batches(True)[0]["pending_review"]


def test_physical_exit_after_verified_stop_does_not_create_solver_gap(evidence):
    h = evidence
    emit(h, "running", 0, 1)
    emit(h, "stopped", 20, 2, reason="calculations_ended")
    emit(h, "stopped", 100, 3, reason="process_exit")
    assert total(h) == 20
    assert h.ledger.instances()[0]["closed"]
    assert not h.ledger.batches(True)[0]["pending_review"]


def test_physical_exit_gap_can_be_resolved_with_bounded_human_evidence(evidence):
    h = evidence
    emit(h, "running", 0, 1)
    emit(h, "running", 10, 2)
    emit(h, "stopped", 100, 3, reason="process_exit")
    h.clock[0] = START + 200
    h.ledger.confirm(OWNER, "batch", START + 10, START + 100,
                     "synthetic submitter evidence for lost ending", "physical-gap-confirm")
    batch = h.ledger.batches(True)[0]
    assert batch["automatic_seconds"] == 10
    assert batch["manual_seconds"] == 90
    assert batch["solver_seconds"] == 100
    assert not batch["pending_review"]


def test_physical_exit_remains_terminal_when_wall_clock_jumps(evidence):
    h = evidence
    emit(h, "running", 0, 1)
    emit(h, "running", 10, 2)
    # The passive producer marks this transition by reason; it need not duplicate
    # closed=True on its paired solver_state after the instance_seen metadata.
    emit(h, "stopped", 3610, 3, mono=20, reason="process_exit")
    assert h.ledger.instances()[0]["closed"]
    assert total(h) == 10
    assert all(gap["ended"] is not None for gap in h.ledger.snapshot()["gaps"])


def test_terminal_clock_discontinuity_does_not_look_fully_reviewed(evidence):
    h = evidence
    emit(h, "running", 0, 1)
    emit(h, "running", 10, 2)
    emit(h, "stopped", 3610, 3, mono=20, reason="process_exit")
    assert total(h) == 10
    # Closing the process settles physical liveness, not the lost clock evidence.
    # A zero-length clipped gap must not erase the outstanding review signal.
    assert h.ledger.batches(True)[0]["pending_review"]


def test_manual_confirmation_cannot_claim_time_after_all_instances_exited(evidence):
    h = evidence
    emit(h, "running", 0, 1)
    emit(h, "running", 10, 2)
    emit(h, "stopped", 10, 3, reason="process_exit", closed=True)
    h.clock[0] = START + 100
    with pytest.raises(ValueError):
        h.ledger.confirm(OWNER, "batch", START + 10, START + 100,
                         "synthetic operator typed after terminal exit", "terminal-boundary-review")
    assert total(h) == 10


def test_repeated_instance_metadata_after_exit_does_not_reopen_pending_gap(evidence):
    h = evidence
    emit(h, "running", 0, 1)
    emit(h, "running", 10, 2)
    emit(h, "stopped", 10, 3, reason="process_exit", closed=True)
    h.clock[0] = START + 100
    # confirm_batch emits instance metadata after an explicit ownership review;
    # that metadata must not revive a terminal observation source.
    h.ledger.consume({"kind": "instance_seen", "batch_id": "batch", "instance_id": "instance",
        "registration_id": h.registration["id"], "pid": 20, "created": START, "boot": "boot",
        "observed_at": h.clock[0], "state": "stopped", "reason": "human_confirmed_batch", "closed": True})
    assert h.ledger.instances()[0]["closed"]
    assert all(gap["ended"] is not None for gap in h.ledger.snapshot()["gaps"])


def test_unassigned_next_month_does_not_change_completed_month_coverage(evidence):
    h = evidence
    january = datetime(2027, 1, 1, tzinfo=TZ).timestamp() - START
    february = datetime(2027, 2, 1, tzinfo=TZ).timestamp() - START
    emit(h, "running", january, 1, created=START + january)
    emit(h, "stopped", january + 10, 2, closed=True, reason="calculations_ended")
    h.clock[0] = START + february
    assert h.ledger.report("month", month="2027-01")["coverage"] == "observed"
    emit(h, "unknown", february, 1, instance_id="feb-instance", batch_id="feb-batch",
         registration_id=None, created=START + february)
    assert h.ledger.report("month", month="2027-01")["coverage"] == "observed"


def test_only_gap_portion_in_requested_month_controls_pending_review(evidence):
    h = evidence
    january = datetime(2027, 1, 1, tzinfo=TZ).timestamp() - START
    february = datetime(2027, 2, 1, tzinfo=TZ).timestamp() - START
    emit(h, "running", january, 1, created=START + january)
    emit(h, "running", january + 10, 2)
    emit(h, "unknown", january + 20, 3)
    h.clock[0] = START + february + 100
    h.ledger.confirm(OWNER, "batch", START + january + 10, START + february,
                     "synthetic January evidence; February still unverified", "month-gap-review")
    january_report = h.ledger.report("month", month="2027-01")
    assert not january_report["summary"][0]["pending_review"]
    assert january_report["coverage"] == "observed"
    assert h.ledger.batches(True)[0]["pending_review"]


@pytest.mark.parametrize("batch_count", [500, 2000])
def test_batch_listing_reads_instances_once_and_keeps_facts_per_batch(evidence, monkeypatch, batch_count):
    h = evidence
    h.clock[0] = START + 60
    with h.ledger.store.connect() as db:
        db.executemany("INSERT INTO solver_batches(batch_id,registration_id,boot,started,last_seen,state,reason) VALUES(?,?,?,?,?,?,?)", [
            (f"bulk-b{n}", h.registration["id"], "boot", START, START + 35, "stopped", "synthetic")
            for n in range(batch_count)])
        db.executemany("INSERT INTO solver_instances(instance_id,batch_id,state,last_seen,closed) VALUES(?,?,?,?,?)", [
            (f"bulk-i{n}-{member}", f"bulk-b{n}", "stopped", START + 35, 1)
            for n in range(batch_count) for member in range(2)])
        db.executemany("INSERT INTO solver_intervals(interval_id,registration_id,batch_id,instance_id,started,ended,confirmed_until,evidence,confirmation_id) VALUES(?,?,?,?,?,?,?,?,?)", [
            (f"bulk-span{n}-{span}", h.registration["id"], f"bulk-b{n}",
             f"bulk-i{n}-{span}" if span < 2 else None, START + left, START + right,
             START + right, "observed" if span < 2 else "human-confirmed", None)
            for n in range(batch_count) for span, (left, right) in enumerate(((0, 10), (5, 20), (15, 30)))])
        db.executemany("INSERT INTO solver_gaps(gap_id,batch_id,instance_id,started,ended,reason) VALUES(?,?,?,?,?,?)", [
            (f"bulk-gap{n}", f"bulk-b{n}", f"bulk-i{n}-0", START + (2 if n % 2 == 0 else 25),
             START + (15 if n % 2 == 0 else 35), "synthetic_missing_evidence")
            for n in range(batch_count)])
    connections = []
    original_connect = h.ledger.store.connect

    def counted_connect(*args, **kwargs):
        connections.append(1)
        return original_connect(*args, **kwargs)

    monkeypatch.setattr(h.ledger.store, "connect", counted_connect)
    rows = h.ledger.batches(True)
    assert len(rows) == batch_count
    assert len(connections) <= 2
    for row in rows:
        number = int(row["batch_id"].removeprefix("bulk-b"))
        assert row["instances"] == 2
        assert row["automatic_seconds"] == 20
        assert row["solver_seconds"] == 30
        assert row["manual_seconds"] == 10
        assert row["pending_review"] is bool(number % 2)


@pytest.mark.parametrize("registration_count", [500, 2000])
def test_registration_history_groups_facts_once_and_preserves_union(evidence, monkeypatch, registration_count):
    h = evidence
    h.clock[0] = START + 60
    with h.ledger.store.connect() as db:
        db.executemany("INSERT INTO entries(id,student_id,student,owner,purpose,started,ended,note,session_token,tracked,control_active,last_seen) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)", [
            (f"history-r{n}", f"H{n}", f"synthetic history {n}", OWNER, "", START + 1,
             START + 40, "", TOKEN, 1, 0, START + 40) for n in range(registration_count)])
        db.executemany("INSERT INTO solver_registrations(registration_id,archived_at,legacy) VALUES(?,?,?)", [
            (f"history-r{n}", START + 40 if n % 2 == 0 else None, int(n % 3 == 0))
            for n in range(registration_count)])
        db.executemany("INSERT INTO solver_batches(batch_id,registration_id,boot,started,last_seen,state,reason) VALUES(?,?,?,?,?,?,?)", [
            (f"history-b{n}-{batch}", f"history-r{n}", "boot", START + 1, START + 36, "stopped", "synthetic")
            for n in range(registration_count) for batch in range(2)])
        db.executemany("INSERT INTO solver_intervals(interval_id,registration_id,batch_id,instance_id,started,ended,confirmed_until,evidence,confirmation_id) VALUES(?,?,?,?,?,?,?,?,?)", [
            (f"history-span{n}-{span}", f"history-r{n}", f"history-b{n}-{int(span == 2)}", None,
             START + left, START + right, START + right, "human-confirmed" if span == 1 else "observed", None)
            for n in range(registration_count) for span, (left, right) in enumerate(((1, 11), (6, 21), (11, 31)))])
        db.executemany("INSERT INTO solver_gaps(gap_id,batch_id,instance_id,started,ended,reason) VALUES(?,?,?,?,?,?)", [
            (f"history-gap{n}", f"history-b{n}-0", None, START + (3 if n % 2 == 0 else 26),
             START + (16 if n % 2 == 0 else 36), "synthetic_missing_evidence")
            for n in range(registration_count)])
        db.execute("INSERT INTO solver_batches(batch_id,registration_id,boot,started,last_seen,state,reason) VALUES('unassigned',NULL,'boot',?,?, 'unknown','synthetic')", (START, START + 60))
        db.execute("INSERT INTO solver_intervals(interval_id,registration_id,batch_id,instance_id,started,ended,confirmed_until,evidence,confirmation_id) VALUES('unassigned-span',NULL,'unassigned',NULL,?,?,?,'observed',NULL)", (START, START + 60, START + 60))
    connections = []
    scans = {key: 0 for key in ("intervals", "batches", "gaps")}
    original_connect, original_snapshot = h.ledger.store.connect, h.ledger._snapshot

    def counted_connect(*args, **kwargs):
        connections.append(1)
        return original_connect(*args, **kwargs)

    class BoundedFacts(list):
        def __init__(self, values, label):
            super().__init__(values)
            self.label = label

        def __iter__(self):
            scans[self.label] += 1
            assert scans[self.label] <= 2, "registration listing repeatedly scans the entire fact set"
            return super().__iter__()

    def counted_snapshot(db):
        value = original_snapshot(db)
        for key in scans:
            value[key] = BoundedFacts(value[key], key)
        return value

    monkeypatch.setattr(h.ledger.store, "connect", counted_connect)
    monkeypatch.setattr(h.ledger, "_snapshot", counted_snapshot)
    rows = h.ledger.registrations(True)
    assert len(connections) == 1
    assert len(rows) == registration_count + 1
    assert rows[-1]["id"] == h.registration["id"]
    assert rows[-1]["control_active"] and rows[-1]["solver_seconds"] == 0
    for row in rows:
        assert "session_token" not in row
        if row["id"] == h.registration["id"]:
            continue
        number = int(row["id"].removeprefix("history-r"))
        assert row["solver_seconds"] == row["usage_seconds"] == 30
        assert row["batch_count"] == 2
        assert row["legacy"] is (number % 3 == 0)
        assert row["archived"] is (number % 2 == 0)
        assert row["pending_review"] is bool(number % 2)
    for key in scans:
        scans[key] = 0
    visible = h.ledger.registrations()
    assert len(connections) == 2
    assert len(visible) == registration_count // 2 + 1
    assert not any(row["archived"] for row in visible)


class BlockingScanner:
    def __init__(self):
        self.facts = {}
        self.block = False
        self.entered = threading.Event()
        self.resume = threading.Event()

    def scan(self):
        if self.block:
            self.entered.set()
            if not self.resume.wait(3):
                raise RuntimeError("synthetic scanner release timeout")
            self.block = False
        return dict(self.facts)

    def identity(self, fact):
        return OWNER.casefold(), 1, "auth"

    def state(self, pid, created):
        return "alive" if self.facts.get(pid, {}).get("created") == created else "gone"

    def cmdline(self, fact):
        return [fact["name"]]


def test_confirming_finished_passive_batch_does_not_recreate_gap(tmp_path):
    clock = [START]
    scanner = BlockingScanner()
    service = MonitorService(tmp_path, "synthetic", boot="boot", scanner=scanner,
        clock=lambda: clock[0], monitor_factory=lambda boot, **kwargs:
            PassiveMonitor(boot, monotonic=lambda: clock[0] - START, **kwargs))
    service.monitor.poll_interval = 0
    try:
        registration = service.dispatch_session(OWNER,
            {"action": "start", "student_id": "A", "student": "synthetic A"}, 1, "auth")["entry"]
        scanner.facts = {
            10: {"pid": 10, "created": START + 1, "ppid": 0, "name": "python.exe"},
            20: {"pid": 20, "created": START + 2, "ppid": 10, "name": "fluent.exe"},
        }
        clock[0] = START + 3
        service.tick()
        batch_id = service.ledger.batches(True)[0]["batch_id"]
        # The absent endpoint remains explicitly unknown, then verified physical
        # exit caps that gap. Human evidence can resolve that historical range.
        clock[0] = START + 10
        scanner.facts = {}
        service.tick()
        assert service.ledger.instances()[0]["closed"]
        assert all(g["ended"] is not None for g in service.ledger.snapshot()["gaps"])
        clock[0] = START + 100
        service.dispatch_session(OWNER, {"action": "solver_confirm", "batch_id": batch_id,
            "started": START + 2, "ended": START + 10, "registration_id": registration["id"],
            "note": "synthetic finished batch evidence", "request_id": "finished-batch-confirm"}, 1, "auth")
        assert service.ledger.instances()[0]["closed"]
        assert all(g["ended"] is not None for g in service.ledger.snapshot()["gaps"])
        assert not service.ledger.batches(True)[0]["pending_review"]
    finally:
        service.close()


def test_declaration_switch_cannot_race_discovery_and_assign_b_to_a(tmp_path):
    clock = [START]
    scanner = BlockingScanner()
    service = MonitorService(tmp_path, "synthetic", boot="boot", scanner=scanner,
                             clock=lambda: clock[0])
    service.monitor.poll_interval = 0
    errors = []
    mutation_done = threading.Event()
    a = service.dispatch_session(OWNER, {"action": "start", "student_id": "A", "student": "synthetic A"}, 1, "auth")["entry"]

    def poll():
        try:
            service.tick()
        except Exception as exc:
            errors.append(exc)

    def change_person():
        try:
            # Same lock as the authenticated IPC handle() path.
            with service.lock:
                clock[0] = START + 1
                service.dispatch_session(OWNER, {"action": "archive_registration", "id": a["id"], "request_id": "race-archive"}, 1, "auth")
                service.dispatch_session(OWNER, {"action": "start", "student_id": "B", "student": "synthetic B"}, 1, "auth")
                scanner.facts = {
                    10: {"pid": 10, "created": START + 1.1, "ppid": 0, "name": "python.exe"},
                    20: {"pid": 20, "created": START + 1.2, "ppid": 10, "name": "fluent.exe"},
                }
                clock[0] = START + 2
                mutation_done.set()
        except Exception as exc:
            errors.append(exc)

    scanner.block = True
    polling = threading.Thread(target=poll)
    mutation = threading.Thread(target=change_person)
    try:
        polling.start()
        assert scanner.entered.wait(2)
        mutation.start()
        # An unsafe service allows the declaration switch while it retains A's
        # stale controls snapshot. A fixed service queues this IPC operation.
        mutation_done.wait(.1)
        scanner.resume.set()
        polling.join(3)
        mutation.join(3)
        assert not polling.is_alive() and not mutation.is_alive()
        assert not errors and mutation_done.is_set()
        service.tick()
        rows = service.ledger.batches(True)
        assert len(rows) == 1
        assert rows[0]["student_id"] == "B"
    finally:
        scanner.resume.set()
        polling.join(3)
        if mutation.ident is not None:
            mutation.join(3)
        service.close()
