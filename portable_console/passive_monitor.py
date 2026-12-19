"""Best-effort process discovery and read-only Fluent event subscriptions.

This module has no launch, Job, process-control, case-file or solver-command API.
Only a newly *observed* controller may inherit one unambiguous registration.
Pre-existing/untraceable controllers stay unassigned until explicitly confirmed.
The caller persists snapshot_state() and consumes the returned event dictionaries.
All discovery/subscription/consumer failures are contained in this side channel.
"""
from __future__ import annotations

import copy
import hashlib
import ipaddress
import json
import math
import ntpath
import os
from pathlib import Path
import queue
import re
import socket
import stat
import threading
import time
import uuid

import psutil

from portable_console.fluent_events import FluentEventObserver, read_server_info


_SOLVER_STATES = {"running", "paused", "stopped", "unknown"}
_FLUENT = re.compile(r"(?:fluent\d*|fl|fl\d{3,6}|fl_mpi\d*|cx\d*|cortex)\.exe", re.I)
_MPI_WORKER = re.compile(r"fl_mpi\d*\.exe", re.I)
_OBSERVATION_REASONS = frozenset({
    "connecting", "connected_state_unconfirmed", "event_stream_closed", "connect_timeout",
    "server_info_nonlocal_endpoint", "server_info_unavailable", "server_info_incomplete",
    "endpoint_identity_unconfirmed", "observer_dependency_unavailable", "observer_transport_failure",
    "grpc_unavailable", "grpc_unauthenticated", "grpc_permission_denied",
})
_PYTHON = re.compile(r"(?:python(?:w|\d+(?:\.\d+)*)?|py|ipython)\.exe", re.I)
_INFO_NAME = re.compile(r"(?:server[-_]?info|fluent[-_]?server[-_]?info)[\w.-]*\.txt", re.I)


def _finite(value):
    return type(value) in (int, float) and math.isfinite(value)


def _key(fact):
    return fact["pid"], fact["created"]


def _valid_fact(fact):
    return (isinstance(fact, dict) and type(fact.get("pid")) is int and fact["pid"] > 0
            and _finite(fact.get("created")) and fact["created"] > 0)


def _identifier(prefix, boot, pid, created):
    raw = json.dumps([boot, pid, float(created)], separators=(",", ":"))
    return prefix + ":" + hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]


def _batch_kind(fact):
    name = ntpath.basename(fact.get("name", ""))
    if _PYTHON.fullmatch(name):
        return "python"
    if name.casefold() in ("runwb2.exe", "ansyswbu.exe"):
        return "workbench"
    return None


def existing_sifile(arguments):
    """Extract exactly one explicit -sifile; never inspect other input files."""
    if not isinstance(arguments, (list, tuple)) or not all(isinstance(a, str) and "\0" not in a for a in arguments):
        return None
    values = []
    for index, arg in enumerate(arguments[1:], 1):
        folded = arg.casefold()
        if folded == "-sifile":
            if index + 1 >= len(arguments) or arguments[index + 1].startswith("-"):
                return None
            values.append(arguments[index + 1])
        elif folded.startswith("-sifile="):
            values.append(arg.split("=", 1)[1])
        elif folded.startswith("-sifile"):
            return None
    if len(values) != 1:
        return None
    value = values[0]
    if len(value) >= 2 and value[0] == value[-1] == '"':
        value = value[1:-1]
    return value or None


