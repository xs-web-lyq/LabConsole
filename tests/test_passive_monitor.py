"""Passive monitor contracts use synthetic facts; never launch/connect to Fluent."""
from types import SimpleNamespace
import json
import threading

import psutil
import pytest

from portable_console.passive_monitor import (
    PassiveEventObserver, PassiveMonitor, PassiveScanner, existing_sifile,
)


IDENTITY = (r"pc\shared", 1, "auth")


class Scanner:
    def __init__(self):
        self.facts = {}
        self.states = {}
        self.connections = []
        self.scan_error = False
        self.approved = True
        self.path_calls = []

    def add(self, pid, created, name="python.exe", parent=0, args=None, identity=IDENTITY):
        self.facts[pid] = {"pid": pid, "created": created, "name": name, "ppid": parent,
                           "cmdline": args or [name], "identity": identity}

    def scan(self):
        if self.scan_error:
            raise PermissionError("PRIVATE SECRET must never escape")
        return dict(self.facts)

    def identity(self, fact):
        return fact.get("identity")

    def state(self, pid, created):
        fact = self.facts.get(pid)
        return "alive" if fact and fact["created"] == created else self.states.get((pid, created), "gone")

    def cmdline(self, fact):
        return list(fact["cmdline"])

    def server_info_path(self, fact, args):
        self.path_calls.append((fact["pid"], list(args)))
        return existing_sifile(args) if self.approved else None

    def listeners(self):
        return list(self.connections)

    def current(self, pid):
        return self.facts[pid]


class Observer:
    values = []

    def __init__(self, session_id, path, callback, **options):
        self.session_id, self.path, self.callback = session_id, path, callback
        self.options, self.started, self.stopped = options, False, False
        self.values.append(self)

    def start(self):
        self.started = True

    def stop(self, **options):
        self.stopped = True

    def emit(self, state, event="calculation_progress", at=1003.):
        self.callback({"state": state, "event": event, "observed_at": at,
                       "password": "SECRET", "message": "PRIVATE"})


def registration(identifier="A", started=1000., **extra):
    return {"id": identifier, "student_id": identifier, "student": "student " + identifier,
            "owner": r"PC\shared", "session_token": "boot:1:auth", "started": started, **extra}


@pytest.fixture
def lab(monkeypatch):
    Observer.values = []
    # Injected scanners must prevent even accidental use of a real process API.
    def forbidden(*args, **kwargs):
        raise AssertionError("native process access forbidden in passive fixtures")
    monkeypatch.setattr(psutil, "Process", forbidden)
    h = SimpleNamespace(scanner=Scanner(), now=1000., mono=1000., received=[])
    h.monitor = PassiveMonitor("boot", scanner=h.scanner, observer_factory=Observer,
        clock=lambda: h.now, monotonic=lambda: h.mono, poll_interval=0)
    yield h
    h.monitor.close()


def tick(h, registrations=None, at=None):
    if at is not None:
        h.now = h.mono = at
    return h.monitor.tick(registrations)


def instances(h):
    return h.monitor.snapshot_state()["instances"]


def batches(h):
    return h.monitor.snapshot_state()["batches"]


def launch(h, pid=20, created=1002., parent=10, endpoint=True):
    args = ["fluent.exe", "3ddp"]
    if endpoint:
        args.append(r"-sifile=C:\Synthetic\serverinfo-test.txt")
    h.scanner.add(pid, created, "fluent.exe", parent, args)


def new_batch(h, kind="python.exe"):
    tick(h, registration())  # Startup inventory is deliberately unassigned.
    h.scanner.add(10, 1001., kind)
    return tick(h, registration(), 1002.)


