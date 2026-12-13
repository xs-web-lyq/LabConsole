"""Auxiliary Fluent session labels; never a second usage ledger or controller.

Only verified launch/root/server identities establish a task. Public snapshots
contain a deliberately small allowlist and reference the registration's existing
intervals. Multiple sessions under one registration therefore share those spans.
"""
from __future__ import annotations

import json
import logging
import ntpath
from pathlib import Path
import re
import time
import uuid

import psutil

from local_usage.store import field


_STATES = {"starting", "loading", "ready", "running", "paused", "stopped", "unknown"}
_REASONS = {"awaiting_observation", "service_recovery", "process_exit", "server_exit",
            "server_identity_unknown", "calculations_started", "calculations_resumed",
            "calculations_paused", "calculations_ended", "calculation_progress",
            "fatal_error", "observation_unknown", "launch_pending"}


def fluent_launch(target, arguments):
    """An interactive/local Fluent root may be labelled; nodes never prompt."""
    return (ntpath.basename(target).casefold() == "fluent.exe"
            and isinstance(arguments, list) and bool(arguments)
            and all(isinstance(a, str) and "\0" not in a for a in arguments)
            and not any(re.match(r"^-(?:host|node)(?:=|$)", a, re.I) for a in arguments[1:]))


def local_cores(target, arguments):
    """Read -tN/-t N from a verified local process, never a student core field.

    Remote/hostfile/scheduler launches and conflicting/malformed options are
    intentionally unknown. An unspecified Fluent default is not guessed.
    """
    if not fluent_launch(target, arguments):
        return None
    args = arguments[1:]
    if any(re.match(r"^-(?:cnf|ssh|rsh|scheduler|machine|hosts?file)(?:=|$)", a, re.I) for a in args):
        return None
    values = []
    for index, argument in enumerate(args):
        if argument == "-t":
            value = args[index + 1] if index + 1 < len(args) else ""
        elif argument.startswith("-t"):
            value = argument[2:]
        else:
            continue
        if not re.fullmatch(r"[1-9][0-9]{0,5}", value):
            return None
        values.append(int(value))
    # Keep the public protocol valid even for a failed/invalid launch request.
    return values[0] if len(values) == 1 and values[0] <= 4096 else None


