"""Transactional registration and calendar-month accounting, fixed UTC+08:00."""
import csv
from contextlib import contextmanager
from datetime import datetime, timezone, timedelta
import io
import json
from pathlib import Path
import re
import sqlite3
import time
import uuid

TZ = timezone(timedelta(hours=8))
SUMMARY_COLUMNS = ["服务器", "设备编号", "月份", "学号或编号", "姓名", "已结束小时", "进行中或待确认小时（截至观测）", "登记条数", "未结束条数", "生成时间"]
DETAIL_COLUMNS = ["服务器", "设备编号", "月份", "登记编号", "学号或编号", "姓名", "Windows账号", "算例或用途", "登记开始", "登记结束", "本月开始", "本月截止", "本月小时", "状态", "更正说明", "生成时间"]


def stamp(ts):
    return datetime.fromtimestamp(ts, TZ).strftime("%Y-%m-%d %H:%M:%S") if ts is not None else ""


def parse_stamp(value):
    try:
        return datetime.strptime(value.strip(), "%Y-%m-%d %H:%M:%S").replace(tzinfo=TZ).timestamp()
    except (ValueError, AttributeError):
        raise ValueError("时间格式为 年-月-日 时:分:秒（北京时间）") from None


def month_bounds(month):
    if not re.fullmatch(r"20\d{2}-(0[1-9]|1[0-2])", month):
        raise ValueError("月份格式为 YYYY-MM，例如 2026-10")
    year, number = map(int, month.split("-"))
    start = datetime(year, number, 1, tzinfo=TZ)
    end = datetime(year + (number == 12), 1 if number == 12 else number + 1, 1, tzinfo=TZ)
    return start.timestamp(), end.timestamp()


def union_seconds(intervals):
    total, left, right = 0, None, None
    for start, end in sorted(intervals):
        if end <= start:
            continue
        if right is None or start > right:
            if right is not None:
                total += right - left
            left, right = start, end
        else:
            right = max(right, end)
    return total + (right - left if right is not None else 0)


def csv_text(columns, rows):
    def safe(value):
        # Text fields cannot become executable Excel formulae, including leading whitespace.
        if isinstance(value, str) and value.lstrip().startswith(("=", "+", "-", "@")):
            return "'" + value
        return value
    output = io.StringIO(newline="")
    writer = csv.writer(output)
    writer.writerow(columns)
    writer.writerows([[safe(cell) for cell in row] for row in rows])
    return output.getvalue()


def field(value, label, limit=120, required=True):
    if not isinstance(value, str):
        raise ValueError(f"{label}格式不正确")
    value = value.strip()
    if (required and not value) or len(value) > limit or any(ord(c) < 32 for c in value):
        raise ValueError(f"请填写{label}，最长 {limit} 字，不可含换行或控制字符")
    return value