@pytest.mark.parametrize("kind", ["python.exe", "pythonw.exe", "python3.12.exe", "runwb2.exe", "ansyswbu.exe"])
def test_new_controller_and_later_instances_keep_original_person_after_handoff(lab, kind):
    h = lab
    first = new_batch(h, kind)
    assert next(e for e in first if e["kind"] == "batch_seen")["registration_id"] == "A"
    launch(h)
    events = tick(h, registration("B", 1002.), 1003.)
    one = next(e for e in events if e["kind"] == "instance_seen")
    assert one["registration_id"] == "A"
    launch(h, pid=30, created=1010.)
    events = tick(h, registration("B", 1002.), 1011.)
    two = next(e for e in events if e["kind"] == "instance_seen")
    assert two["registration_id"] == "A" and one["batch_id"] == two["batch_id"]
    assert len(Observer.values) == 2
    assert all(observer.started for observer in Observer.values)


def test_old_python_is_not_assigned_to_current_person_or_later_student(lab):
    h = lab
    h.scanner.add(10, 900.)
    tick(h, registration())
    launch(h)
    tick(h, registration("B"), 1003.)
    assert batches(h)[0]["registration_id"] is None
    assert instances(h)[0]["registration_id"] is None
    bid = batches(h)[0]["batch_id"]
    accepted = h.monitor.confirm_batch(bid, registration("A"))
    assert any(e["kind"] == "instance_seen" and e["registration_id"] == "A" for e in accepted)
    assert h.monitor.confirm_batch(bid, registration("B")) == []
    launch(h, pid=30, created=1010.)
    tick(h, registration("B"), 1011.)
    assert {row["registration_id"] for row in instances(h)} == {"A"}


@pytest.mark.parametrize("fault", ["missing_parent", "ambiguous", "other_identity", "ended", "released"])
def test_missing_or_conflicting_ownership_never_falls_back_to_current_person(lab, fault):
    h = lab
    tick(h)
    h.scanner.add(10, 1001., parent=999 if fault == "missing_parent" else 0,
                  identity=("pc\\other", 1, "auth") if fault == "other_identity" else IDENTITY)
    regs = [registration(), registration("B")] if fault == "ambiguous" else registration(
        ended=1001. if fault == "ended" else None, control_active=0 if fault == "released" else 1)
    tick(h, regs, 1002.)
    launch(h)
    tick(h, registration("C"), 1003.)
    assert all(row["registration_id"] is None for row in batches(h) + instances(h))


def test_no_endpoint_is_unknown_and_does_not_read_case_or_start_observer(lab):
    h = lab
    new_batch(h)
    launch(h, endpoint=False)
    h.scanner.facts[20]["cmdline"] += ["-i", r"C:\PRIVATE\case.jou", r"C:\PRIVATE\case.cas.h5"]
    events = tick(h, registration(), 1003.)
    gaps = [e for e in events if e["kind"] == "monitor_gap"]
    assert gaps[0]["reason"] == "existing_endpoint_unavailable"
    assert gaps[0]["known_start"] == 1002. and gaps[0]["known_end"] == 1003.
    assert not Observer.values and not h.scanner.path_calls
    assert "PRIVATE" not in json.dumps(events)


def test_later_existing_endpoint_is_retried_without_changing_arguments(lab):
    h = lab
    new_batch(h)
    launch(h, endpoint=False)
    tick(h, registration(), 1003.)
    assert not Observer.values
    h.scanner.facts[20]["cmdline"].append(r"-sifile=C:\Synthetic\serverinfo-later.txt")
    original = list(h.scanner.facts[20]["cmdline"])
    tick(h, registration(), 1005.)
    assert len(Observer.values) == 1
    assert h.scanner.facts[20]["cmdline"] == original


def test_authenticated_child_conflict_is_separate_unassigned_batch(lab):
    h = lab
    new_batch(h)
    launch(h)
    h.scanner.facts[20]["identity"] = (r"pc\other", 2, "other-auth")
    events = tick(h, registration(), 1003.)
    instance = instances(h)[0]
    batch = next(row for row in batches(h) if row["batch_id"] == instance["batch_id"])
    assert instance["registration_id"] is None and batch["registration_id"] is None
    assert any(e["kind"] == "instance_seen" and e["reason"] == "instance_login_identity_conflict" for e in events)


