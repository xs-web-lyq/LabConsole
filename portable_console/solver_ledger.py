"""Local, versioned solver evidence. No process, launcher or network operations."""
from __future__ import annotations

import hashlib
import json
import math
from pathlib import Path
import re
import threading
import time
import uuid
from datetime import datetime, timedelta

from local_usage.store import TZ, csv_text, field, month_bounds, union_seconds

BASIS = "solver-running-v1"
CAPABILITIES = ["solver_usage_v1", "archive_registration", "solver_confirmation"]


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)


def finite(value, label="时间"):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValueError(label + "无效")
    return float(value)


def period_bounds(period, month=None, week_ending=None, now=None):
    now = time.time() if now is None else now
    if period == "month":
        month = month or datetime.fromtimestamp(now, TZ).strftime("%Y-%m")
        begin, end = month_bounds(month)
        return month, begin, end
    if period != "week":
        raise ValueError("统计期间必须是 week 或 month")
    if week_ending is None:
        today = datetime.fromtimestamp(now, TZ)
        week_ending = (today + timedelta(days=(4-today.weekday()) % 7)).strftime("%Y-%m-%d")
    try:
        friday = datetime.strptime(week_ending, "%Y-%m-%d").replace(tzinfo=TZ)
        if friday.weekday() != 4 or friday.strftime("%Y-%m-%d") != week_ending:
            raise ValueError
    except (ValueError, TypeError):
        raise ValueError("周报截止日期必须是 YYYY-MM-DD 格式的周五") from None
    return week_ending, (friday-timedelta(days=6)).timestamp(), (friday+timedelta(days=1)).timestamp()