class PassiveScanner:
    """Low-frequency query-only psutil adapter. No filesystem search is used."""

    def __init__(self):
        from portable_console.usage import ProcessScanner
        from portable_console.progress_evidence import TranscriptReader
        self.progress_sample = TranscriptReader().sample
        self._identity = ProcessScanner()

    def scan(self):
        return self._identity.scan()

    def identity(self, fact):
        return self._identity.identity(fact)

    def state(self, pid, created):
        return self._identity.state(pid, created)

    def cmdline(self, fact):
        process = psutil.Process(fact["pid"])
        if process.create_time() != fact["created"]:
            return []
        return process.cmdline()

    def listeners(self):
        return psutil.net_connections(kind="tcp")

    def local_addresses(self):
        return {addr.address for nic in psutil.net_if_addrs().values() for addr in nic
                if addr.family in (socket.AF_INET, socket.AF_INET6) and "%" not in addr.address}

    def current(self, pid):
        process = psutil.Process(pid)
        return {"pid": pid, "created": process.create_time(), "ppid": process.ppid(), "name": process.name()}

    def server_info_path(self, fact, arguments):
        value = existing_sifile(arguments)
        if not value:
            return None
        process = psutil.Process(fact["pid"])
        if process.create_time() != fact["created"]:
            return None
        filename = Path(value)
        if not filename.is_absolute():
            filename = Path(process.cwd()) / filename
        filename = Path(os.path.abspath(filename))
        # Existing explicit endpoint files only, on a local fixed-style path.
        # A case/data/transcript or arbitrary *.txt is never opened by discovery.
        if (str(filename).startswith(("\\\\", "//")) or not filename.drive
                or not _INFO_NAME.fullmatch(filename.name)):
            return None
        for item in (*reversed(filename.parents), filename):
            properties = item.lstat()
            if stat.S_ISLNK(properties.st_mode) or getattr(properties, "st_file_attributes", 0) & 0x400:
                return None
        properties = filename.stat()
        if not stat.S_ISREG(properties.st_mode) or properties.st_size > 4096:
            return None
        # Only the process owner's explicitly named server-info file is allowed.
        import win32security
        descriptor = win32security.GetNamedSecurityInfo(str(filename), win32security.SE_FILE_OBJECT,
                                                       win32security.OWNER_SECURITY_INFORMATION)
        account, domain, _ = win32security.LookupAccountSid(None, descriptor.GetSecurityDescriptorOwner())
        file_owner = (domain + "\\" + account if domain else account).casefold()
        identity = self.identity(fact)
        return str(filename) if identity and identity[0].casefold() == file_owner else None


class PassiveEventObserver(FluentEventObserver):
    """Keep fresh progress heartbeats; the ledger owns business-state dedup."""

    def __init__(self, *args, monotonic=time.monotonic, progress_interval=1.0, **kwargs):
        super().__init__(*args, **kwargs)
        self._passive_monotonic = monotonic
        self._progress_interval = progress_interval
        self._progress_at = float("-inf")

    def _read_info(self):
        def local(host, port):
            return self.endpoint_validator and self.endpoint_validator(self.session_id, host, port)
        return read_server_info(self.server_info_file, verify_local=local)

    def _emit(self, notification):
        if self._stop.is_set():
            return
        now = self._passive_monotonic()
        if (notification.get("state") == "unknown" and self._last_state == "unknown"
                and notification.get("reason") == self._last_unknown):
            return
        if notification.get("event") == "calculation_progress":
            if now - self._progress_at < self._progress_interval:
                return
            self._progress_at = now
        else:
            self._progress_at = float("-inf")
        try:
            self.callback(notification)
            self._last_state = notification.get("state")
            self._last_unknown = notification.get("reason")
        except Exception:
            pass  # A failed statistics consumer must never affect a solver.