def test_gap_and_unknown_share_event_identity_for_downstream_idempotence(lab):
    h = lab
    new_batch(h)
    launch(h, endpoint=False)
    events = tick(h, registration(), 1003.)
    gap = next(e for e in events if e["kind"] == "monitor_gap")
    state = next(e for e in events if e["kind"] == "solver_state")
    for field in ("instance_id", "observer_generation", "sequence", "monotonic_ns"):
        assert gap[field] == state[field]


def test_sequence_monotonic_stamp_and_credentials_allowlist(lab):
    h = lab
    new_batch(h)
    launch(h)
    tick(h, registration(), 1003.)
    observer = Observer.values[0]
    observer.emit("running", "calculations_started", 1003.)
    first = h.monitor.drain_events()[0]
    h.now, h.mono = 990., 1004.  # Wall time regresses; ordering still advances.
    observer.emit("stopped", "calculations_ended", 990.)
    second = h.monitor.drain_events()[0]
    assert first["kind"] == second["kind"] == "solver_state"
    assert second["sequence"] > first["sequence"]
    assert second["monotonic_ns"] > first["monotonic_ns"]
    assert first["observer_generation"] == second["observer_generation"]
    assert second["observed_at"] == 990.
    assert "SECRET" not in json.dumps([first, second]) and "PRIVATE" not in json.dumps([first, second])


@pytest.mark.parametrize("host,listen_ip,listener_pid,expected", [
    ("127.0.0.1", "127.0.0.1", 20, True),
    ("localhost", "0.0.0.0", 20, True),
    ("127.0.0.1", "127.0.0.2", 20, False),
    ("127.0.0.1", "::", 20, False),
    ("192.0.2.1", "127.0.0.1", 20, False),
    ("127.0.0.1", "127.0.0.1", 99, False),
])
def test_existing_endpoint_requires_exact_local_listener_identity(lab, host, listen_ip, listener_pid, expected):
    h = lab
    new_batch(h)
    launch(h)
    h.scanner.add(99, 900., "fluent.exe")
    tick(h, registration(), 1003.)
    observer = next(o for o in Observer.values if o.session_id == instances(h)[0]["instance_id"])
    h.scanner.connections = [SimpleNamespace(status=psutil.CONN_LISTEN,
        pid=listener_pid, laddr=SimpleNamespace(ip=listen_ip, port=12345))]
    assert observer.options["endpoint_validator"](observer.session_id, host, 12345) is expected
    if expected:
        h.scanner.facts[20]["created"] = 1100.
        assert not observer.options["endpoint_validator"](observer.session_id, host, 12345)


@pytest.mark.parametrize("count", [1, 64, 128])
def test_detached_mpi_ranks_do_not_create_batches(lab, count):
    h = lab
    new_batch(h, "runwb2.exe")
    launch(h)
    h.scanner.add(30, 1002., "hydra_pmi_proxy.exe", 10)
    for index in range(count):
        h.scanner.add(50+index, 1003., "FL_MPI2520.EXE", 30 if index % 2 else 9999)
    h.scanner.add(300, 1003., "fl_mpi242.exe", 20)
    tick(h, registration(), 1004.)
    assert len(batches(h)) == len(instances(h)) == 1
    assert set(instances(h)[0]["member_keys"]) == {(20, 1002.), (300, 1003.)}