class SolverLedger:
    def __init__(self, store, boot, clock=time.time):
        self.store, self.boot, self.clock = store, str(boot), clock
        self.lock = threading.RLock()
        with self.store.connect() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS solver_meta(key TEXT PRIMARY KEY,value TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS solver_registrations(
                    registration_id TEXT PRIMARY KEY,archived_at REAL,legacy INTEGER NOT NULL DEFAULT 0);
                CREATE TABLE IF NOT EXISTS solver_batches(
                    batch_id TEXT PRIMARY KEY,registration_id TEXT,boot TEXT NOT NULL,
                    started REAL NOT NULL,last_seen REAL NOT NULL,state TEXT NOT NULL,reason TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS solver_instances(
                    instance_id TEXT PRIMARY KEY,batch_id TEXT NOT NULL,pid INTEGER,created REAL,
                    state TEXT NOT NULL,last_seen REAL NOT NULL,generation TEXT,sequence INTEGER NOT NULL DEFAULT 0,
                    monotonic_ns INTEGER,closed INTEGER NOT NULL DEFAULT 0);
                CREATE INDEX IF NOT EXISTS solver_instances_batch ON solver_instances(batch_id,closed);
                CREATE TABLE IF NOT EXISTS solver_generations(
                    instance_id TEXT NOT NULL,generation TEXT NOT NULL,PRIMARY KEY(instance_id,generation));
                CREATE TABLE IF NOT EXISTS solver_intervals(
                    interval_id TEXT PRIMARY KEY,registration_id TEXT,batch_id TEXT NOT NULL,instance_id TEXT,
                    started REAL NOT NULL,ended REAL,confirmed_until REAL NOT NULL,evidence TEXT NOT NULL,
                    confirmation_id TEXT);
                CREATE UNIQUE INDEX IF NOT EXISTS solver_open_instance
                    ON solver_intervals(instance_id) WHERE ended IS NULL AND evidence='observed';
                CREATE TABLE IF NOT EXISTS solver_gaps(
                    gap_id TEXT PRIMARY KEY,batch_id TEXT NOT NULL,instance_id TEXT,
                    started REAL NOT NULL,ended REAL,reason TEXT NOT NULL);
                CREATE UNIQUE INDEX IF NOT EXISTS solver_open_gap ON solver_gaps(instance_id) WHERE ended IS NULL;
                CREATE TABLE IF NOT EXISTS solver_requests(
                    request_id TEXT PRIMARY KEY,action TEXT NOT NULL,fingerprint TEXT NOT NULL,result TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS solver_assignments(
                    batch_id TEXT PRIMARY KEY, registration_id TEXT NOT NULL, boot TEXT NOT NULL,
                    actor TEXT NOT NULL, decided_at REAL NOT NULL, reason TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS solver_confirmations(
                    confirmation_id TEXT PRIMARY KEY,batch_id TEXT NOT NULL,registration_id TEXT NOT NULL,
                    started REAL NOT NULL,ended REAL NOT NULL,actor TEXT NOT NULL,confirmed_at REAL NOT NULL,note TEXT NOT NULL);
            """)
            db.execute("BEGIN IMMEDIATE")
            if "clock_reference" not in {r[1] for r in db.execute("PRAGMA table_info(solver_instances)")}:
                db.execute("ALTER TABLE solver_instances ADD COLUMN clock_reference REAL")
            gap_columns={r[1] for r in db.execute("PRAGMA table_info(solver_gaps)")}
            if "review_required" not in gap_columns:
                db.execute("ALTER TABLE solver_gaps ADD COLUMN review_required INTEGER NOT NULL DEFAULT 0")
            if "resolved_by" not in gap_columns:
                db.execute("ALTER TABLE solver_gaps ADD COLUMN resolved_by TEXT")
            if not db.execute("SELECT 1 FROM solver_meta WHERE key='effective_from'").fetchone():
                now = finite(self.clock())
                db.execute("INSERT INTO solver_meta VALUES('effective_from',?)", (str(now),))
                db.execute("INSERT INTO solver_meta VALUES('revision','0')")
                # Freeze only the legacy accounting projection. Do not touch any
                # process, Job, launch assistant or existing solver session.
                for row in db.execute("SELECT * FROM entries").fetchall():
                    db.execute("INSERT OR IGNORE INTO solver_registrations VALUES(?,NULL,1)", (row["id"],))
                    if row["ended"] is None:
                        cutoff = max(row["started"], min(now, row["last_seen"] or row["started"])) if row["tracked"] else row["started"]
                        db.execute("UPDATE entry_intervals SET ended=MAX(started,MIN(last_seen,?)) WHERE entry_id=? AND ended IS NULL", (cutoff,row["id"]))
                        db.execute("UPDATE entries SET control_active=0,last_seen=?,ended=CASE WHEN tracked=0 THEN ? ELSE ended END WHERE id=?", (cutoff,cutoff,row["id"]))
                        frozen = dict(db.execute("SELECT * FROM entries WHERE id=?", (row["id"],)).fetchone())
                        frozen["note"] = "旧跟踪登记冻结至最后一次观测" if row["tracked"] else "旧手工登记无结束证据，时长待核实，暂计零"
                        self.store.audit(db, frozen, "migration", now, dict(row))
                self._bump(db)
            else:
                now=finite(self.clock())
                recovered=False
                for source in db.execute("SELECT i.*,b.boot FROM solver_instances i JOIN solver_batches b ON b.batch_id=i.batch_id WHERE i.closed=0").fetchall():
                    self._close_interval(db,source["instance_id"])
                    self._gap(db,source["batch_id"],source["instance_id"],source["last_seen"],"monitor_restarted")
                    other_boot=source["boot"]!=self.boot
                    db.execute("UPDATE solver_instances SET state='unknown',closed=? WHERE instance_id=?",(int(other_boot),source["instance_id"]))
                    db.execute("UPDATE solver_batches SET state='unknown',reason='monitor_restarted' WHERE batch_id=?",(source["batch_id"],))
                    if other_boot:
                        db.execute("UPDATE solver_gaps SET ended=MAX(started,?) WHERE instance_id=? AND ended IS NULL",(now,source["instance_id"]))
                    recovered=True
                if recovered:
                    self._bump(db)
            self.effective_from = float(db.execute("SELECT value FROM solver_meta WHERE key='effective_from'").fetchone()[0])

    @staticmethod
    def _bump(db):
        db.execute("UPDATE solver_meta SET value=CAST(value AS INTEGER)+1 WHERE key='revision'")

    @staticmethod
    def _revision(db):
        return int(db.execute("SELECT value FROM solver_meta WHERE key='revision'").fetchone()[0])

    @staticmethod
    def _request(db, request_id, action, payload):
        if not isinstance(request_id,str) or not re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}",request_id):
            raise ValueError("缺少有效的操作请求编号，请重试")
        fingerprint = hashlib.sha256(canonical(payload).encode()).hexdigest()
        prior = db.execute("SELECT * FROM solver_requests WHERE request_id=?", (request_id,)).fetchone()
        if prior:
            if prior["action"] != action or prior["fingerprint"] != fingerprint:
                raise ValueError("请求编号已用于不同操作")
            return fingerprint, json.loads(prior["result"])
        return fingerprint, None

    @staticmethod
    def _save_request(db, request_id, action, fingerprint, result):
        db.execute("INSERT INTO solver_requests VALUES(?,?,?,?)", (request_id,action,fingerprint,canonical(result)))

    def start(self, owner, token, student_id, student):
        owner = field(owner,"Windows账号",256)
        student_id = field(student_id,"学号或唯一编号",40).upper()
        student = field(student,"姓名",60)
        now = finite(self.clock())
        with self.lock, self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute("SELECT 1 FROM entries WHERE owner=? COLLATE NOCASE AND control_active=1 AND ended IS NULL", (owner,)).fetchone():
                raise ValueError("本账号已有当前登记，请先结束并归档；原计算不会停止")
            prior = db.execute("SELECT student FROM entries WHERE student_id=? LIMIT 1", (student_id,)).fetchone()
            if prior and prior[0] != student:
                raise ValueError("该编号已有其他姓名，请核对")
            row = dict(id=str(uuid.uuid4()), student_id=student_id, student=student, owner=owner,
                       purpose="", started=now, ended=None, note="仅统计可靠确认的求解运行时间", session_token=token,
                       tracked=1, control_active=1, last_seen=now)
            try:
                db.execute("INSERT INTO entries(id,student_id,student,owner,purpose,started,ended,note,session_token,tracked,control_active,last_seen) VALUES(:id,:student_id,:student,:owner,:purpose,:started,:ended,:note,:session_token,:tracked,:control_active,:last_seen)",row)
            except Exception as error:
                import sqlite3
                if isinstance(error,sqlite3.IntegrityError):
                    raise ValueError("该人员仍有当前登记，请先归档原操作登记") from None
                raise
            # Deliberately no legacy preparation interval.
            db.execute("INSERT INTO solver_registrations VALUES(?,NULL,0)", (row["id"],))
            self.store.audit(db,row,owner,now)
            self._bump(db)
            return row

    def controls(self):
        with self.store.connect() as db:
            return [dict(row) for row in db.execute("SELECT e.* FROM entries e JOIN solver_registrations r ON r.registration_id=e.id WHERE r.legacy=0 AND r.archived_at IS NULL AND e.control_active=1 AND e.ended IS NULL")]

    def archive(self, entry_id, owner, request_id):
        with self.lock, self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            fingerprint, prior = self._request(db,request_id,"archive",dict(id=entry_id,owner=owner.casefold()))
            if prior is not None:
                return prior
            raw = db.execute("SELECT e.*,r.archived_at,r.legacy FROM entries e JOIN solver_registrations r ON r.registration_id=e.id WHERE e.id=?",(entry_id,)).fetchone()
            if not raw or raw["owner"].casefold() != owner.casefold():
                raise ValueError("只能归档当前 Windows 账号的登记")
            row, now = dict(raw), finite(self.clock())
            archived_at = row["archived_at"] if row["archived_at"] is not None else max(now,row["started"])
            db.execute("UPDATE solver_registrations SET archived_at=? WHERE registration_id=?",(archived_at,entry_id))
            # ended is the end of the operator declaration, not a solver stop.
            db.execute("UPDATE entries SET control_active=0,ended=COALESCE(ended,?),note=? WHERE id=?",(archived_at,"已归档；原批次独立求解计时，不停止计算",entry_id))
            continued = bool(db.execute("SELECT 1 FROM solver_batches b JOIN solver_instances i ON i.batch_id=b.batch_id WHERE b.registration_id=? AND i.closed=0",(entry_id,)).fetchone())
            result = dict(entry={**row,"archived":True,"archived_at":archived_at,"control_active":0,"ended":row["ended"] or archived_at,"note":"已归档；原计算不受影响"},continued=continued,stopped=0)
            result["entry"].pop("session_token",None)
            self.store.audit(db,result["entry"],owner,now,row)
            self._bump(db)
            self._save_request(db,request_id,"archive",fingerprint,result)
            return result

    @staticmethod
    def _close_interval(db, instance_id, at=None):
        if at is None:
            db.execute("UPDATE solver_intervals SET ended=confirmed_until WHERE instance_id=? AND ended IS NULL AND evidence='observed'",(instance_id,))
        else:
            db.execute("UPDATE solver_intervals SET ended=MAX(started,?),confirmed_until=MAX(started,?) WHERE instance_id=? AND ended IS NULL AND evidence='observed'",(at,at,instance_id))

    @staticmethod
    def _gap(db, batch_id, instance_id, at, reason):
        db.execute("INSERT OR IGNORE INTO solver_gaps(gap_id,batch_id,instance_id,started,ended,reason) VALUES(?,?,?,?,NULL,?)",(uuid.uuid4().hex,batch_id,instance_id,at,reason))

    def consume(self, event):
        """Apply ordered per-instance evidence; never infer elapsed from liveness."""
        if not isinstance(event,dict):
            return False
        kind = event.get("kind")
        if kind == "batch_seen":
            # Python/WB candidates are not calculations until Fluent exists.
            return False
        batch_id, instance_id = event.get("batch_id"), event.get("instance_id")
        if not isinstance(batch_id,str) or not batch_id or len(batch_id)>200:
            return False
        now = finite(self.clock())
        try:
            at = finite(event.get("observed_at",now))
        except ValueError:
            return False
        if at > now+5:
            return False
        at = max(at,self.effective_from)
        with self.lock, self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            registration_id = event.get("registration_id")
            if registration_id and not db.execute("SELECT 1 FROM entries WHERE id=?",(registration_id,)).fetchone():
                registration_id = None
            batch = db.execute("SELECT * FROM solver_batches WHERE batch_id=?",(batch_id,)).fetchone()
            if not batch:
                saved=db.execute("SELECT registration_id FROM solver_assignments WHERE batch_id=? AND boot=?",(batch_id,self.boot)).fetchone()
                if saved:
                    registration_id=saved[0]
                created=event.get("created")
                first=max(self.effective_from,min(created,at)) if type(created) in (int,float) and math.isfinite(created) else at
                db.execute("INSERT INTO solver_batches VALUES(?,?,?,?,?,?,?)",(batch_id,registration_id,str(event.get("boot",self.boot)),first,at,"unknown",str(event.get("reason","awaiting_evidence"))[:100]))
            elif registration_id and batch["registration_id"] not in (None,registration_id):
                return False
            # Unknown ownership is only changed by explicit confirmation.
            batch = db.execute("SELECT * FROM solver_batches WHERE batch_id=?",(batch_id,)).fetchone()
            if not isinstance(instance_id,str) or not instance_id or len(instance_id)>200:
                return False
            instance = db.execute("SELECT * FROM solver_instances WHERE instance_id=?",(instance_id,)).fetchone()
            is_new=instance is None
            if is_new:
                db.execute("INSERT INTO solver_instances(instance_id,batch_id,pid,created,state,last_seen) VALUES(?,?,?,?,?,?)",(instance_id,batch_id,event.get("pid"),event.get("created"),"unknown",at))
                instance = db.execute("SELECT * FROM solver_instances WHERE instance_id=?",(instance_id,)).fetchone()
            if instance["batch_id"] != batch_id:
                return False

            def update_batch_state():
                active_states={row["state"] for row in db.execute(
                    "SELECT state FROM solver_instances WHERE batch_id=? AND closed=0",(batch_id,))}
                aggregate=next((candidate for candidate in ("running","unknown","paused","loading","ready","stopped")
                                if candidate in active_states),"stopped")
                db.execute("UPDATE solver_batches SET last_seen=MAX(last_seen,?),state=?,reason=? WHERE batch_id=?",
                           (at,aggregate,"instances_"+aggregate,batch_id))

            if kind == "instance_seen":
                if is_new:
                    self._gap(db,batch_id,instance_id,batch["started"],str(event.get("reason","awaiting_evidence"))[:100])
                    update_batch_state()
                    self._bump(db)
                return is_new
            if kind not in ("solver_state","monitor_gap"):
                return False
            if instance["closed"]:
                return False
            state = event.get("state","unknown") if kind == "solver_state" else "unknown"
            if state not in ("running","paused","stopped","unknown","loading","ready"):
                return False
            generation = str(event.get("observer_generation",event.get("generation","legacy")))[:128]
            sequence = event.get("sequence",instance["sequence"]+1)
            mono = event.get("monotonic_ns")
            if isinstance(sequence,bool) or not isinstance(sequence,int) or sequence < 1:
                return False
            if mono is not None and (isinstance(mono,bool) or not isinstance(mono,int) or mono<0):
                return False
            if instance["generation"] == generation and sequence <= instance["sequence"]:
                return False
            if instance["generation"] == generation and instance["sequence"] and sequence > instance["sequence"]+1:
                # A missed stop/resume must not be bridged as continuous running.
                self._close_interval(db,instance_id)
                self._gap(db,batch_id,instance_id,instance["last_seen"],"event_sequence_gap")
                instance={**dict(instance),"state":"unknown"}
            if generation != instance["generation"]:
                if db.execute("SELECT 1 FROM solver_generations WHERE instance_id=? AND generation=?",(instance_id,generation)).fetchone():
                    return False
                db.execute("INSERT INTO solver_generations VALUES(?,?)",(instance_id,generation))
                self._close_interval(db,instance_id)
                if instance["generation"]:
                    self._gap(db,batch_id,instance_id,instance["last_seen"],"observer_reconnected")
            raw_at=at
            if event.get("evidence_changed") and instance["state"]=="running":
                self._close_interval(db,instance_id)
                self._gap(db,batch_id,instance_id,instance["last_seen"],"evidence_changed")
                instance={**dict(instance),"state":"unknown"}
            clock_bad = at < instance["last_seen"]
            if mono is not None and instance["monotonic_ns"] is not None and generation == instance["generation"]:
                delta = (mono-instance["monotonic_ns"])/1_000_000_000
                reference=instance["clock_reference"] if instance["clock_reference"] is not None else instance["last_seen"]
                clock_bad = clock_bad or delta < 0 or abs((at-reference)-delta) > 5
            if clock_bad:
                state, at = "unknown", instance["last_seen"]
                reason = "clock_discontinuity"
            else:
                reason = str(event.get("reason",event.get("event",state)))[:100]
            physical_exit = (event.get("reason") in ("process_exit","instance_exited")
                             or event.get("event") in ("process_exit","instance_exited"))
            if physical_exit and not clock_bad:
                # Process disappearance gives a lifecycle boundary, not evidence
                # that the solver kept calculating until this discovery pass.
                self._close_interval(db,instance_id)
                if instance["state"] in ("running","unknown"):
                    self._gap(db,batch_id,instance_id,instance["last_seen"],"process_exit_unobserved")
                state = "stopped"
                db.execute("UPDATE solver_gaps SET ended=MAX(started,?) WHERE instance_id=? AND ended IS NULL",(at,instance_id))
            elif state == "running":
                db.execute("UPDATE solver_gaps SET ended=MAX(started,?) WHERE instance_id=? AND ended IS NULL",(at,instance_id))
                opened = db.execute("SELECT interval_id FROM solver_intervals WHERE instance_id=? AND ended IS NULL AND evidence='observed'",(instance_id,)).fetchone()
                if opened:
                    db.execute("UPDATE solver_intervals SET confirmed_until=? WHERE interval_id=?",(at,opened[0]))
                else:
                    db.execute("INSERT INTO solver_intervals VALUES(?,?,?,?,?,NULL,?,'observed',NULL)",(uuid.uuid4().hex,batch["registration_id"],batch_id,instance_id,at,at))
            elif state == "unknown":
                self._close_interval(db,instance_id)
                self._gap(db,batch_id,instance_id,instance["last_seen"] if instance["state"]=="running" else at,reason)
                if clock_bad:
                    db.execute("UPDATE solver_gaps SET review_required=1 WHERE instance_id=? AND ended IS NULL",(instance_id,))
            else:
                self._close_interval(db,instance_id,at if instance["state"]=="running" and generation==instance["generation"] and not clock_bad else None)
                db.execute("UPDATE solver_gaps SET ended=MAX(started,?) WHERE instance_id=? AND ended IS NULL",(at,instance_id))
            closed = bool(event.get("closed",False) or physical_exit)
            if closed:
                db.execute("UPDATE solver_gaps SET ended=MAX(started,?) WHERE instance_id=? AND ended IS NULL",(at,instance_id))
            db.execute("UPDATE solver_instances SET state=?,last_seen=?,generation=?,sequence=?,monotonic_ns=?,closed=?,clock_reference=? WHERE instance_id=?",(state,at,generation,sequence,mono,int(closed),raw_at,instance_id))
            update_batch_state()
            self._bump(db)
            return True

    def assign(self, owner, batch_id, registration_id, request_id, *, evidence=None, reason="operator"):
        """Bind a controller or observed batch without inventing a solving interval."""
        if not isinstance(batch_id,str) or not batch_id or not isinstance(registration_id,str):
            raise ValueError("请选择批次与原登记")
        with self.lock,self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            payload=dict(owner=owner.casefold(),batch_id=batch_id,registration_id=registration_id,reason=reason)
            fingerprint, prior=self._request(db,request_id,"assign",payload)
            if prior is not None:
                return prior
            reg=db.execute("SELECT owner,started FROM entries WHERE id=?",(registration_id,)).fetchone()
            if not reg or reg["owner"].casefold()!=owner.casefold():
                raise ValueError("只能关联本 Windows 账号的原登记")
            row=db.execute("SELECT registration_id,boot,started FROM solver_batches WHERE batch_id=?",(batch_id,)).fetchone()
            saved=db.execute("SELECT registration_id FROM solver_assignments WHERE batch_id=?",(batch_id,)).fetchone()
            if not row and not evidence:
                raise ValueError("找不到活动脚本或已有批次，请刷新")
            if evidence:
                if evidence.get("batch_id")!=batch_id or evidence.get("boot")!=self.boot:
                    raise ValueError("脚本身份已变化，请刷新后重新选择")
                if evidence.get("registration_id") not in (None,registration_id):
                    raise ValueError("不能更换已确认的原提交人")
            if ((row and row["registration_id"] not in (None,registration_id)) or
                    (saved and saved[0]!=registration_id)):
                raise ValueError("不能更换已确认的原提交人")
            now=finite(self.clock())
            if not saved:
                db.execute("INSERT INTO solver_assignments VALUES(?,?,?,?,?,?)",
                           (batch_id,registration_id,row["boot"] if row else self.boot,owner,now,reason))
            if row and row["registration_id"] is None:
                db.execute("UPDATE solver_batches SET registration_id=? WHERE batch_id=?",(registration_id,batch_id))
                db.execute("UPDATE solver_intervals SET registration_id=? WHERE batch_id=? AND registration_id IS NULL",(registration_id,batch_id))
                self._bump(db)
            result=dict(batch_id=batch_id,registration_id=registration_id,assigned=True)
            self._save_request(db,request_id,"assign",fingerprint,result)
            return result

    def claim(self, owner, token, ids, student_id, student, request_id):
        """Atomic, audited attribution of already observed batches. Never starts a declaration."""
        if (not isinstance(ids,list) or not 1<=len(ids)<=100 or
                any(not isinstance(i,str) or not 1<=len(i)<=200 for i in ids) or len(set(ids))!=len(ids)):
            raise ValueError("请选择本页 1 至 100 个不同的待认领批次")
        student_id=field(student_id,"学号或唯一编号",40).upper()
        student=field(student,"姓名",60)
        payload=dict(owner=owner.casefold(),ids=sorted(ids),student_id=student_id,student=student)
        with self.lock,self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            fingerprint,prior=self._request(db,request_id,"claim",payload)
            if prior is not None:
                return prior
            if db.execute("SELECT 1 FROM entries WHERE student_id=? AND student<>?",(student_id,student)).fetchone():
                raise ValueError("该编号已有其他姓名，请核对")
            for bid in ids:
                row=db.execute("""SELECT b.registration_id,a.batch_id FROM solver_batches b
                    LEFT JOIN solver_assignments a ON a.batch_id=b.batch_id WHERE b.batch_id=?""",(bid,)).fetchone()
                if (not row or row[0] is not None or row[1] is not None or
                        db.execute("SELECT 1 FROM solver_intervals WHERE batch_id=? AND registration_id IS NOT NULL",(bid,)).fetchone()):
                    raise ValueError("批次不存在或已有关联，未更改任何归属。请刷新后核对")
            now=finite(self.clock())
            reg=dict(id=str(uuid.uuid4()),student_id=student_id,student=student,owner=owner,
                     purpose="",started=now,ended=now,note="批次认领，仅归属已观测证据",session_token=token,
                     tracked=1,control_active=0,last_seen=now)
            db.execute("""INSERT INTO entries(id,student_id,student,owner,purpose,started,ended,note,session_token,tracked,control_active,last_seen)
                VALUES(:id,:student_id,:student,:owner,:purpose,:started,:ended,:note,:session_token,:tracked,:control_active,:last_seen)""",reg)
            rid=reg["id"]
            db.execute("INSERT INTO solver_registrations VALUES(?,?,0)",(rid,now))
            self.store.audit(db,reg,owner,now)
            for bid in ids:
                db.execute("""INSERT INTO solver_assignments SELECT batch_id,?,boot,?,?,'batch_claim'
                        FROM solver_batches WHERE batch_id=?""",(rid,owner,now,bid))
                db.execute("UPDATE solver_batches SET registration_id=? WHERE batch_id=?",(rid,bid))
                db.execute("UPDATE solver_intervals SET registration_id=? WHERE batch_id=? AND registration_id IS NULL",(rid,bid))
            result=dict(registration_id=rid,count=len(ids))
            self._bump(db)
            self._save_request(db,request_id,"claim",fingerprint,result)
            return result

    def observation_counts(self):
        with self.store.connect() as db:
            row=db.execute("""SELECT count(*) total,
                count(CASE WHEN registration_id IS NULL THEN 1 END) unassigned,
                count(CASE WHEN registration_id IS NULL AND live=1 THEN 1 END) active_unassigned,
                count(CASE WHEN live=1 THEN 1 END) live,
                count(CASE WHEN live=1 AND state='unknown' THEN 1 END) unknown,
                count(CASE WHEN live=1 AND state='running' THEN 1 END) running
                FROM (SELECT b.registration_id,b.state,EXISTS(SELECT 1 FROM solver_instances i
                WHERE i.batch_id=b.batch_id AND i.closed=0) live FROM solver_batches b)""").fetchone()
            return dict(row)

    def restored_assignments(self):
        with self.store.connect() as db:
            return dict(db.execute("""SELECT batch_id,registration_id FROM solver_assignments WHERE boot=?
                UNION SELECT batch_id,registration_id FROM solver_batches WHERE boot=? AND registration_id IS NOT NULL""",
                (self.boot,self.boot)))

    def confirm(self, owner, batch_id, started, ended, note, request_id, registration_id=None):
        started, ended = finite(started), finite(ended)
        note = field(note,"确认说明",300)
        now = finite(self.clock())
        if not self.effective_from <= started < ended <= now:
            raise ValueError("确认区间必须位于新口径启用后且不晚于当前时间")
        with self.lock, self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            payload = dict(owner=owner.casefold(),batch_id=batch_id,started=started,ended=ended,note=note,registration_id=registration_id)
            fingerprint, prior = self._request(db,request_id,"confirm",payload)
            if prior is not None:
                return prior
            batch = db.execute("SELECT * FROM solver_batches WHERE batch_id=?",(batch_id,)).fetchone()
            if not batch:
                raise ValueError("批次不存在")
            if started < batch["started"]:
                raise ValueError("确认时间不能早于已记录的批次边界")
            instances=db.execute("SELECT closed,last_seen,clock_reference FROM solver_instances WHERE batch_id=?",(batch_id,)).fetchall()
            if instances and all(row["closed"] for row in instances) and ended>max(max(row["last_seen"],row["clock_reference"] or row["last_seen"]) for row in instances):
                raise ValueError("确认区间不能超过全部已退出实例的最后边界")
            assigned = batch["registration_id"]
            if assigned and registration_id not in (None,assigned):
                raise ValueError("不能改写原提交人")
            assigned = assigned or registration_id
            row = db.execute("SELECT * FROM entries WHERE id=?",(assigned,)).fetchone() if assigned else None
            if not row or row["owner"].casefold() != owner.casefold():
                raise ValueError("请选择本 Windows 账号的原提交登记进行确认")
            # A claim records the decision time. It is not the beginning of
            # the batch. Only this specific claimed batch allows earlier review.
            if row["started"] > started and not db.execute(
                    "SELECT 1 FROM solver_assignments WHERE batch_id=? AND registration_id=? AND reason='batch_claim'",
                    (batch_id,assigned)).fetchone():
                raise ValueError("确认时间不能早于人员登记")
            if batch["registration_id"] is None:
                db.execute("UPDATE solver_batches SET registration_id=? WHERE batch_id=?",(assigned,batch_id))
                db.execute("UPDATE solver_intervals SET registration_id=? WHERE batch_id=? AND registration_id IS NULL",(assigned,batch_id))
            confirmation = dict(confirmation_id=uuid.uuid4().hex,batch_id=batch_id,registration_id=assigned,started=started,ended=ended,actor=owner,confirmed_at=now,note=note)
            db.execute("INSERT INTO solver_confirmations VALUES(:confirmation_id,:batch_id,:registration_id,:started,:ended,:actor,:confirmed_at,:note)",confirmation)
            db.execute("INSERT INTO solver_intervals VALUES(?,?,?,NULL,?,?,?,'human-confirmed',?)",(uuid.uuid4().hex,assigned,batch_id,started,ended,ended,confirmation["confirmation_id"]))
            db.execute("UPDATE solver_gaps SET resolved_by=? WHERE batch_id=? AND review_required=1 AND started>=? AND COALESCE(ended,started)<=?",(confirmation["confirmation_id"],batch_id,started,ended))
            self._bump(db)
            result = dict(confirmation=confirmation)
            self._save_request(db,request_id,"confirm",fingerprint,result)
            return result

    @staticmethod
    def _gap_pending(gap, intervals, now, begin=None, end=None):
        left, right = gap["started"], gap["ended"] if gap["ended"] is not None else now
        if gap.get("review_required") and not gap.get("resolved_by"):
            if (begin is None or right>=begin) and (end is None or left<end):
                return True
        if begin is not None:
            left=max(left,begin)
        if end is not None:
            right=min(right,end)
        spans = [(max(left,r["started"]),min(right,r["confirmed_until"])) for r in intervals if r["batch_id"]==gap["batch_id"]]
        return right > left and union_seconds(spans) < right-left-0.000001

    def _snapshot(self, db):
        registrations=[]
        for raw in db.execute("SELECT e.*,r.archived_at,r.legacy FROM entries e JOIN solver_registrations r ON r.registration_id=e.id ORDER BY e.started,e.id"):
            row=dict(raw)
            registrations.append(dict(registration_id=row["id"],person_id=row["student_id"],student_id=row["student_id"],student=row["student"],started=row["started"],control_active=bool(row["control_active"]),archived_at=row["archived_at"],legacy=bool(row["legacy"])))
        intervals=[dict(r) for r in db.execute("SELECT * FROM solver_intervals ORDER BY started,interval_id")]
        return dict(schema_version=2,kind="solver-usage",source_id=self.store.meta["device_id"],accounting_basis=BASIS,
                    person_identity_policy="declared-student-id-v1",effective_from=self.effective_from,
                    ledger_revision=self._revision(db),registrations=registrations,
                    batches=[dict(r) for r in db.execute("SELECT * FROM solver_batches ORDER BY started,batch_id")],
                    intervals=intervals,gaps=[dict(r) for r in db.execute("SELECT * FROM solver_gaps ORDER BY started,gap_id")],
                    # The local audit retains the authenticated Windows actor.
                    # Uploads need the declared person and revision evidence only.
                    confirmations=[dict(r) for r in db.execute("SELECT confirmation_id,batch_id,registration_id,started,ended,confirmed_at,note FROM solver_confirmations ORDER BY confirmed_at,confirmation_id")])

    def snapshot(self):
        with self.lock, self.store.connect() as db:
            db.execute("BEGIN")
            value = self._snapshot(db)
        from portable_console.version import VERSION
        value.update(snapshot_id=uuid.uuid4().hex,as_of=finite(self.clock()),producer_version=VERSION)
        facts={k:v for k,v in value.items() if k not in ("snapshot_id","as_of","producer_version")}
        value["facts_hash"] = hashlib.sha256(canonical(facts).encode()).hexdigest()
        return value

    def export(self, folder):
        with self.lock:
            folder=Path(folder)
            folder.mkdir(parents=True,exist_ok=True)
            value=self.snapshot()
            temporary=folder/"solver-usage-v2.tmp"
            temporary.write_text(canonical(value),encoding="utf-8")
            temporary.replace(folder/"solver-usage-v2.json")
            return value

    def save_monitor_state(self, state):
        with self.store.connect() as db:
            db.execute("INSERT INTO solver_meta VALUES('monitor_state',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value WHERE solver_meta.value<>excluded.value",(canonical(state),))

    def monitor_state(self):
        with self.store.connect() as db:
            row=db.execute("SELECT value FROM solver_meta WHERE key='monitor_state'").fetchone()
            return json.loads(row[0]) if row else None

    def registrations(self, include_archived=False):
        from collections import defaultdict
        with self.lock, self.store.connect() as db:
            db.execute("BEGIN")
            snapshot=self._snapshot(db)
            entries=[dict(r) for r in db.execute("SELECT e.*,r.archived_at,r.legacy FROM entries e JOIN solver_registrations r ON r.registration_id=e.id ORDER BY e.started DESC,e.id")]
        intervals_by_registration=defaultdict(list)
        intervals_by_batch=defaultdict(list)
        batches_by_registration=defaultdict(list)
        gaps_by_batch=defaultdict(list)
        for interval in snapshot["intervals"]:
            intervals_by_registration[interval["registration_id"]].append(interval)
            intervals_by_batch[interval["batch_id"]].append(interval)
        for batch in snapshot["batches"]:
            batches_by_registration[batch["registration_id"]].append(batch["batch_id"])
        for gap in snapshot["gaps"]:
            gaps_by_batch[gap["batch_id"]].append(gap)
        now=self.clock()
        rows=[row for row in entries if include_archived or row["archived_at"] is None]
        for row in rows:
            own=intervals_by_registration[row["id"]]
            row.update(archived=row["archived_at"] is not None,solver_seconds=union_seconds([(r["started"],r["confirmed_until"]) for r in own]),legacy=bool(row["legacy"]))
            row["usage_seconds"]=row["solver_seconds"]
            batches=batches_by_registration[row["id"]]
            row["batch_count"]=len(batches)
            row["pending_review"]=any(self._gap_pending(gap,intervals_by_batch[batch_id],now)
                                      for batch_id in batches for gap in gaps_by_batch[batch_id])
            row.pop("session_token",None)
        return rows

    def batches(self, include_archived=False, entry_id=None):
        from collections import Counter, defaultdict
        # Read each fact set once. A batch page may contain many completed solver
        # instances, so per-batch full table reads would hold the UI lock for an
        # unbounded amount of time even when only one small page is requested.
        with self.lock:
            value=self.snapshot()
            instance_counts=Counter(row["batch_id"] for row in self.instances())
        registrations={r["registration_id"]:r for r in value["registrations"]}
        intervals_by_batch=defaultdict(list)
        gaps_by_batch=defaultdict(list)
        for interval in value["intervals"]:
            intervals_by_batch[interval["batch_id"]].append(interval)
        for gap in value["gaps"]:
            gaps_by_batch[gap["batch_id"]].append(gap)
        now=self.clock()
        rows=[]
        for batch in value["batches"]:
            reg=registrations.get(batch["registration_id"])
            if entry_id is not None and batch["registration_id"]!=entry_id:
                continue
            if not include_archived and reg and reg["archived_at"] is not None:
                continue
            own=intervals_by_batch[batch["batch_id"]]
            gaps=gaps_by_batch[batch["batch_id"]]
            auto=union_seconds([(r["started"],r["confirmed_until"]) for r in own if r["evidence"]=="observed"])
            total=union_seconds([(r["started"],r["confirmed_until"]) for r in own])
            rows.append({**batch,"student":reg["student"] if reg else "待核实归属","student_id":reg["student_id"] if reg else None,
                         "archived":bool(reg and reg["archived_at"] is not None),"pending_review":not bool(reg) or any(self._gap_pending(g,own,now) for g in gaps),
                         "solver_seconds":total,"automatic_seconds":auto,"manual_seconds":max(0,total-auto),"instances":instance_counts[batch["batch_id"]]})
        return rows

    def instances(self):
        with self.store.connect() as db:
            return [dict(r) for r in db.execute("SELECT * FROM solver_instances")]

    def report(self, period="week", month=None, week_ending=None, detail_limit=200):
        from bisect import bisect_left, bisect_right
        now=finite(self.clock())
        label,begin,end=period_bounds(period,month,week_ending,now)
        if begin>now:
            raise ValueError("统计期间尚未开始")
        end=min(end,now)
        value=self.snapshot()
        registrations={r["registration_id"]:r for r in value["registrations"]}
        groups={}; details=[]
        unassigned=[]
        unknown_batches=set()
        # Build each batch's clipped union once. Querying that union by binary
        # search also avoids gaps x intervals work within a long-lived batch.
        spans_by_batch={}
        for interval in value["intervals"]:
            left,right=max(begin,interval["started"]),min(end,interval["confirmed_until"])
            if right>left:
                spans_by_batch.setdefault(interval["batch_id"],[]).append((left,right))
        coverage_by_batch={}
        for batch_id,spans in spans_by_batch.items():
            merged=[]
            for left,right in sorted(spans):
                if not merged or left>merged[-1][1]:
                    merged.append([left,right])
                else:
                    merged[-1][1]=max(merged[-1][1],right)
            prefix=[0]
            for left,right in merged:
                prefix.append(prefix[-1]+(right-left))
            coverage_by_batch[batch_id]=([r[0] for r in merged],[r[1] for r in merged],prefix)

        def gap_pending(gap):
            left,right=gap["started"],gap["ended"] if gap["ended"] is not None else now
            # An unresolved clock/review boundary remains pending even when its
            # clipped duration is zero, matching _gap_pending's evidence rule.
            if gap.get("review_required") and not gap.get("resolved_by") and right>=begin and left<end:
                return True
            left,right=max(left,begin),min(right,end)
            if right<=left:
                return False
            covered=0
            coverage=coverage_by_batch.get(gap["batch_id"])
            if coverage:
                starts,ends,prefix=coverage
                first,last=bisect_right(ends,left),bisect_left(starts,right)
                if first<last:
                    covered=prefix[last]-prefix[first]-max(0,left-starts[first])-max(0,ends[last-1]-right)
            return covered<right-left-0.000001

        pending_batches=set()
        for gap in value["gaps"]:
            if gap["batch_id"] not in pending_batches and gap_pending(gap):
                pending_batches.add(gap["batch_id"])
        for interval in value["intervals"]:
            reg=registrations.get(interval["registration_id"])
            if not reg:
                left,right=max(begin,interval["started"]),min(end,interval["confirmed_until"])
                if right>left:
                    unassigned.append((left,right))
                    unknown_batches.add(interval["batch_id"])
                continue
            left,right=max(begin,interval["started"]),min(end,interval["confirmed_until"])
            if right<=left:
                continue
            group=groups.setdefault(reg["person_id"],dict(student_id=reg["student_id"],student=reg["student"],automatic=[],manual=[],pending_review=False))
            group["automatic" if interval["evidence"]=="observed" else "manual"].append((left,right))
            group["pending_review"] |= interval["batch_id"] in pending_batches
            details.append(dict(interval_id=interval["interval_id"],batch_id=interval["batch_id"],student_id=reg["student_id"],student=reg["student"],started=left,ended=right,evidence=interval["evidence"],hours=(right-left)/3600))
        for batch in value["batches"]:
            reg=registrations.get(batch["registration_id"])
            if reg and batch["batch_id"] in pending_batches:
                groups.setdefault(reg["person_id"],dict(student_id=reg["student_id"],student=reg["student"],automatic=[],manual=[],pending_review=False))["pending_review"]=True
        summary=[]
        for group in groups.values():
            automatic,manual=group.pop("automatic"),group.pop("manual")
            auto=union_seconds(automatic)
            all_seconds=union_seconds(automatic+manual)
            summary.append({**group,"automatic_hours":auto/3600,"manual_hours":max(0,all_seconds-auto)/3600,"total_hours":all_seconds/3600})
        summary.sort(key=lambda r:(-r["total_hours"],r["student_id"]))
        return dict(basis=BASIS,timezone="Asia/Shanghai",period=period,label=label,begin=begin,end=end,effective_from=self.effective_from,
                    coverage="partial" if begin<self.effective_from or pending_batches or any(b["registration_id"] is None and b["started"]<end and b["last_seen"]>=begin for b in value["batches"]) else "observed",
                    unassigned_hours=union_seconds(unassigned)/3600,unassigned_batches=len(unknown_batches),
                    ledger_revision=value["ledger_revision"],summary=summary,details=details[:detail_limit] if detail_limit is not None else details,
                    details_total=len(details),details_truncated=detail_limit is not None and len(details)>detail_limit)

    def export_report(self, folder, automatic=False, **kwargs):
        # Background refreshes and explicit IPC exports publish one whole bundle
        # at a time. No reader can observe a pointer to an incomplete CSV pair.
        with self.lock:
            return self._export_report(folder, automatic=automatic, **kwargs)

    def _export_report(self, folder, automatic=False, **kwargs):
        report=self.report(detail_limit=None,**kwargs)
        prefix="auto-r" if automatic else "r"
        directory=Path(folder)/"solver"/report["period"]/report["label"]/f"{prefix}{report['ledger_revision']}-{uuid.uuid4().hex[:8]}"
        directory.mkdir(parents=True,exist_ok=False)
        summary=directory/"summary.csv"; details=directory/"details.csv"
        try:
            summary.write_text(csv_text(["学号/编号","姓名","自动确认小时","人工确认小时","合计小时","待核实"],[[r["student_id"],r["student"],r["automatic_hours"],r["manual_hours"],r["total_hours"],r["pending_review"]] for r in report["summary"]]),encoding="utf-8-sig",newline="")
            details.write_text(csv_text(["学号/编号","姓名","批次","起始Unix秒","截止Unix秒","证据","小时"],[[r["student_id"],r["student"],r["batch_id"],r["started"],r["ended"],r["evidence"],r["hours"]] for r in report["details"]]),encoding="utf-8-sig",newline="")
            (directory/"report.json").write_text(canonical(report),encoding="utf-8")
            pointer=directory.parent/"latest.tmp"
            pointer.write_text(canonical(dict(directory=directory.name,ledger_revision=report["ledger_revision"])),encoding="utf-8")
            pointer.replace(directory.parent/"latest.json")
        except Exception:
            self._remove_report_bundle(directory,directory.parent)
            raise
        if automatic:
            complete=[]
            for candidate in directory.parent.iterdir():
                if (re.fullmatch(r"auto-r\d+-[0-9a-f]{8}",candidate.name) and candidate.is_dir()
                        and not candidate.is_symlink() and all((candidate/name).is_file() for name in ("summary.csv","details.csv","report.json"))):
                    complete.append(candidate)
            complete.sort(key=lambda path:(path!=directory,-path.stat().st_mtime_ns,path.name))
            for obsolete in complete[2:]:
                self._remove_report_bundle(obsolete,directory.parent)
        return dict(directory=str(directory),files=[str(summary),str(details)],ledger_revision=report["ledger_revision"])

    @staticmethod
    def _remove_report_bundle(directory, parent):
        """Remove only our three known files in this resolved period directory."""
        try:
            if directory.is_symlink() or directory.resolve().parent!=parent.resolve():
                return
            contents=list(directory.iterdir())
            if any(p.name not in {"summary.csv","details.csv","report.json"} or p.is_symlink() or not p.is_file() for p in contents):
                return
            for path in contents:
                path.unlink()
            directory.rmdir()
        except OSError:
            # An open report or conservative cleanup failure cannot invalidate
            # the new complete publication or interrupt computation.
            pass
