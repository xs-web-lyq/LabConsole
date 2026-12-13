"""Verify the passive 2.6 deliverable using only owned Test pipes and temp data.

Never installs/repairs a host, changes IFEO, calls a solver-control API, or finds
and kills a process by name. The native monitor may query existing processes
and subscribe to its existing read-only event source. Existing batches remain
unassigned. Synthetic evidence is seeded before the temporary host starts.
"""
import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import csv
from datetime import datetime, timedelta
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import uuid

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from agent.ipc import call
from local_usage.store import Store, TZ
from portable_console.solver_ledger import BASIS, CAPABILITIES, SolverLedger, canonical, period_bounds
from portable_console.version import VERSION
from tools.process_utils import stop_tree


def digest(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def windows_identity():
    """Read this verifier's token; never put the private identifiers in a report."""
    import win32api
    import win32con
    import win32security
    token = win32security.OpenProcessToken(win32api.GetCurrentProcess(), win32con.TOKEN_QUERY)
    try:
        sid = win32security.GetTokenInformation(token, win32security.TokenUser)[0]
        user, domain, _ = win32security.LookupAccountSid(None, sid)
        return (domain + "\\" + user if domain else user,
                win32security.GetTokenInformation(token, win32security.TokenSessionId),
                str(win32security.GetTokenInformation(token, win32security.TokenStatistics)["AuthenticationId"]))
    finally:
        token.Close()


def fluent_baseline():
    """Counts only; no command line, endpoint, process handle or private data."""
    import psutil
    pattern = re.compile(r"(?:fluent|fl|fl\d{3,6}|fl_mpi\d*|cx\d*)\.exe", re.I)
    counts = {}
    for process in psutil.process_iter(["name"]):
        name = process.info["name"]
        if name and pattern.fullmatch(name):
            counts[name] = counts.get(name, 0) + 1
    return counts


class OwnedProcess:
    """Retain the process creation identity before cleaning our own tree."""
    def __init__(self, arguments, environment, output):
        import psutil
        self.output = Path(output).open("wb")
        self.process = subprocess.Popen(arguments, cwd=ROOT, env=environment,
                                        stdout=self.output, stderr=subprocess.STDOUT)
        try:
            self.created = psutil.Process(self.process.pid).create_time()
        except psutil.NoSuchProcess:
            self.created = None

    def close(self):
        import psutil
        try:
            if self.process.poll() is None:
                try:
                    current_created = psutil.Process(self.process.pid).create_time()
                except psutil.NoSuchProcess:
                    current_created = self.created
                if self.created is None or current_created != self.created:
                    raise RuntimeError("Refusing cleanup without the owned process creation identity")
            stop_tree(self.process)
        finally:
            self.output.close()


def isolated_call(pipe, body, server_root=None, timeout_ms=30000):
    if not re.fullmatch(r"LabConsole\.Test\.[0-9a-f]{32}", pipe):
        raise ValueError("Only this verifier's random Test pipe is permitted")
    return call(pipe, body, expected_server_root=server_root, timeout_ms=timeout_ms)


def pipe_unavailable(error):
    return isinstance(error, TimeoutError) or getattr(error, "winerror", None) in (2, 3, 53, 109, 231)


def wait_ready(pipe, host, server_root):
    deadline = time.monotonic() + 60
    while True:
        try:
            return isolated_call(pipe, {"action": "list"}, server_root)
        except Exception as error:
            if not pipe_unavailable(error):
                raise
            if host.process.poll() is not None:
                raise AssertionError("Temporary host exited; see its verifier-owned log") from None
            if time.monotonic() >= deadline:
                raise
            time.sleep(.1)


def concurrent_reads(pipe, server_root):
    workers, per_worker = 8, 16
    barrier = threading.Barrier(workers)
    def read(_worker):
        barrier.wait(timeout=30)
        for _ in range(per_worker):
            result = isolated_call(pipe, {"action": "list"}, server_root)
            assert result["version"] == VERSION and result["monitor_only"] is True
        return per_worker
    start = time.monotonic()
    with ThreadPoolExecutor(max_workers=workers) as pool:
        count = sum(pool.map(read, range(workers)))
    return dict(workers=workers, requests=count, seconds=round(time.monotonic()-start, 3))


def seed_evidence(folder):
    """Pure SQLite fixtures, with no Windows process or endpoint association."""
    now = time.time()
    week, week_begin, _ = period_bounds("week", now=now)
    month, month_begin, _ = period_bounds("month", now=now)
    begin, end = max(week_begin, month_begin, now-120), now-.1
    assert end > begin, "Retry outside the first 100 milliseconds of a reporting boundary"
    clock = [begin]
    store = Store(folder/"usage.db", "Monitor26 synthetic verification server")
    ledger = SolverLedger(store, "synthetic-verification-boot", lambda: clock[0])
    owner = "VERIFY\\synthetic"
    registration = ledger.start(owner, "synthetic-private-token", "VERIFY26", "Verification fixture")
    middle = begin + (end-begin)/2
    for sequence, state, at in ((1, "running", begin), (2, "running", middle),
                                (3, "unknown", middle), (4, "stopped", end)):
        clock[0] = at
        assert ledger.consume(dict(kind="solver_state", batch_id="verification-batch", instance_id="verification-instance",
            registration_id=registration["id"], boot="synthetic-verification-boot", created=begin,
            state=state, observed_at=at, sequence=sequence, observer_generation="synthetic-events",
            monotonic_ns=int((at-begin+1000)*1e9), closed=state=="stopped"))
    clock[0] = end
    ledger.confirm(owner, "verification-batch", middle, end, "Synthetic report evidence only", "fixture-confirmation")
    ledger.archive(registration["id"], owner, "fixture-archive")
    return dict(week=week, month=month, automatic_seconds=middle-begin, manual_seconds=end-middle,
                total_seconds=end-begin, registration_id=registration["id"])


def own_db(folder):
    return closing(sqlite3.connect((folder/"usage.db").resolve().as_uri()+"?mode=ro", uri=True, timeout=3))


def verify_report(pipe, server_root, folder, artifacts, mode, period, label, expected):
    options = {"period": period, "week_ending" if period=="week" else "month": label}
    report = isolated_call(pipe, {"action": "solver_report", **options}, server_root)["report"]
    assert report["basis"] == BASIS and report["timezone"] == "Asia/Shanghai"
    assert report["period"] == period and report["label"] == label
    row = next(row for row in report["summary"] if row["student_id"] == "VERIFY26")
    for key in ("automatic", "manual", "total"):
        assert abs(row[key+"_hours"]*3600-expected[key+"_seconds"]) < .001
    exported = isolated_call(pipe, {"action": "solver_export", **options}, server_root)
    directory = Path(exported["directory"]).resolve()
    assert directory.is_relative_to(folder) and directory.parent.parent.name == period
    bundle = json.loads((directory/"report.json").read_text(encoding="utf-8"))
    assert bundle["ledger_revision"] == exported["ledger_revision"]
    pointer = json.loads((directory.parent/"latest.json").read_text(encoding="utf-8"))
    # The background publisher may have produced a newer complete bundle after
    # the explicit export returned. Validate what the pointer actually names.
    published = (directory.parent/pointer["directory"]).resolve()
    assert published.parent == directory.parent and published.is_dir()
    published_report = json.loads((published/"report.json").read_text(encoding="utf-8"))
    assert pointer["ledger_revision"] == published_report["ledger_revision"]
    assert all((published/name).is_file() for name in ("summary.csv", "details.csv"))
    target = artifacts/(mode+"-"+period+"-report")
    target.mkdir(exist_ok=True)
    shutil.copy2(directory/"report.json", target/"report.json")
    for path in exported["files"]:
        path = Path(path).resolve()
        assert path.parent == directory and path.name in ("summary.csv", "details.csv")
        assert path.read_bytes().startswith(b"\xef\xbb\xbf")
        shutil.copy2(path, target/path.name)
        with path.open(encoding="utf-8-sig", newline="") as source:
            rows = list(csv.reader(source))
        assert len(rows) >= 2 and all(len(row)==len(rows[0]) for row in rows), path.name+": blank or inconsistent CSV records"
    return dict(label=label, fixture_hours=row["total_hours"], csv_pair=True,
                complete_bundle_pointer=True, directory=str(target))


def verify_snapshot(folder, registration_id, owner, artifacts, mode):
    path = folder/"solver-usage-v2.json"
    deadline = time.monotonic() + 45  # Production snapshot cadence is 30 seconds.
    while True:
        try:
            value = json.loads(path.read_text(encoding="utf-8"))
            if any(row["registration_id"]==registration_id and row["archived_at"] is not None
                   for row in value["registrations"]):
                break
        except (FileNotFoundError, json.JSONDecodeError):
            pass
        if time.monotonic() > deadline:
            raise AssertionError("New complete solver snapshot was not published")
        time.sleep(.1)
    assert value["schema_version"] == 2 and value["kind"] == "solver-usage"
    assert value["producer_version"] == VERSION and value["accounting_basis"] == BASIS
    assert value["source_id"] and value["snapshot_id"] and isinstance(value["ledger_revision"], int)
    text = canonical(value)
    assert owner not in text and "synthetic-private-token" not in text
    forbidden = {"owner", "actor", "session_token", "auth_id", "password", "token", "endpoint", "server_info", "cmdline"}
    def private_keys(item):
        if isinstance(item, dict):
            assert not forbidden.intersection(item)
            for child in item.values():
                private_keys(child)
        elif isinstance(item, list):
            for child in item:
                private_keys(child)
    private_keys(value)
    facts = {key:item for key,item in value.items() if key not in ("snapshot_id", "as_of", "producer_version", "facts_hash")}
    assert hashlib.sha256(canonical(facts).encode()).hexdigest() == value["facts_hash"]
    (artifacts/(mode+"-solver-snapshot.json")).write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")
    return dict(schema_version=2, producer_version=VERSION, private_fields_absent=True, facts_hash_valid=True)


def verify_executable(exe):
    from tools.pe_manifest import manifest
    from PyInstaller.archive.readers import CArchiveReader
    original = digest(exe)
    assert original == exe.with_suffix(".exe.sha256").read_text(encoding="ascii").split()[0]
    assert "asInvoker" in manifest(exe)
    archive = CArchiveReader(str(exe))
    pyz = archive.open_embedded_archive("PYZ.pyz")
    forbidden = ("core.connect", "core.network")
    assert not any(name==prefix or name.startswith(prefix+".") for name in pyz.toc for prefix in forbidden)
    assert not any(name.endswith("config.json") for name in archive.toc)
    for required in ("portable_console.monitor_service", "portable_console.solver_ledger", "portable_console.passive_monitor"):
        assert required in pyz.toc, "Missing passive module: " + required
    return dict(sha256=original, x64_as_invoker=True, campus_network_modules_absent=True,
                embedded_config_absent=True, passive_modules_present=True,
                local_readonly_fluent_grpc_expected=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--source", action="store_true")
    mode.add_argument("--exe", type=Path)
    parser.add_argument("--artifacts", type=Path, default=ROOT/"artifacts"/"monitor26-verification")
    args = parser.parse_args()
    if os.name != "nt":
        raise RuntimeError("This verifier requires real Windows named-pipe authentication")
    artifacts = args.artifacts.resolve()
    artifacts.mkdir(parents=True, exist_ok=True)
    mode = "source" if args.source else "native"
    result = dict(version=VERSION, mode=mode, passed=False, production_installation_performed=False,
                  existing_processes_controlled=False, cleanup_scope="verifier-created process trees only")
    report_file = artifacts/(mode+"-verification.json")
    exe = args.exe.resolve() if args.exe else None
    try:
        if exe:
            result["executable"] = verify_executable(exe)
        program = [sys.executable, "-m", "portable_console.entry"] if args.source else [str(exe)]
        pipe = "LabConsole.Test." + uuid.uuid4().hex
        temp_base = Path.home()/"AppData"/"Local"/"Temp"
        if temp_base.drive.casefold() != "c:":
            raise RuntimeError("Verification data must be on C:, not the shared project volume")
        temp_base.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix="labconsole-monitor26-", dir=temp_base) as temporary:
            folder = Path(temporary).resolve()
            environment = {key:value for key,value in os.environ.items() if not key.upper().startswith(("PYTHON", "_PYI"))}
            environment["PYTHONDONTWRITEBYTECODE"] = "1"
            environment["LOCALAPPDATA"] = str(folder/"profile")
            if exe:
                environment["PATH"] = str(Path(os.environ["SystemRoot"])/"System32")
            expected = seed_evidence(folder)
            result["real_fluent_process_baseline"] = fluent_baseline()
            result["monitor_limitation"] = "May query existing processes/read-only events; no solver-control RPC or state query is issued by this verifier"
            server_root = exe.parent if exe else None
            host = gui = offline = None
            try:
                host = OwnedProcess([*program, "--host", "--test-data", str(folder), "--pipe", pipe], environment, artifacts/(mode+"-host.log"))
                owner, session, authentication = windows_identity()
                initial = wait_ready(pipe, host, server_root)
                assert initial["owner"].casefold() == owner.casefold()
                assert initial["version"] == VERSION and set(CAPABILITIES).issubset(initial["capabilities"])
                assert initial["monitor_only"] and not initial["registered"]
                result["concurrent_ipc"] = concurrent_reads(pipe, server_root)
                new = isolated_call(pipe, dict(action="start", student="Verification user", student_id="VERIFY-IPC",
                    owner="VERIFY\\spoofed", session_token="spoofed", purpose="must be ignored"), server_root)["entry"]
                assert new["purpose"] == "" and "session_token" not in new
                listed = isolated_call(pipe, {"action":"list"}, server_root)
                current = next(row for row in listed["entries"] if row["id"]==new["id"])
                assert current["solver_seconds"] == 0 and new["id"] in listed["current_ids"] and listed["registered"]
                with own_db(folder) as db:
                    stored_owner, token = db.execute("SELECT owner,session_token FROM entries WHERE id=?", (new["id"],)).fetchone()
                    assert stored_owner.casefold() == owner.casefold() and token.endswith(f":{session}:{authentication}")
                    assert not db.execute("SELECT 1 FROM entry_intervals WHERE entry_id=?", (new["id"],)).fetchone()
                    assert not db.execute("SELECT 1 FROM solver_intervals WHERE registration_id=?", (new["id"],)).fetchone()
                result["authenticated_windows_identity"] = True
                result["spoofed_identity_ignored"] = True
                result["start_without_purpose_or_preparation_time"] = True
                for action in ("gate_context", "gate_authorize", "gate_validate"):
                    reply = isolated_call(pipe, {"action":action, "target":"not-installed-fixture.exe", "grant":"expired-fixture"}, server_root)
                    assert reply["allowed"] and reply["grant"] is None and reply["observation"] is None and reply["monitor_only"]
                result["old_gate_api_no_permission_dependency"] = True
                capture = artifacts/(mode+"-main-ui.png")
                capture.unlink(missing_ok=True)
                gui = OwnedProcess([*program, "--smoke-gui", "--pipe", pipe, "--capture", str(capture)], environment, artifacts/(mode+"-gui.log"))
                assert gui.process.wait(timeout=45) == 0 and capture.is_file() and capture.stat().st_size > 10000
                result["main_ui_capture"] = str(capture)
                archive_body = dict(action="archive_registration", id=new["id"], request_id=uuid.uuid4().hex)
                first = isolated_call(pipe, archive_body, server_root)
                with own_db(folder) as db:
                    count = db.execute("SELECT count(*) FROM audit WHERE entry_id=?", (new["id"],)).fetchone()[0]
                assert isolated_call(pipe, archive_body, server_root) == first
                assert first["stopped"] == 0 and first["entry"]["archived"]
                with own_db(folder) as db:
                    assert db.execute("SELECT count(*) FROM audit WHERE entry_id=?", (new["id"],)).fetchone()[0] == count
                assert not isolated_call(pipe, {"action":"list"}, server_root)["registered"]
                result["archive_idempotent_without_process_stop"] = True
                result["reports"] = {period:verify_report(pipe, server_root, folder, artifacts, mode, period, expected[period], expected)
                                     for period in ("week", "month")}
                result["snapshot"] = verify_snapshot(folder, new["id"], owner, artifacts, mode)
                host.close()
                host = None
                try:
                    isolated_call(pipe, {"action":"list"}, server_root, timeout_ms=1000)
                except Exception as error:
                    if not pipe_unavailable(error):
                        raise
                else:
                    raise AssertionError("Owned host should be offline for the legacy wrapper check")
                fixture = folder/"verification-command.exe"
                shutil.copy2(Path(os.environ["SystemRoot"])/"System32"/"cmd.exe", fixture)
                marker = "MONITOR26_OFFLINE_COMPATIBILITY_OK"
                offline_log = artifacts/(mode+"-offline-launch.log")
                offline = OwnedProcess([*program, "--pipe", pipe, "--gate-target", str(fixture), "--gate", str(fixture),
                    "/d", "/c", "echo "+marker+" & exit /b 37"], environment, offline_log)
                assert offline.process.wait(timeout=30) == 37
                offline.close()
                offline = None
                assert marker in offline_log.read_bytes().decode("ascii", errors="replace")
                result["offline_legacy_wrapper"] = dict(exit_code_preserved=37, stdout_preserved=True,
                    fixture_arguments_executed=True, target="verifier-owned copy of Windows cmd.exe", monitoring_unavailable=True)
            finally:
                for child in (offline, gui, host):
                    if child is not None:
                        child.close()
        result["temporary_data_cleaned"] = True
        if exe:
            assert digest(exe) == result["executable"]["sha256"], "Original executable changed during verification"
            result["executable"]["unchanged_after_verification"] = True
        result["passed"] = True
    except Exception as error:
        result["failure"] = dict(type=type(error).__name__, message=str(error))
        raise
    finally:
        report_file.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    print("PASS monitor26: authenticated isolated IPC, zero preparation, idempotent archive, private versioned snapshot, week/month CSV, GUI, offline legacy wrapper; no installation or existing-process control")


if __name__ == "__main__":
    main()