class PassiveMonitor:
    """Discover/query only. tick accepts one registration or a list.

    Registrations use id, owner, session_token, started (student fields optional).
    seed_bindings contains caller-verified pid/created/registration_id bindings,
    optionally batch_id, owner, session_token and members=[{pid,created}].
    snapshot_state is private persistence input, not a public export protocol.
    Returned events are delivered to on_event too when that callback is supplied;
    callers must choose one consumption path rather than consume both.
    """

    def __init__(self, boot, *, on_event=None, scanner=None, observer_factory=None,
                 clock=time.time, monotonic=time.monotonic, initial_state=None,
                 seed_bindings=None, poll_interval=2.0, max_observers=256):
        self.boot = str(boot)
        self.clock, self.monotonic = clock, monotonic
        self.scanner = scanner or PassiveScanner()
        self.observer_factory = observer_factory or PassiveEventObserver
        self.on_event = on_event
        self.poll_interval, self.max_observers = max(0., float(poll_interval)), max(0, int(max_observers))
        self._lock = threading.RLock()
        self._raw = queue.SimpleQueue()
        self._out = []
        self._batches, self._instances = {}, {}
        self._assigned = {}
        self._observers, self._streams = {}, {}
        self._known_keys, self._facts, self._trusted = set(), {}, {}
        self._last_reason, self._last_good, self._invalid_since = {}, {}, {}
        self._samples = {}
        self._progress_active = set()
        self._observer_unknown = set()
        self._baseline_done, self._closed = False, False
        self._last_poll = float("-inf")
        self.last_error = None
        self._restore(initial_state)
        self._seed(seed_bindings or [])

    def _restore(self, state):
        if not isinstance(state, dict) or state.get("schema_version") != 1 or state.get("boot") != self.boot:
            return
        for row in state.get("batches", []):
            if _valid_fact(row) and isinstance(row.get("batch_id"), str):
                self._batches[row["batch_id"]] = copy.deepcopy(row)
                self._known_keys.add(_key(row))
        for row in state.get("instances", []):
            if (_valid_fact(row) and isinstance(row.get("instance_id"), str)
                    and row.get("batch_id") in self._batches):
                restored = copy.deepcopy(row)
                restored["member_keys"] = [tuple(key) for key in restored.get("member_keys", [])
                                           if isinstance(key, (list, tuple)) and len(key) == 2]
                self._instances[row["instance_id"]] = restored
                self._known_keys.update(restored["member_keys"])

    def _seed(self, rows):
        rows = [raw for raw in rows if _valid_fact(raw) and isinstance(raw.get("registration_id"), str)]
        primary_owners, member_sources = {}, {}
        for raw in rows:
            primary_owners.setdefault(_key(raw), set()).add(raw["registration_id"])
            primary = _key(raw)
            for member in [raw, *raw.get("members", [])]:
                if _valid_fact(member):
                    member_sources.setdefault(_key(member), set()).add(primary)
        for raw in rows:
            if len(primary_owners[_key(raw)]) != 1:
                continue
            bid = raw.get("batch_id") or "legacy-registration:" + raw["registration_id"]
            identity = self._registration_identity(raw)
            batch = {"batch_id": bid, "boot": self.boot, "pid": raw["pid"], "created": raw["created"],
                     "batch_kind": "legacy-verified", "registration_id": raw["registration_id"],
                     "state": "known", "reason": "legacy_verified_binding", "identity": identity,
                     "has_instances": True}
            if bid not in self._batches:
                self._batches[bid] = batch
                self._put("batch_seen", batch, batch_kind="legacy-verified", has_instances=True)
            iid = _identifier("instance", self.boot, raw["pid"], raw["created"])
            members = [_key(raw), *(_key(row) for row in raw.get("members", []) if _valid_fact(row)
                and (_key(row) == _key(raw) or (_key(row) not in primary_owners and len(member_sources[_key(row)]) == 1)))]
            if iid not in self._instances:
                self._instances[iid] = {"instance_id": iid, "batch_id": bid, "boot": self.boot,
                    "pid": raw["pid"], "created": raw["created"], "registration_id": raw["registration_id"],
                    "state": "unknown", "reason": "legacy_verified_binding", "identity": identity,
                    "member_keys": list(set(members)), "closed": False}
                self._put("instance_seen", self._instances[iid])
            self._known_keys.update(members)

    def _now(self):
        return float(self.clock())

    def _mono_ns(self):
        return int(self.monotonic() * 1_000_000_000)

    def _put(self, kind, row=None, **extra):
        row = row or {}
        event = {"kind": kind, "boot": self.boot, "observed_at": self._now(),
                 "batch_id": row.get("batch_id"), "instance_id": row.get("instance_id"),
                 "registration_id": row.get("registration_id"), "pid": row.get("pid"),
                 "created": row.get("created"), "state": row.get("state", "unknown"),
                 "reason": row.get("reason", "observation_unknown"), **extra}
        self._out.append(event)

    @staticmethod
    def _registration_identity(row):
        try:
            _, session, auth = row["session_token"].split(":", 2)
            return [row["owner"].casefold(), int(session), str(auth)]
        except (KeyError, TypeError, ValueError, AttributeError):
            return None

    def _identity(self, fact):
        try:
            value = self.scanner.identity(fact)
            return [value[0].casefold(), int(value[1]), str(value[2])] if value else None
        except Exception:
            return None

    def _chain(self, fact):
        chain, visited, current = [], set(), fact
        for _ in range(64):
            key = _key(current)
            if key in visited:
                return chain, False
            visited.add(key)
            chain.append(current)
            parent_pid = current.get("ppid", 0)
            if not parent_pid:
                return chain, True
            parent = self._facts.get(parent_pid)
            if not parent or parent["created"] > current["created"]:
                return chain, False
            current = parent
        return chain, False

    def _assignment(self, fact, registrations, complete):
        identity = self._identity(fact)
        if not complete:
            return None, identity, "ancestry_unavailable"
        if not self._baseline_done or _key(fact) in self._known_keys:
            return None, identity, "preexisting_controller_unassigned"
        if not identity:
            return None, None, "process_identity_unknown"
        candidates = [row for row in registrations if isinstance(row, dict)
            and isinstance(row.get("id"), str) and _finite(row.get("started"))
            and row.get("ended") is None and row.get("control_active", 1)
            and row["started"] <= fact["created"] <= self._now()
            and isinstance(row.get("session_token"), str) and row["session_token"].startswith(self.boot + ":")
            and self._registration_identity(row) == identity]
        if len(candidates) != 1:
            return None, identity, "registration_ambiguous" if candidates else "registration_unavailable"
        return candidates[0]["id"], identity, "new_controller_registration"

    def restore_assignments(self, assignments, controllers):
        # An ownership decision is committed separately from the scan cache.
        # Replay it before discovery, including scripts with no solver yet.
        with self._lock:
            self._assigned.update(assignments)
            for seed in controllers:
                bid=seed["batch_id"]
                if bid in self._batches:
                    self._batches[bid].update(pid=seed["pid"],created=seed["created"],
                        batch_kind=seed["batch_kind"],identity=seed["identity"])
            for row in [*self._batches.values(),*self._instances.values()]:
                reg=assignments.get(row["batch_id"])
                if reg:
                    row["registration_id"]=reg
                    if "batch_kind" in row:
                        row.update(state="known",reason="restored_assignment")

    def _controller(self, controllers):
        # Keep a specifically verified inner launcher even inside a long-lived
        # Python/Workbench parent. Unbound nested workers share their outer batch.
        for fact in controllers:
            bid=_identifier("batch",self.boot,*_key(fact))
            if bid in self._assigned or self._batches.get(bid,{}).get("registration_id"):
                return fact
        return controllers[-1]

    def pending_controllers(self, owner, session_token):
        expected=self._registration_identity(dict(owner=owner,session_token=session_token))
        with self._lock:
            return [dict(batch_id=bid,pid=b["pid"],created=b["created"],boot=self.boot,
                         kind=b["batch_kind"],has_instances=b.get("has_instances",False))
                    for bid,b in self._batches.items() if not b.get("registration_id")
                    and b["batch_kind"] in ("python","workbench") and expected and b.get("identity")==expected
                    and b["pid"] in self._facts and _key(self._facts[b["pid"]])==_key(b)]

    def check_assignment(self, bid, owner, token):
        with self._lock:
            batch=self._batches.get(bid)
            if not batch:
                return None
            identity=self._registration_identity(dict(owner=owner,session_token=token))
            if batch.get("identity") and batch["identity"]!=identity:
                raise ValueError("批次属于其他 Windows 登录会话")
            if not batch.get("has_instances"):
                try:
                    fact=self.scanner.current(batch["pid"])
                    valid=(_key(fact)==_key(batch) and _batch_kind(fact)==batch["batch_kind"]
                           and identity and self._identity(fact)==identity and batch.get("identity")==identity)
                except Exception:
                    valid=False
                if not valid:
                    raise ValueError("脚本已退出或身份变化，请重新选择")
            return dict(batch)

    def _batch(self, fact, registrations, complete, kind=None):
        bid = _identifier("batch", self.boot, fact["pid"], fact["created"])
        if bid not in self._batches:
            registration_id, identity, reason = self._assignment(fact, registrations, complete)
            if bid in self._assigned and identity:
                registration_id,reason=self._assigned[bid],"restored_assignment"
            row = {"batch_id": bid, "boot": self.boot, "pid": fact["pid"], "created": fact["created"],
                   "batch_kind": kind or _batch_kind(fact) or "direct-fluent", "registration_id": registration_id,
                   "identity": identity, "state": "known" if registration_id else "unassigned", "reason": reason,
                   "has_instances": False}
            self._batches[bid] = row
            self._put("batch_seen", row, batch_kind=row["batch_kind"], has_instances=False)
        return self._batches[bid]

    def _stream(self, iid, replace=False):
        if replace or iid not in self._streams:
            self._streams[iid] = {"generation": uuid.uuid4().hex, "sequence": 0, "lock": threading.Lock()}
        return self._streams[iid]

    def _state(self, iid, state, reason, *, observed_at=None, source="monitor", stream=None):
        stream = stream or self._stream(iid)
        with stream["lock"]:
            stream["sequence"] += 1
            sequence = stream["sequence"]
            event = {"instance_id": iid, "state": state, "reason": reason, "event": reason,
                "observed_at": self._now() if not _finite(observed_at) else float(observed_at),
                "monotonic_ns": self._mono_ns(), "observer_generation": stream["generation"],
                "sequence": sequence, "source": source}
            self._raw.put(event)
            return event

    def _gap(self, row, reason):
        iid = row["instance_id"]
        if reason != "existing_endpoint_unavailable":
            self._samples.pop(iid, None)
        self._progress_active.discard(iid)
        if self._last_reason.get(iid) == reason:
            return
        self._last_reason[iid] = reason
        self._invalid_since[iid] = self._mono_ns()
        stamp = self._state(iid, "unknown", reason)
        self._put("monitor_gap", row, state="unknown", reason=reason,
                  known_start=self._last_good.get(iid, row["created"]), known_end=self._now(),
                  **{key: stamp[key] for key in ("observer_generation", "sequence", "monotonic_ns")})

    def _arguments(self, fact):
        try:
            if hasattr(self.scanner, "cmdline"):
                return self.scanner.cmdline(fact)
            return fact.get("cmdline", [])
        except Exception:
            return []

    def _path(self, fact, arguments):
        try:
            if hasattr(self.scanner, "server_info_path"):
                return self.scanner.server_info_path(fact, arguments)
        except Exception:
            pass
        return None

    def _validate_endpoint(self, iid, host, port):
        try:
            address = ipaddress.ip_address("127.0.0.1" if host.casefold() == "localhost" else host)
            if type(port) is not int or not 1 <= port <= 65535:
                return False
            if not address.is_loopback and (address.is_unspecified or address.is_multicast
                    or "%" in host or str(address) not in self.scanner.local_addresses()):
                return False
            with self._lock:
                row = self._instances.get(iid)
                if not row or row.get("closed") or not self._trusted.get(iid):
                    return False
                members, expected = set(row["member_keys"]), row.get("identity")
            if not hasattr(self.scanner, "listeners"):
                return False
            matches = set()
            for connection in self.scanner.listeners():
                if connection.status != psutil.CONN_LISTEN or not connection.pid or connection.laddr.port != port:
                    continue
                listener = ipaddress.ip_address(connection.laddr.ip)
                if listener != address and not (listener.is_unspecified and listener.version == address.version):
                    continue
                matches.add(connection.pid)
            if len(matches) == 1:
                pid = matches.pop()
                if hasattr(self.scanner, "current"):
                    fact = self.scanner.current(pid)
                else:
                    fact = self.scanner.scan().get(pid)
                if (fact and _key(fact) in members and _FLUENT.fullmatch(ntpath.basename(fact.get("name", "")))
                        and self._identity(fact) == expected):
                    return True
        except Exception:
            pass
        return False

    def _progress(self, row, members):
        # A single sample, a restart or a changed file cannot establish an interval.
        from portable_console.progress_evidence import MAX_STEP
        iid=row["instance_id"]
        before=self._samples.pop(iid,None)
        try:
            sample=self.scanner.progress_sample(members,row["identity"])
        except Exception:
            sample=None
        now=self.monotonic()
        if sample:
            self._samples[iid]=(now,sample)
        if before and sample:
            then,prev=before
            if sample==prev and 0<=now-then<=MAX_STEP:
                # Keep the last verified instant. A quiet poll adds no time.
                self._samples[iid]=before
                return iid in self._progress_active
            if (0<now-then<=MAX_STEP and prev.identity==sample.identity and
                    prev.size<sample.size<=prev.size+65536 and prev.point[0]==sample.point[0]
                    and sample.point[1]>prev.point[1]):
                self._progress_active.add(iid)
                self._last_reason.pop(iid,None)
                self._state(iid,"running","transcript_progress",source="transcript")
                return True
        return False

    def _ensure_observer(self, row, members):
        iid = row["instance_id"]
        if iid in self._observers:
            if iid in self._observer_unknown and hasattr(self.scanner,"progress_sample"):
                if not self._progress(row,members) and iid in self._progress_active:
                    self._gap(row,"transcript_discontinued")
            return
        if len(self._observers) >= self.max_observers:
            self._gap(row, "observer_capacity_unavailable")
            return
        path = None
        for fact in members:
            arguments = self._arguments(fact)
            if existing_sifile(arguments):
                path = self._path(fact, arguments)
                if path:
                    break
        if not path:
            if hasattr(self.scanner,"progress_sample") and self._progress(row,members):
                return
            self._gap(row, "existing_endpoint_unavailable")
            return
        self._samples.pop(iid,None)
        if iid in self._progress_active:
            self._gap(row,"switching_to_events")
        stream = self._stream(iid)

        def callback(notification):
            try:
                state = notification.get("state")
                if state in _SOLVER_STATES:
                    # Arbitrary exception text, credentials, endpoint paths and
                    # raw server messages never enter the consumer event stream.
                    reason = notification.get("event")
                    if reason not in {"calculations_started", "calculations_resumed", "calculations_paused",
                                      "calculations_ended", "calculation_progress", "fatal_error", "observation_unknown"}:
                        reason = "observation_unknown"
                    if state == "unknown" and notification.get("reason") in _OBSERVATION_REASONS:
                        reason = notification["reason"]
                    self._state(iid, state, reason, observed_at=notification.get("observed_at"), source="observer", stream=stream)
            except Exception:
                pass

        try:
            options = {"clock": self.clock, "endpoint_validator": self._validate_endpoint}
            if self.observer_factory is PassiveEventObserver:
                options["monotonic"] = self.monotonic
            observer = self.observer_factory(iid, path, callback, **options)
            self._observers[iid] = observer
            observer.start()
            self._last_reason.pop(iid, None)
        except Exception:
            observer = self._observers.pop(iid, None)
            if observer is not None:
                self._pending_stops.append(observer)
            self._gap(row, "event_observer_unavailable")

    def _update_instances(self, registrations):
        saved = {key: iid for iid, row in self._instances.items() if not row.get("closed") for key in row["member_keys"]}
        grouped = {}
        for fact in self._facts.values():
            if not _FLUENT.fullmatch(ntpath.basename(fact.get("name", ""))):
                continue
            chain, complete = self._chain(fact)
            known = next((saved[_key(item)] for item in chain if _key(item) in saved), None)
            if known:
                row = self._instances[known]
                grouped.setdefault(known, []).append(fact)
                continue
            fluent_chain = [item for item in chain if _FLUENT.fullmatch(ntpath.basename(item.get("name", "")))]
            # MPI launchers may detach every rank from the Fluent tree. A
            # rank alone cannot identify a session, even under a Python host.
            fluent_chain = [item for item in fluent_chain
                            if not _MPI_WORKER.fullmatch(ntpath.basename(item["name"]))]
            if not fluent_chain:
                continue
            root = fluent_chain[-1]
            controllers = [item for item in chain if _batch_kind(item)]
            if controllers:
                batch = self._batch(self._controller(controllers), registrations, complete)
            else:
                args = self._arguments(root)
                internal = any(re.match(r"^-(?:host|node)(?:=|$)", arg, re.I) for arg in args[1:] if isinstance(arg, str))
                # A broker can outlive the original script. Its child is not
                # evidence of a direct interactive launch by the new operator.
                parent=self._facts.get(root.get("ppid"))
                direct=not root.get("ppid") or (parent and ntpath.basename(parent["name"]).casefold()=="explorer.exe")
                batch = self._batch(root, registrations, complete and not internal and direct)
            identity = self._identity(root)
            conflict = batch.get("identity") is not None and identity != batch["identity"]
            if conflict:
                # Do not attach a differently authenticated child to an owned
                # batch: downstream ledgers may inherit ownership from batch_id.
                batch = self._batch(root, [], False, kind="identity-conflict")
                batch["reason"] = "instance_login_identity_conflict"
            iid = _identifier("instance", self.boot, root["pid"], root["created"])
            if iid not in self._instances:
                row = {"instance_id": iid, "batch_id": batch["batch_id"], "boot": self.boot,
                       "pid": root["pid"], "created": root["created"],
                       "registration_id": None if conflict else batch["registration_id"],
                       "identity": identity, "member_keys": [_key(root)], "closed": False,
                       "state": "unknown", "reason": "instance_login_identity_conflict" if conflict else "awaiting_passive_observation"}
                self._instances[iid] = row
                if not batch.get("has_instances"):
                    batch["has_instances"] = True
                    self._put("batch_seen", batch, batch_kind=batch["batch_kind"], has_instances=True)
                self._put("instance_seen", row)
            grouped.setdefault(iid, []).append(fact)
        for iid, row in self._instances.items():
            if row.get("closed"):
                continue
            members = grouped.get(iid, [])
            expected = row.get("identity")
            if expected is None and members:
                expected = row["identity"] = self._identity(members[0])
            verified = [fact for fact in members if expected and self._identity(fact) == expected]
            row["member_keys"] = list(set(row["member_keys"]) | {_key(fact) for fact in verified})
            self._trusted[iid] = bool(verified) and len(verified) == len(members)
            if members and not self._trusted[iid]:
                self._gap(row, "instance_identity_unknown")
                continue
            if not members:
                states = []
                for pid, created in row["member_keys"]:
                    try:
                        states.append(self.scanner.state(pid, created))
                    except Exception:
                        states.append("unknown")
                if states and all(state == "gone" for state in states):
                    self._samples.pop(iid,None)
                    self._progress_active.discard(iid)
                    self._observer_unknown.discard(iid)
                    row.update(closed=True, state="stopped", reason="process_exit")
                    self._put("instance_seen", row, closed=True)
                    self._state(iid, "stopped", "process_exit")
                    observer = self._observers.pop(iid, None)
                    if observer:
                        self._pending_stops.append(observer)
                else:
                    self._gap(row, "instance_process_visibility_unknown")
                continue
            self._ensure_observer(row, verified)

    def _consume_raw(self):
        while not self._raw.empty():
            event = self._raw.get()
            iid = event["instance_id"]
            row = self._instances.get(iid)
            stream = self._streams.get(iid)
            if not row or not stream or event["observer_generation"] != stream["generation"]:
                continue
            if row.get("closed") and event["reason"] != "process_exit":
                continue
            if event["source"] in ("observer","transcript") and event["state"] != "unknown":
                if not self._trusted.get(iid) or event["monotonic_ns"] < self._invalid_since.get(iid, -1):
                    continue
            if event["source"]=="observer":
                if event["state"]=="unknown":
                    self._observer_unknown.add(iid)
                else:
                    self._observer_unknown.discard(iid)
                self._samples.pop(iid,None)
                self._progress_active.discard(iid)
            if event["source"]=="transcript" and iid not in self._progress_active:
                # The observer may have resumed during the file read.
                continue
            switched=(row.get("reason")=="transcript_progress" and event["source"]=="observer")
            row["state"], row["reason"] = event["state"], event["reason"]
            if event["source"] in ("observer","transcript") and event["state"] == "running":
                self._last_good[iid] = event["observed_at"]
            self._put("solver_state", row, evidence_changed=switched, **{key: event[key] for key in
                ("state", "reason", "event", "observed_at", "monotonic_ns", "sequence", "observer_generation")})

    def drain_events(self):
        try:
            with self._lock:
                self._consume_raw()
                result, self._out = self._out, []
            if self.on_event:
                for event in result:
                    try:
                        self.on_event(event)
                    except Exception:
                        self.last_error = "consumer_unavailable"
            return result
        except Exception:
            return []

    def tick(self, registration=None):
        """A failed discovery pass produces an unknown gap, never an exception."""
        stops = []
        try:
            with self._lock:
                if self._closed:
                    return []
                now = self.monotonic()
                if now - self._last_poll < self.poll_interval:
                    return self.drain_events()
                self._last_poll = now
                # Establish the latest stream state before considering a log sample.
                self._consume_raw()
                self._pending_stops = stops
                registrations = [registration] if isinstance(registration, dict) else list(registration or [])
                facts = self.scanner.scan()
                self._facts = {row["pid"]: dict(row) for row in facts.values() if _valid_fact(row)}
                self.last_error = None
                for fact in self._facts.values():
                    if _batch_kind(fact):
                        chain, complete = self._chain(fact)
                        controllers = [item for item in chain if _batch_kind(item)]
                        self._batch(self._controller(controllers), registrations, complete)
                self._update_instances(registrations)
                self._known_keys.update(_key(fact) for fact in self._facts.values()
                    if _batch_kind(fact) or _FLUENT.fullmatch(ntpath.basename(fact.get("name", ""))))
                self._baseline_done = True
        except Exception:
            self.last_error = "process_scan_unavailable"
            with self._lock:
                for row in self._instances.values():
                    if not row.get("closed"):
                        self._trusted[row["instance_id"]] = False
                        self._gap(row, "process_scan_unavailable")
        # stop/join must never hold the lock used by endpoint validators.
        for observer in stops:
            try:
                observer.stop(timeout=.2)
            except TypeError:
                try:
                    observer.stop()
                except Exception:
                    pass
            except Exception:
                pass
        return self.drain_events()

    def confirm_batch(self, batch_id, assignment):
        """Explicit caller-confirmed assignment; an established owner is immutable."""
        try:
            registration_id = assignment.get("id") or assignment.get("registration_id")
            with self._lock:
                row = self._batches.get(batch_id)
                if not row or not isinstance(registration_id, str):
                    return []
                if row.get("registration_id") not in (None, registration_id):
                    return []
                row.update(registration_id=registration_id, state="known", reason="human_confirmed_batch")
                self._assigned[batch_id]=registration_id
                self._put("batch_seen", row, batch_kind=row["batch_kind"])
                for instance in self._instances.values():
                    if instance["batch_id"] == batch_id and instance.get("registration_id") in (None, registration_id):
                        instance.update(registration_id=registration_id)
                        self._put("instance_seen", instance)
            return self.drain_events()
        except Exception:
            return []

    def snapshot_state(self):
        with self._lock:
            return copy.deepcopy({"schema_version": 1, "boot": self.boot,
                                  "batches": list(self._batches.values()), "instances": list(self._instances.values())})

    def close(self):
        with self._lock:
            self._closed = True
            observers, self._observers = list(self._observers.values()), {}
        for observer in observers:
            try:
                observer.stop(timeout=.2)
            except TypeError:
                try:
                    observer.stop()
                except Exception:
                    pass
            except Exception:
                pass