def test_nic_requires_real_local_address_and_unique_session_listener(lab, tmp_path):
    from portable_console.fluent_events import ServerInfoError, read_server_info
    h = lab
    new_batch(h)
    launch(h)
    tick(h, registration(), 1003.)
    o = Observer.values[0]
    path = tmp_path/"server-info.txt"
    path.write_text("192.0.2.12:12345\nfixture-secret\n")
    h.scanner.local_addresses = lambda: {"192.0.2.12"}
    def conn(pid):
        return SimpleNamespace(status=psutil.CONN_LISTEN, pid=pid,
            laddr=SimpleNamespace(ip="192.0.2.12", port=12345))
    h.scanner.connections = [conn(20)]
    observer = PassiveEventObserver(o.session_id, path, o.callback, **o.options)
    with pytest.raises(ServerInfoError):
        read_server_info(path)
    assert observer._read_info().host == "192.0.2.12"
    h.scanner.connections.append(conn(99))
    with pytest.raises(ServerInfoError):
        observer._read_info()
    h.scanner.connections = [conn(20)]
    h.scanner.local_addresses = lambda: set()
    with pytest.raises(ServerInfoError):
        observer._read_info()
    observer._unknown("endpoint_identity_unconfirmed")
    observer._unknown("endpoint_identity_unconfirmed")
    observer._unknown("SECRET")
    assert [e["reason"] for e in h.monitor.drain_events()] == [
        "endpoint_identity_unconfirmed", "observation_unknown"]


def test_fluent_workers_are_one_instance_and_retained_after_wrapper_exit(lab):
    h = lab
    new_batch(h)
    launch(h)
    h.scanner.add(21, 1002.2, "cx242.exe", parent=20)
    tick(h, registration(), 1003.)
    assert len(instances(h)) == 1
    original = instances(h)[0]["instance_id"]
    h.scanner.facts.pop(20)
    tick(h, registration("B"), 1005.)
    assert len(instances(h)) == 1 and instances(h)[0]["instance_id"] == original
    assert not instances(h)[0]["closed"] and instances(h)[0]["registration_id"] == "A"


def test_process_exit_releases_observer_and_ignores_late_callback(lab):
    h = lab
    new_batch(h)
    launch(h)
    tick(h, registration(), 1003.)
    observer = Observer.values[0]
    h.scanner.facts.pop(20)
    events = tick(h, registration(), 1010.)
    assert observer.stopped
    assert any(e["kind"] == "solver_state" and e["reason"] == "process_exit" for e in events)
    observer.emit("running", at=1011.)
    assert h.monitor.drain_events() == []


def test_observer_cleanup_does_not_hold_endpoint_validator_lock(lab):
    h = lab
    new_batch(h)
    launch(h)
    tick(h, registration(), 1003.)
    observer = Observer.values[0]
    completed = []

    def stop(**kwargs):
        ready = threading.Event()
        def validate():
            observer.options["endpoint_validator"](observer.session_id, "127.0.0.1", 12345)
            ready.set()
        worker = threading.Thread(target=validate, daemon=True)
        worker.start()
        completed.append(ready.wait(1))
        worker.join(1)
    observer.stop = stop
    h.scanner.facts.pop(20)
    tick(h, registration(), 1010.)
    assert completed == [True]


def test_scan_failure_freezes_then_fresh_progress_can_recover(lab):
    h = lab
    new_batch(h)
    launch(h)
    tick(h, registration(), 1003.)
    observer = Observer.values[0]
    observer.emit("running", at=1003.)
    h.monitor.drain_events()
    h.scanner.scan_error = True
    failed = tick(h, registration(), 1004.)
    assert h.monitor.last_error == "process_scan_unavailable"
    assert any(e["kind"] == "monitor_gap" and e["reason"] == "process_scan_unavailable" for e in failed)
    assert "PRIVATE" not in json.dumps(failed) and "SECRET" not in json.dumps(failed)
    observer.emit("running", at=1004.)
    assert not h.monitor.drain_events()
    h.scanner.scan_error = False
    tick(h, registration("B"), 1005.)
    assert h.monitor.last_error is None
    observer.emit("running", at=1005.)
    restored = h.monitor.drain_events()
    assert restored[-1]["state"] == "running" and restored[-1]["registration_id"] == "A"