class TaskDetails:
    def __init__(self, store, clock, *, core_probe=None):
        self.store, self.clock = store, clock
        self.core_probe = core_probe
        self._last_core_sample = float("-inf")
        with store.connect() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS task_metadata(
                    id TEXT PRIMARY KEY,entry_id TEXT NOT NULL,title TEXT,cores INTEGER,
                    started REAL NOT NULL,last_seen REAL NOT NULL,published INTEGER NOT NULL DEFAULT 0);
                CREATE TABLE IF NOT EXISTS task_grants(grant_id TEXT PRIMARY KEY,task_id TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS task_sessions(session_id TEXT PRIMARY KEY,task_id TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS task_anchors(
                    pid INTEGER NOT NULL,created REAL NOT NULL,task_id TEXT NOT NULL,
                    PRIMARY KEY(pid,created));
            """)
            if "published" not in {r[1] for r in db.execute("PRAGMA table_info(task_metadata)")}:
                db.execute("ALTER TABLE task_metadata ADD COLUMN published INTEGER NOT NULL DEFAULT 0")

    @staticmethod
    def title(value):
        if value is None:
            return None
        return field(value, "算例名称", 160, False) or None

    def parent_task(self, client_pid, entry_id):
        """Exact live PID+creation ancestry, scoped to immutable registration."""
        if not client_pid or not entry_id:
            return None
        try:
            caller = psutil.Process(client_pid)
            chain = [caller, *caller.parents()[:12]]
            with self.store.connect() as db:
                for process in chain:
                    match = db.execute("""SELECT m.* FROM task_anchors a JOIN task_metadata m
                        ON m.id=a.task_id WHERE a.pid=? AND a.created=? AND m.entry_id=?""",
                        (process.pid, process.create_time(), entry_id)).fetchone()
                    if match:
                        return dict(match)
                    # The event listener may have just established the server
                    # identity, before the next auxiliary synchronization tick.
                    match = db.execute("""SELECT m.* FROM usage_sessions s JOIN task_sessions t
                        ON t.session_id=s.id JOIN task_metadata m ON m.id=t.task_id
                        WHERE s.server_pid=? AND s.server_created=? AND m.entry_id=?""",
                        (process.pid, process.create_time(), entry_id)).fetchone()
                    if match:
                        return dict(match)
        except psutil.Error:
            pass
        return None

    def context(self, target, arguments, client_pid, entry_id):
        inherited = self.parent_task(client_pid, entry_id)
        return {"needs_title": bool(not inherited and fluent_launch(target, arguments)),
                "title": inherited["title"] if inherited else None,
                "task_id": inherited["id"] if inherited else None}

    def prepare_grant(self, grant_id, target, arguments, client_pid, entry_id, title=None):
        inherited = self.parent_task(client_pid, entry_id)
        if not inherited and not fluent_launch(target, arguments):
            return
        with self.store.connect() as db:
            task_id = inherited["id"] if inherited else uuid.uuid4().hex
            if not inherited:
                now = self.clock()
                db.execute("INSERT INTO task_metadata(id,entry_id,title,cores,started,last_seen) VALUES(?,?,?,NULL,?,?)",
                           (task_id, entry_id, self.title(title), now, now))
            db.execute("INSERT INTO task_grants VALUES(?,?)", (grant_id, task_id))

    def attach(self, grant_id, entry_id, process, target, now):
        """Called only after the original launch/Windows ownership checks pass."""
        with self.store.connect() as db:
            mapped = db.execute("SELECT task_id FROM task_grants WHERE grant_id=?", (grant_id,)).fetchone()
            if not mapped:
                # Compatibility: old clients may not have sent any arguments.
                if ntpath.basename(target).casefold() != "fluent.exe":
                    return
                arguments = process.cmdline()
                if not fluent_launch(target, arguments):
                    return
                task_id = uuid.uuid4().hex
                db.execute("INSERT INTO task_metadata(id,entry_id,title,cores,started,last_seen) VALUES(?,?,NULL,NULL,?,?)",
                           (task_id, entry_id, now, now))
                db.execute("INSERT INTO task_grants VALUES(?,?)", (grant_id, task_id))
            else:
                task_id = mapped["task_id"]
            pid, created = process.pid, process.create_time()
            old = db.execute("SELECT task_id FROM task_anchors WHERE pid=? AND created=?", (pid, created)).fetchone()
            if old and old["task_id"] != task_id:
                task_id = self._merge(db, old["task_id"], task_id)
            db.execute("INSERT OR IGNORE INTO task_anchors VALUES(?,?,?)", (pid, created, task_id))
            cores = local_cores(target, process.cmdline())
            db.execute("""UPDATE task_metadata SET cores=COALESCE(cores,?),
                started=CASE WHEN published=0 THEN (SELECT MIN(created) FROM task_anchors WHERE task_id=?) ELSE started END,
                last_seen=MAX(last_seen,?) WHERE id=?""", (cores, task_id, now, task_id))
            if db.execute("SELECT 1 FROM usage_sessions WHERE id=?", (grant_id,)).fetchone():
                db.execute("INSERT OR REPLACE INTO task_sessions VALUES(?,?)", (grant_id, task_id))

    @staticmethod
    def _merge(db, first, second):
        if first == second:
            return first
        rows = [dict(r) for r in db.execute("SELECT * FROM task_metadata WHERE id IN (?,?) ORDER BY published DESC,started,id", (first, second))]
        if len(rows) != 2 or rows[0]["entry_id"] != rows[1]["entry_id"]:
            raise ValueError("不同登记的任务不能合并")
        keep, discard = rows
        if keep["published"] and discard["published"]:
            # A complete public snapshot cannot withdraw an already published
            # identity. Do not silently rewrite history if later contradictory
            # ancestry attempts to join two individually confirmed sessions.
            raise ValueError("已发布的不同任务身份不能合并")
        # Both IDs designate one verified process/session. Preserve the first
        # user label; a later explicit rename may update it without ownership.
        db.execute("UPDATE task_metadata SET title=COALESCE(title,?),cores=COALESCE(cores,?),last_seen=MAX(last_seen,?) WHERE id=?",
                   (discard["title"], discard["cores"], discard["last_seen"], keep["id"]))
        for table in ("task_grants", "task_sessions", "task_anchors"):
            db.execute(f"UPDATE {table} SET task_id=? WHERE task_id=?", (keep["id"], discard["id"]))
        db.execute("DELETE FROM task_metadata WHERE id=?", (discard["id"],))
        return keep["id"]

    def sync(self, facts=None):
        """Backfill history and merge duplicate grants by verified identities.

        This writes only auxiliary metadata. It never changes entries, their
        intervals, authorization, process groups, or observer state.
        """
        with self.store.connect() as db:
            sessions = [dict(r) for r in db.execute("SELECT * FROM usage_sessions ORDER BY root_created,id")]
            for session in sessions:
                mapped = db.execute("SELECT task_id FROM task_sessions WHERE session_id=?", (session["id"],)).fetchone()
                task_id = mapped[0] if mapped else None
                identities = [(session["root_pid"], session["root_created"])]
                if session.get("server_pid") is not None and session.get("server_created") is not None:
                    identities.append((session["server_pid"], session["server_created"]))
                for identity in identities:
                    existing = db.execute("""SELECT a.task_id FROM task_anchors a JOIN task_metadata m
                        ON m.id=a.task_id WHERE a.pid=? AND a.created=? AND m.entry_id=?""",
                        (*identity, session["entry_id"])).fetchone()
                    if existing:
                        task_id = self._merge(db, task_id, existing[0]) if task_id else existing[0]
                if not task_id:
                    task_id = uuid.uuid4().hex
                    db.execute("INSERT INTO task_metadata(id,entry_id,title,cores,started,last_seen) VALUES(?,?,NULL,NULL,?,?)",
                               (task_id, session["entry_id"], session["root_created"], session["observed_at"]))
                db.execute("INSERT OR REPLACE INTO task_sessions VALUES(?,?)", (session["id"], task_id))
                for identity in identities:
                    db.execute("INSERT OR IGNORE INTO task_anchors VALUES(?,?,?)", (*identity, task_id))
                db.execute("UPDATE task_metadata SET last_seen=MAX(last_seen,?) WHERE id=?", (session["observed_at"], task_id))
            if facts:
                # Parent PID alone is insufficient. A currently observed parent
                # must match an exact saved identity and predate the child.
                anchors = {(r["pid"], r["created"]): r["task_id"] for r in db.execute("SELECT * FROM task_anchors")}
                entries = {r["id"]: r["entry_id"] for r in db.execute("SELECT id,entry_id FROM task_metadata")}
                ownership = {(r["pid"], r["created"]): r["entry_id"] for r in db.execute("SELECT pid,created,entry_id FROM entry_processes")}
                for _ in range(12):
                    added = False
                    for fact in facts.values():
                        parent = facts.get(fact.get("ppid"))
                        if not parent or parent["created"] > fact["created"]:
                            continue
                        anchor = anchors.get((parent["pid"], parent["created"]))
                        if not anchor:
                            continue
                        identity = (fact["pid"], fact["created"])
                        if ownership.get(identity) == entries.get(anchor):
                            existing = anchors.get(identity)
                            if not existing:
                                db.execute("INSERT INTO task_anchors VALUES(?,?,?)", (*identity, anchor))
                                anchors[identity] = anchor
                                added = True
                            elif existing != anchor:
                                merged = self._merge(db, existing, anchor)
                                anchors = {identity: merged if task_id in (existing, anchor) else task_id
                                           for identity, task_id in anchors.items()}
                                entries[merged] = ownership[identity]
                                added = True
                    if not added:
                        break
            db.execute("""UPDATE task_metadata SET
                started=CASE WHEN published=0 THEN COALESCE((SELECT MIN(created) FROM task_anchors WHERE task_id=task_metadata.id),started) ELSE started END,
                last_seen=MAX(last_seen,COALESCE((
                SELECT MAX(p.last_seen) FROM task_anchors a JOIN entry_processes p
                ON p.pid=a.pid AND p.created=a.created WHERE a.task_id=task_metadata.id),last_seen))""")
        try:
            self.backfill_cores()
        except Exception:
            logging.exception("辅助核数补采失败；原登记计时与会话身份保持不变")

    def backfill_cores(self, *, probe=None, force=False):
        """Fill only unknown labels using verified bound process arguments.

        The separate pure planner is shared with the one-off review tool. This
        hook neither advances observation times nor changes registration usage.
        """
        now = time.monotonic()
        if not force and now - self._last_core_sample < 10:
            return []
        self._last_core_sample = now
        from portable_console.task_core_sampling import collect_core_backfill
        selected_probe = probe if probe is not None else self.core_probe
        with self.store.connect() as db:
            plans = collect_core_backfill(db, **({"probe": selected_probe} if selected_probe is not None else {}))
            for plan in plans:
                if plan["cores"] is not None:
                    db.execute("UPDATE task_metadata SET cores=? WHERE id=? AND entry_id=? AND cores IS NULL",
                               (plan["cores"], plan["task_id"], plan["registration_id"]))
        return plans

    def rename(self, task_id, title, owner, token):
        title = self.title(title)
        with self.store.connect() as db:
            task = db.execute("""SELECT m.id FROM task_metadata m JOIN entries e ON e.id=m.entry_id
                WHERE m.id=? AND e.owner=? COLLATE NOCASE AND e.session_token=?
                AND e.control_active=1 AND e.ended IS NULL""", (task_id, owner, token)).fetchone()
            if not task:
                raise ValueError("只能修改当前 Windows 登录会话原使用人的任务名称")
            db.execute("UPDATE task_metadata SET title=? WHERE id=?", (title, task_id))
        return {"id": task_id, "title": title}

    def listing(self, owner, token):
        tasks = self.snapshot()["tasks"]
        with self.store.connect() as db:
            editable = {r[0] for r in db.execute("""SELECT id FROM entries WHERE owner=? COLLATE NOCASE
                AND session_token=? AND control_active=1 AND ended IS NULL""", (owner, token))}
        return [{**task, "editable": task["registration_id"] in editable} for task in tasks]

    def snapshot(self, *, public=False):
        with self.store.connect() as db:
            tasks = []
            for metadata in db.execute("SELECT * FROM task_metadata ORDER BY started DESC,id").fetchall():
                row = dict(metadata)
                sessions = [dict(r) for r in db.execute("""SELECT s.* FROM usage_sessions s JOIN task_sessions t
                    ON s.id=t.session_id WHERE t.task_id=?""", (row["id"],))]
                pending = db.execute("""SELECT 1 FROM launch_grants g JOIN task_grants t ON g.grant_id=t.grant_id
                    WHERE t.task_id=? AND g.used=0 AND g.expires>=?""", (row["id"], self.clock())).fetchone()
                anchors = [dict(r) for r in db.execute("""SELECT p.ended FROM task_anchors a JOIN entry_processes p
                    ON a.pid=p.pid AND a.created=p.created WHERE a.task_id=?""", (row["id"],))]
                attached = bool(anchors)
                if not sessions and not pending and not attached:
                    continue
                confirmed_server = any(s.get("server_pid") is not None and s.get("server_created") is not None for s in sessions)
                failed_closed = (bool(anchors) and not pending and
                                 all(a["ended"] is not None for a in anchors) and
                                 all(s["closed"] for s in sessions))
                if public and not row["published"] and not confirmed_server and not failed_closed:
                    # A startup wrapper and a later Fluent root may ultimately
                    # resolve to one Cortex. Defer their first public identity
                    # until that exact server is known (or startup fully exits).
                    continue
                registration = db.execute("SELECT * FROM entries WHERE id=?", (row["entry_id"],)).fetchone()
                if not registration:
                    continue
                live = [s for s in sessions if not s["closed"]]
                relevant = live or sessions
                latest = max(relevant, key=lambda s: s["observed_at"]) if relevant else None
                state = latest["state"] if latest else ("starting" if pending else "unknown")
                if sessions and not live:
                    state = "stopped"
                end = max(s["observed_at"] for s in sessions) if sessions and not live else None
                if not sessions and anchors and all(a["ended"] is not None for a in anchors):
                    state, end = "stopped", max(a["ended"] for a in anchors)
                reason = latest["event"] if latest else "launch_pending" if pending else "observation_unknown"
                if not sessions and end is not None:
                    reason = "process_exit"
                spans = [{key: r[key] for key in ("started", "ended", "last_seen")}
                         for r in db.execute("SELECT * FROM entry_intervals WHERE entry_id=? ORDER BY started,id", (row["entry_id"],))]
                tasks.append({"id": row["id"], "registration_id": row["entry_id"],
                    "student_id": registration["student_id"], "student": registration["student"],
                    "title": row["title"], "cores": row["cores"],
                    "state": state if state in _STATES else "unknown", "started": row["started"],
                    "ended": end,
                    "last_seen": min(row["last_seen"], end) if end is not None else row["last_seen"],
                    "reason": reason if reason in _REASONS else "observation_unknown",
                    "timing_kind": "registration-usage", "registration_intervals": spans})
        return {"schema_version": 2, "kind": "fluent-session-details", "mode": "managed",
                "source_id": self.store.meta["device_id"], "observed_at": self.clock(), "tasks": tasks}

    def export(self, folder):
        self.sync()
        payload = self.snapshot(public=True)
        serialized = json.dumps(payload, ensure_ascii=False)
        with self.store.connect() as db:
            # The entire public snapshot is prepared successfully before its
            # identities are reserved. A later file-write failure conservatively
            # keeps the reservation, so retrying never changes the identity.
            db.executemany("UPDATE task_metadata SET published=1 WHERE id=?",
                           [(task["id"],) for task in payload["tasks"]])
        temporary = Path(folder) / "task-snapshot.tmp"
        temporary.write_text(serialized, encoding="utf-8")
        temporary.replace(Path(folder) / "task-snapshot.json")