class Store:
    def __init__(self, path, server_name=""):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            schema = """
                CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS entries(
                    id TEXT PRIMARY KEY, student_id TEXT NOT NULL, student TEXT NOT NULL,
                    owner TEXT NOT NULL, purpose TEXT NOT NULL, started REAL NOT NULL,
                    ended REAL, note TEXT NOT NULL DEFAULT '');
                CREATE INDEX IF NOT EXISTS entries_time ON entries(started, ended);
                CREATE TABLE IF NOT EXISTS audit(
                    id INTEGER PRIMARY KEY, entry_id TEXT NOT NULL, actor TEXT NOT NULL,
                    changed REAL NOT NULL, before_json TEXT, after_json TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS entry_intervals(
                    id TEXT PRIMARY KEY,entry_id TEXT NOT NULL,started REAL NOT NULL,
                    ended REAL,last_seen REAL NOT NULL);
                CREATE INDEX IF NOT EXISTS entry_intervals_owner ON entry_intervals(entry_id,started);
                CREATE UNIQUE INDEX IF NOT EXISTS entry_interval_open ON entry_intervals(entry_id) WHERE ended IS NULL;
            """
            # executescript implicitly commits and would split this migration.
            for statement in schema.split(";"):
                if statement.strip():
                    db.execute(statement)
            if "session_token" not in {r[1] for r in db.execute("PRAGMA table_info(entries)")}:
                db.execute("ALTER TABLE entries ADD COLUMN session_token TEXT NOT NULL DEFAULT ''")
            columns = {r[1] for r in db.execute("PRAGMA table_info(entries)")}
            for name, definition in (("tracked", "INTEGER NOT NULL DEFAULT 0"),
                                     ("control_active", "INTEGER NOT NULL DEFAULT 0"), ("last_seen", "REAL")):
                if name not in columns:
                    db.execute(f"ALTER TABLE entries ADD COLUMN {name} {definition}")
            db.execute("DROP INDEX IF EXISTS active_case")
            db.execute("CREATE UNIQUE INDEX IF NOT EXISTS active_case24 ON entries(student_id,purpose) WHERE ended IS NULL AND (tracked=0 OR control_active=1)")
            db.execute("INSERT OR IGNORE INTO meta VALUES('device_id', ?)", (str(uuid.uuid4()),))
            db.execute("INSERT OR IGNORE INTO meta VALUES('server_name', ?)", (server_name or "本机服务器",))
            self.meta = dict(db.execute("SELECT key,value FROM meta"))

    @contextmanager
    def connect(self):
        db = sqlite3.connect(self.path, timeout=15)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA journal_mode=WAL")
        try:
            with db:
                yield db
        finally:
            db.close()

    @staticmethod
    def audit(db, row, owner, now, before=None):
        db.execute("INSERT INTO audit(entry_id,actor,changed,before_json,after_json) VALUES(?,?,?,?,?)",
                   (row["id"], owner, now, json.dumps(before, ensure_ascii=False) if before else None,
                    json.dumps(row, ensure_ascii=False)))

    def start(self, owner, student_id, student, purpose="", now=None, session_token="", tracked=False):
        now = time.time() if now is None else now
        owner = field(owner, "Windows账号", 256)
        student_id = field(student_id, "学号或唯一编号", 40).upper()
        student = field(student, "姓名", 60)
        purpose = field(purpose, "算例或用途", 160, False)
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            existing = db.execute("SELECT student FROM entries WHERE student_id=? LIMIT 1", (student_id,)).fetchone()
            if existing and existing["student"] != student:
                raise ValueError("该编号已有其他姓名，请核对姓名或使用不同编号")
            if db.execute("SELECT 1 FROM entries WHERE student_id=? AND purpose=? AND ended IS NULL AND (tracked=0 OR control_active=1)", (student_id, purpose)).fetchone():
                raise ValueError("该学生的相同用途已有未结束登记，请先查看现有记录")
            row = dict(id=str(uuid.uuid4()), student_id=student_id, student=student, owner=owner,
                       purpose=purpose, started=now, ended=None, note="", session_token=session_token,
                       tracked=int(tracked), control_active=int(tracked), last_seen=now if tracked else None)
            db.execute("INSERT INTO entries(id,student_id,student,owner,purpose,started,ended,note,session_token,tracked,control_active,last_seen) VALUES(:id,:student_id,:student,:owner,:purpose,:started,:ended,:note,:session_token,:tracked,:control_active,:last_seen)", row)
            if tracked:
                db.execute("INSERT INTO entry_intervals VALUES(?,?,?,NULL,?)", (str(uuid.uuid4()),row["id"],now,now))
            self.audit(db, row, owner, now)
        return row

    def finish(self, entry_id, owner, end=None, note="", now=None):
        now = time.time() if now is None else now
        note = field(note, "更正说明", 300, False)
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM entries WHERE id=?", (entry_id,)).fetchone()
            if not row or row["owner"].casefold() != owner.casefold():
                raise ValueError("只能结束或更正当前 Windows 账号登记的记录")
            row, before = dict(row), dict(row)
            if end is None and row["ended"] is not None:
                raise ValueError("该记录已结束；如需修改，请使用补填/更正结束时间")
            if end is not None and not note:
                raise ValueError("补填或更正结束时间必须填写原因")
            end = now if end is None else float(end)
            if not row["started"] <= end <= now:
                raise ValueError("结束时间不能早于登记开始，也不能晚于当前时间")
            row.update(ended=end, note=note, control_active=0, last_seen=end)
            db.execute("UPDATE entries SET ended=?,note=?,control_active=0,last_seen=? WHERE id=?", (end, note, end, entry_id))
            if row["tracked"]:
                db.execute("UPDATE entry_intervals SET ended=?,last_seen=? WHERE entry_id=? AND ended IS NULL", (end,end,entry_id))
            self.audit(db, row, owner, now, before)
        return row

    @staticmethod
    def interval_rows(db, row):
        if not row["tracked"]:
            return [row]
        return [{**row,"id":row["id"]+":interval:"+part["id"],"registration_id":row["id"],
                 "started":part["started"],"ended":part["ended"],"last_seen":part["last_seen"]}
                for part in db.execute("SELECT * FROM entry_intervals WHERE entry_id=? ORDER BY started",(row["id"],))]

    def listing(self):
        with self.connect() as db:
            rows = db.execute("SELECT * FROM entries ORDER BY (ended IS NULL) DESC, started DESC LIMIT 300").fetchall()
            active = db.execute("SELECT count(*) FROM entries WHERE ended IS NULL").fetchone()[0]
            result=[]
            for raw in rows:
                row=dict(raw)
                if row["tracked"]:
                    row["usage_seconds"]=union_seconds([(p["started"],p["ended"] if p["ended"] is not None else p["last_seen"])
                        for p in self.interval_rows(db,row)])
                result.append(row)
        return result, active

    def report(self, month, now=None):
        now = time.time() if now is None else now
        left, right = month_bounds(month)
        cutoff = min(right, now)
        with self.connect() as db:
            originals = [dict(r) for r in db.execute("SELECT * FROM entries WHERE started<? AND (ended IS NULL OR ended>?) ORDER BY student_id,started", (cutoff, left))]
            rows=[part for row in originals for part in self.interval_rows(db,row)]
        summary, details, groups = [], [], {}
        generated = stamp(now)
        for row in rows:
            observed = row["last_seen"] if row["tracked"] and row["last_seen"] is not None else row["started"]
            start, end = max(row["started"], left), min(row["ended"] if row["ended"] is not None else observed, cutoff)
            if row["ended"] is None and not row["tracked"]:
                # Preserve the unclosed declaration in review counts and CSV,
                # including across months, without manufacturing an interval.
                end = start
            elif end <= start:
                continue
            pending = row["ended"] is None
            group = groups.setdefault(row["student_id"], dict(student=row["student"], all=[], confirmed=[], ids=set(), pending_ids=set()))
            group["all"].append((start, end))
            if not pending:
                group["confirmed"].append((start, end))
            group["ids"].add(row.get("registration_id",row["id"]))
            if pending:
                group["pending_ids"].add(row.get("registration_id",row["id"]))
            details.append([self.meta["server_name"], self.meta["device_id"], month, row["id"], row["student_id"], row["student"], row["owner"], row["purpose"], stamp(row["started"]), stamp(row["ended"]), stamp(start), stamp(end), round((end-start)/3600, 6), "待确认（截至最后观测）" if pending and row["tracked"] else "待确认（未结束）" if pending else "已结束（实际记录）" if row["tracked"] else "已确认（手工登记）", row["note"], generated])
        for student_id, group in groups.items():
            confirmed = union_seconds(group["confirmed"])
            pending = union_seconds(group["all"]) - confirmed
            summary.append([self.meta["server_name"], self.meta["device_id"], month, student_id, group["student"], round(confirmed/3600, 6), round(pending/3600, 6), len(group["ids"]), len(group["pending_ids"]), generated])
        return dict(month=month, summary=summary, details=details, generated=generated, **self.meta)

    def past_months(self, now=None):
        now = time.time() if now is None else now
        current = datetime.fromtimestamp(now, TZ).strftime("%Y-%m")
        with self.connect() as db:
            first = db.execute("SELECT min(started) FROM entries").fetchone()[0]
        if first is None:
            return []
        month = datetime.fromtimestamp(first, TZ).strftime("%Y-%m")
        result = []
        while month < current:
            result.append(month)
            _, end = month_bounds(month)
            month = datetime.fromtimestamp(end, TZ).strftime("%Y-%m")
        return result


def write_report(report, folder):
    """Atomic latest reports; closed periods are regenerated after late corrections."""
    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    prefix = f"{report['month']}_{report['device_id'][:8]}"
    paths = []
    for label, columns, key in [("学生汇总", SUMMARY_COLUMNS, "summary"), ("登记明细", DETAIL_COLUMNS, "details")]:
        path = folder / f"{prefix}_{label}.csv"
        temporary = path.with_suffix(".tmp")
        temporary.write_text(csv_text(columns, report[key]), encoding="utf-8-sig", newline="")
        temporary.replace(path)
        paths.append(path)
    return paths