def test_restore_preserves_assignment_but_other_boot_does_not(lab):
    h = lab
    new_batch(h)
    launch(h)
    tick(h, registration(), 1003.)
    state = json.loads(json.dumps(h.monitor.snapshot_state()))
    assert "serverinfo" not in json.dumps(state).casefold()
    restored = PassiveMonitor("boot", scanner=h.scanner, observer_factory=Observer,
        clock=lambda: h.now, monotonic=lambda: h.mono, poll_interval=0, initial_state=state)
    try:
        restored.tick(registration("B"))
        assert restored.snapshot_state()["instances"][0]["registration_id"] == "A"
    finally:
        restored.close()
    other = PassiveMonitor("new-boot", scanner=h.scanner, observer_factory=Observer,
        clock=lambda: h.now, monotonic=lambda: h.mono, poll_interval=0, initial_state=state)
    try:
        other.tick(registration("B"))
        assert all(row["registration_id"] is None for row in other.snapshot_state()["instances"])
    finally:
        other.close()


def test_verified_legacy_seeding_keeps_original_without_claiming_other_process(lab):
    h = lab
    h.scanner.add(20, 800., "fl242.exe")
    h.scanner.add(99, 900., "fluent.exe")
    seed = {"pid": 20, "created": 800., "registration_id": "ORIGINAL", "owner": r"PC\shared",
            "session_token": "boot:1:auth"}
    monitor = PassiveMonitor("boot", scanner=h.scanner, observer_factory=Observer,
        clock=lambda: h.now, monotonic=lambda: h.mono, poll_interval=0, seed_bindings=[seed])
    try:
        events = monitor.tick(registration("B"))
        assert any(e["kind"] == "instance_seen" and e["registration_id"] == "ORIGINAL" for e in events)
        state = monitor.snapshot_state()["instances"]
        assert next(row for row in state if row["pid"] == 20)["registration_id"] == "ORIGINAL"
        assert next(row for row in state if row["pid"] == 99)["registration_id"] is None
    finally:
        monitor.close()


def test_shared_legacy_members_do_not_merge_independent_primary_instances(lab):
    h = lab
    h.scanner.add(20, 800., "fl242.exe")
    h.scanner.add(30, 801., "fl242.exe")
    shared = [{"pid": 20, "created": 800.}, {"pid": 30, "created": 801.}]
    seeds = [{**row, "registration_id": "ORIGINAL", "owner": r"PC\shared",
              "session_token": "boot:1:auth", "members": shared} for row in shared]
    monitor = PassiveMonitor("boot", scanner=h.scanner, observer_factory=Observer,
        clock=lambda: h.now, monotonic=lambda: h.mono, poll_interval=0, seed_bindings=seeds)
    try:
        monitor.tick(registration("B"))
        rows = monitor.snapshot_state()["instances"]
        assert len(rows) == 2
        assert all(row["member_keys"] == [(row["pid"], row["created"])] for row in rows)
    finally:
        monitor.close()


def test_conflicting_legacy_primary_owners_are_not_silently_selected(lab):
    h = lab
    h.scanner.add(20, 800., "fl242.exe")
    seeds = [{"pid": 20, "created": 800., "registration_id": person} for person in ("A", "B")]
    monitor = PassiveMonitor("boot", scanner=h.scanner, observer_factory=Observer,
        clock=lambda: h.now, monotonic=lambda: h.mono, poll_interval=0, seed_bindings=seeds)
    try:
        monitor.tick(registration("C"))
        assert monitor.snapshot_state()["instances"][0]["registration_id"] is None
    finally:
        monitor.close()


def test_consumer_or_observer_failure_never_raises_into_caller(lab):
    h = lab
    h.monitor.on_event = lambda event: 1 / 0
    h.monitor.observer_factory = lambda *args, **kwargs: 1 / 0
    new_batch(h)
    launch(h)
    events = tick(h, registration(), 1003.)
    assert any(e["kind"] == "monitor_gap" and e["reason"] == "event_observer_unavailable" for e in events)


def test_progress_forwarding_does_not_cache_business_running_state():
    now = [1.]
    received = []
    observer = PassiveEventObserver("synthetic", "never-opened", received.append, monotonic=lambda: now[0])
    # No thread, file or network is opened by calling the synchronous filter.
    for at in (1., 1.1, 2., 3.):
        now[0] = at
        observer._emit({"state": "running", "event": "calculation_progress", "observed_at": at})
    assert [e["observed_at"] for e in received] == [1., 2., 3.]


def test_default_endpoint_approval_stats_only_explicit_owned_serverinfo(tmp_path, monkeypatch):
    import win32security
    approved = tmp_path / "serverinfo-fixture.txt"
    approved.write_text("synthetic endpoint fixture", encoding="utf-8")
    scanner = PassiveScanner()
    scanner.identity = lambda fact: IDENTITY
    fake = SimpleNamespace(create_time=lambda: 1001., cwd=lambda: str(tmp_path))
    monkeypatch.setattr(psutil, "Process", lambda pid: fake)
    descriptor = SimpleNamespace(GetSecurityDescriptorOwner=lambda: "synthetic-sid")
    monkeypatch.setattr(win32security, "GetNamedSecurityInfo", lambda *a: descriptor)
    monkeypatch.setattr(win32security, "LookupAccountSid", lambda *a: ("shared", "PC", 1))
    fact = {"pid": 20, "created": 1001.}
    assert scanner.server_info_path(fact, ["fluent.exe", "-sifile=" + str(approved)]) == str(approved)
    # An arbitrary text, case, journal or credential file is never approved.
    for filename in ("notes.txt", "case.cas.h5", "run.jou", "password.txt"):
        assert scanner.server_info_path(fact, ["fluent.exe", "-sifile=" + str(tmp_path / filename)]) is None
    monkeypatch.setattr(win32security, "LookupAccountSid", lambda *a: ("other", "PC", 1))
    assert scanner.server_info_path(fact, ["fluent.exe", "-sifile=" + str(approved)]) is None


def test_passive_events_integrate_with_solver_ledger_without_preparation_charge(lab, tmp_path):
    from local_usage.store import Store
    from portable_console.solver_ledger import SolverLedger
    h = lab
    ledger = SolverLedger(Store(tmp_path / "synthetic.db"), "boot", clock=lambda: h.now)
    declared = ledger.start(r"PC\shared", "boot:1:auth", "A", "student A")

    def consume(events):
        for event in events:
            ledger.consume(event)

    consume(tick(h, declared))
    h.scanner.add(10, 1001.)
    consume(tick(h, declared, 1002.))
    launch(h)
    consume(tick(h, declared, 1003.))
    observer = Observer.values[0]
    observer.emit("running", "calculations_started", 1003.)
    consume(h.monitor.drain_events())
    h.now = h.mono = 1010.
    observer.emit("running", at=1010.)
    consume(h.monitor.drain_events())
    h.now = h.mono = 1020.
    observer.emit("paused", "calculations_paused", 1020.)
    consume(h.monitor.drain_events())
    intervals = ledger.snapshot()["intervals"]
    assert len(intervals) == 1
    assert intervals[0]["registration_id"] == declared["id"]
    assert intervals[0]["started"] == 1003. and intervals[0]["ended"] == 1020.
    assert ledger.registrations()[0]["solver_seconds"] == 17.


@pytest.mark.parametrize("args,expected", [
    (["fluent.exe", "-sifile=serverinfo.txt"], "serverinfo.txt"),
    (["fluent.exe", "-sifile", "serverinfo.txt"], "serverinfo.txt"),
    (["fluent.exe", "-sifile=one", "-sifile=two"], None),
    (["fluent.exe", "-i", "case.jou"], None),
    (["fluent.exe", "-sifile"], None),
    (["fluent.exe", "-sifile-invalid"], None),
])
def test_endpoint_argument_parser_only_accepts_single_explicit_sifile(args, expected):
    assert existing_sifile(args) == expected
