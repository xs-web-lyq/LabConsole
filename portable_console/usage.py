"""Read-only process ownership and actual registration time; no CPU reservations."""
import json
import ipaddress
import logging
import math
import ntpath
import queue
import re
import threading
import time
import uuid

import psutil

class ProcessScanner:
    def __init__(self):
        self.identities = {}

    def scan(self):
        facts = {}
        for process in psutil.process_iter(["pid", "name", "ppid", "create_time"], ad_value=None):
            info = process.info
            if info["create_time"] is not None:
                facts[process.pid] = {"pid": process.pid, "created": info["create_time"],"name":info["name"] or "",
                    "ppid": info["ppid"], "target": bool(re.fullmatch(r"fluent(?:\.exe)?|fl\.exe|fl\d{3,6}\.exe|runwb2\.exe|ansyswbu\.exe", (info["name"] or "").casefold()))}
        return facts

    def identity(self, fact):
        key = (fact["pid"], fact["created"])
        if key not in self.identities:
            import win32api
            import win32con
            import win32security
            try:
                process = psutil.Process(fact["pid"])
                if process.create_time() != fact["created"]:
                    return None
                handle = win32api.OpenProcess(0x1000, False, fact["pid"])
                try:
                    token = win32security.OpenProcessToken(handle, win32con.TOKEN_QUERY)
                    try:
                        sid = win32security.GetTokenInformation(token, win32security.TokenUser)[0]
                        account, domain, _ = win32security.LookupAccountSid(None, sid)
                        owner = f"{domain}\\{account}" if domain else account
                        session = win32security.GetTokenInformation(token, win32security.TokenSessionId)
                        auth = str(win32security.GetTokenInformation(token, win32security.TokenStatistics)["AuthenticationId"])
                    finally:
                        token.Close()
                finally:
                    handle.Close()
                self.identities[key] = (owner.casefold(), session, auth)
            except Exception:
                return None
        return self.identities[key]

    def state(self, pid, created):
        try:
            process = psutil.Process(pid)
            return "alive" if process.create_time() == created and process.is_running() else "gone"
        except psutil.NoSuchProcess:
            return "gone"
        except psutil.Error:
            return "unknown"

    def batch_ancestors(self, pid, registered_at):
        anchors = []
        try:
            for process in psutil.Process(pid).parents()[:8]:
                created = process.create_time()
                if created < registered_at:
                    break
                name = process.name().casefold()
                args = [arg.casefold() for arg in process.cmdline()[1:]]
                if ((name == "cmd.exe" and "/c" in args) or
                    (name in ("powershell.exe", "pwsh.exe") and any(arg in ("-file", "-f", "-command", "-c") for arg in args))):
                    anchors.append({"pid": process.pid, "created": created, "ppid": process.ppid(), "target": False})
        except psutil.Error:
            pass
        return anchors


class EntriesTracker:
    def __init__(self, store, boot, scanner=None, clock=time.time, on_change=None,groups=None,observer_factory=None):
        self.store, self.boot, self.clock = store, boot, clock
        self.on_change = on_change or (lambda: None)
        self.scanner = scanner or ProcessScanner()
        from portable_console.process_group import ProcessGroups
        self.groups=groups or ProcessGroups(store.meta["device_id"])
        if observer_factory is None:
            from portable_console.fluent_events import FluentEventObserver
            observer_factory=FluentEventObserver
        self.observer_factory=observer_factory
        self.observers={}
        self.notifications=queue.SimpleQueue()
        self.lock = threading.RLock()
        self.last_scan = float("-inf")
        with store.connect() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS entry_processes(
                entry_id TEXT NOT NULL,pid INTEGER NOT NULL,created REAL NOT NULL,
                last_seen REAL NOT NULL,ended REAL,PRIMARY KEY(pid,created))""")
            db.execute("""CREATE TABLE IF NOT EXISTS launch_grants(
                grant_id TEXT PRIMARY KEY,entry_id TEXT NOT NULL,owner TEXT NOT NULL,session_token TEXT NOT NULL,
                target TEXT NOT NULL,issued REAL NOT NULL,expires REAL NOT NULL,used INTEGER NOT NULL DEFAULT 0)""")
            columns={r[1] for r in db.execute("PRAGMA table_info(launch_grants)")}
            if "observation_json" not in columns:
                db.execute("ALTER TABLE launch_grants ADD COLUMN observation_json TEXT")
            if "group_id" not in columns:
                db.execute("ALTER TABLE launch_grants ADD COLUMN group_id TEXT")
            if "parent_group_id" not in columns:
                db.execute("ALTER TABLE launch_grants ADD COLUMN parent_group_id TEXT")
            db.execute("""CREATE TABLE IF NOT EXISTS usage_sessions(
                id TEXT PRIMARY KEY,entry_id TEXT NOT NULL,root_pid INTEGER NOT NULL,root_created REAL NOT NULL,
                observer_file TEXT,state TEXT NOT NULL,observed_at REAL NOT NULL,event TEXT NOT NULL,
                closed INTEGER NOT NULL DEFAULT 0,ever_running INTEGER NOT NULL DEFAULT 0)""")
            columns={r[1] for r in db.execute("PRAGMA table_info(usage_sessions)")}
            for name,kind in (("server_pid","INTEGER"),("server_created","REAL"),
                              ("ever_running","INTEGER NOT NULL DEFAULT 0"),("group_id","TEXT")):
                if name not in columns:
                    db.execute(f"ALTER TABLE usage_sessions ADD COLUMN {name} {kind}")
                    if name=="ever_running":
                        db.execute("UPDATE usage_sessions SET ever_running=1 WHERE state IN ('running','paused','stopped')")
            db.execute("CREATE TABLE IF NOT EXISTS ownership_groups(entry_id TEXT PRIMARY KEY,group_name TEXT NOT NULL)")
            # NULL session/grant group_id retains the old shared entry Job.
            # Existing processes are never moved or retroactively split.
            db.execute("""CREATE TABLE IF NOT EXISTS launch_process_groups(
                group_id TEXT PRIMARY KEY,entry_id TEXT NOT NULL,group_name TEXT NOT NULL,
                target TEXT NOT NULL DEFAULT '',parent_group_id TEXT)""")
            if "target" not in {r[1] for r in db.execute("PRAGMA table_info(launch_process_groups)")}:
                db.execute("ALTER TABLE launch_process_groups ADD COLUMN target TEXT NOT NULL DEFAULT ''")
            if "parent_group_id" not in {r[1] for r in db.execute("PRAGMA table_info(launch_process_groups)")}:
                db.execute("ALTER TABLE launch_process_groups ADD COLUMN parent_group_id TEXT")
            db.execute("""CREATE TABLE IF NOT EXISTS process_group_members(
                group_id TEXT NOT NULL,pid INTEGER NOT NULL,created REAL NOT NULL,PRIMARY KEY(pid,created))""")
            db.execute("""CREATE TABLE IF NOT EXISTS launch_group_roots(
                pid INTEGER NOT NULL,created REAL NOT NULL,group_id TEXT,grant_id TEXT NOT NULL,
                PRIMARY KEY(pid,created))""")
            self.recovering={r["id"] for r in db.execute("SELECT id FROM entries WHERE tracked=1 AND ended IS NULL")}
            self._migrate(db)
            owned = {(row[0], row[1]) for row in db.execute("SELECT pid,created FROM entry_processes WHERE ended IS NULL")}
        from portable_console.task_details import TaskDetails
        self.task_details = TaskDetails(store, clock)
        facts = self.scanner.scan()
        self.ignored = {(fact["pid"], fact["created"]) for fact in facts.values() if fact["target"]}-owned
        with store.connect() as db:
            sessions=[dict(r) for r in db.execute("SELECT * FROM usage_sessions WHERE closed=0 AND observer_file IS NOT NULL")]
        for session in sessions:
            self._observe(session)

    def _migrate(self,db):
        now=self.clock()
        for raw in db.execute("SELECT * FROM entries WHERE tracked=1").fetchall():
            row=dict(raw)
            if row["last_seen"] is None:
                row["last_seen"]=row["started"]
                db.execute("UPDATE entries SET last_seen=? WHERE id=?",(row["last_seen"],row["id"]))
            if not db.execute("SELECT 1 FROM entry_intervals WHERE entry_id=?",(row["id"],)).fetchone():
                end=min(row["ended"],row["last_seen"]) if row["ended"] is not None else row["last_seen"]
                end=max(row["started"],min(end if end is not None else row["started"],now))
                db.execute("INSERT INTO entry_intervals VALUES(?,?,?,?,?)",(str(uuid.uuid4()),row["id"],row["started"],end,end))
        # 2.3 records are manual registrations, not observed Fluent sessions.
        # Preserve their original manual accounting and IDs. Missing process
        # evidence must never invent an end or erase the pre-upgrade history.
        # They cannot authorise managed launches; the operator hands them off
        # explicitly before registering a new managed session.
        for raw in db.execute("SELECT * FROM entries WHERE tracked=0 AND ended IS NULL").fetchall():
            row=dict(raw)
            notice="旧版手工登记已保留；原算例归属待核实，请手动结束旧登记后重新登记以启动新任务"
            if notice not in row["note"]:
                note=(row["note"]+"；" if row["note"] else "")+notice
                db.execute("UPDATE entries SET note=? WHERE id=?",(note,row["id"]))
                self.store.audit(db,{**row,"note":note},row["owner"],now,row)
        for entry_id in self.recovering:
            row=dict(db.execute("SELECT * FROM entries WHERE id=?",(entry_id,)).fetchone())
            cutoff=max(row["started"],min(row["last_seen"] or row["started"],now))
            self._close_interval(db,entry_id,cutoff)
            # The operator owns this switch. Reconnecting the observer may
            # freeze accounting, but does not log the person out of Windows.
            db.execute("UPDATE entries SET note=? WHERE id=?",("服务重新连接；未知间隔不计时，正在核实原任务",entry_id))
            db.execute("UPDATE usage_sessions SET state='unknown',event='service_recovery' WHERE entry_id=? AND closed=0",(entry_id,))
            if not row["session_token"].startswith(self.boot+":"):
                self._end(db,row,cutoff,"Windows 已重启；按最后确认时段封存，实际停止时刻待核实")
                db.execute("UPDATE usage_sessions SET closed=1 WHERE entry_id=?",(entry_id,))

    @staticmethod
    def _close_interval(db,entry_id,end):
        span=db.execute("SELECT * FROM entry_intervals WHERE entry_id=? AND ended IS NULL",(entry_id,)).fetchone()
        if span:
            end=max(span["started"],end)
            db.execute("UPDATE entry_intervals SET ended=?,last_seen=? WHERE id=?",(end,end,span["id"]))
            return end

    def _advance(self,db,row,now,note):
        span=db.execute("SELECT * FROM entry_intervals WHERE entry_id=? AND ended IS NULL",(row["id"],)).fetchone()
        if span:
            now=max(now,span["started"],span["last_seen"])
            db.execute("UPDATE entry_intervals SET last_seen=? WHERE id=?",(now,span["id"]))
        else:
            db.execute("INSERT INTO entry_intervals VALUES(?,?,?,NULL,?)",(str(uuid.uuid4()),row["id"],now,now))
        db.execute("UPDATE entries SET ended=NULL,last_seen=?,note=? WHERE id=?",(now,note,row["id"]))

    def _observe(self,session):
        if session["id"] in self.observers or not session["observer_file"]:
            return
        observer=self.observer_factory(session["id"],session["observer_file"],self.notifications.put,
            clock=self.clock,endpoint_validator=self._validate_endpoint)
        self.observers[session["id"]]=observer
        observer.start()

    def _validate_endpoint(self,session_id,host,port):
        try:
            address=ipaddress.ip_address("127.0.0.1" if host=="localhost" else host)
            if not address.is_loopback or type(port) is not int or not 1<=port<=65535:
                return False
        except (ValueError,TypeError):
            return False
        with self.lock:
            with self.store.connect() as db:
                session=db.execute("SELECT * FROM usage_sessions WHERE id=? AND closed=0",(session_id,)).fetchone()
            if not session:
                return False
            try:
                key=session["group_id"] or session["entry_id"]
                with self.store.connect() as db:
                    if session["group_id"] and not db.execute(
                            "SELECT 1 FROM launch_process_groups WHERE group_id=? AND entry_id=?",
                            (session["group_id"],session["entry_id"])).fetchone():
                        return False
                members={(p["pid"],p["created"]) for p in self.groups.members(key)}
                if not session["group_id"]:
                    # A legacy outer Job can contain explicitly separated new
                    # inner Jobs. Its retained observer must not bind one of
                    # their listeners, even before a poll persists that PID.
                    with self.store.connect() as db:
                        inner=[r[0] for r in db.execute("""SELECT DISTINCT g.group_id FROM launch_process_groups g
                            WHERE g.entry_id=? AND (EXISTS(SELECT 1 FROM process_group_members m
                                JOIN entry_processes p ON p.pid=m.pid AND p.created=m.created
                                WHERE m.group_id=g.group_id AND p.ended IS NULL)
                                OR EXISTS(SELECT 1 FROM usage_sessions s WHERE s.group_id=g.group_id AND s.closed=0))""",
                            (session["entry_id"],))]
                    for group_id in inner:
                        if hasattr(self.groups,"exists") and not self.groups.exists(group_id):
                            return False
                        members.difference_update((p["pid"],p["created"]) for p in self.groups.members(group_id))
                for connection in psutil.net_connections(kind="tcp"):
                    if connection.status==psutil.CONN_LISTEN and connection.laddr.port==port and connection.pid:
                        try:
                            listener=ipaddress.ip_address(connection.laddr.ip)
                        except ValueError:
                            continue
                        # A same-port listener on another local address proves
                        # nothing about this endpoint. Wildcards cover only the
                        # same address family; IPv6 dual-stack mode is unknown.
                        if listener!=address and not (listener.is_unspecified and listener.version==address.version):
                            continue
                        process=psutil.Process(connection.pid)
                        if (process.pid,process.create_time()) in members:
                            with self.store.connect() as db:
                                db.execute("UPDATE usage_sessions SET server_pid=?,server_created=? WHERE id=?",(process.pid,process.create_time(),session_id))
                            return True
            except (psutil.Error,OSError,RuntimeError):
                return False
            return False

    def _events(self):
        while not self.notifications.empty():
            event=self.notifications.get()
            if not isinstance(event,dict) or event.get("state") not in ("running","paused","stopped","unknown"):
                continue
            with self.store.connect() as db:
                session=db.execute("SELECT * FROM usage_sessions WHERE id=? AND closed=0",(event.get("session_id"),)).fetchone()
                if not session:
                    continue
                now=event.get("observed_at",self.clock())
                if not isinstance(now,(float,int)) or not math.isfinite(now):
                    continue
                row=dict(db.execute("SELECT * FROM entries WHERE id=?",(session["entry_id"],)).fetchone())
                now=max(row["started"],min(now,self.clock()))
                if now<session["observed_at"]:
                    continue
                db.execute("UPDATE usage_sessions SET state=?,observed_at=?,event=?,ever_running=MAX(ever_running,?) WHERE id=?",(event["state"],now,event.get("event",""),int(event["state"]=="running"),session["id"]))
                if event["state"]=="running":
                    self._advance(db,row,now,"原算例正在计算；按原使用人记录实际时段")
                elif not db.execute("SELECT 1 FROM usage_sessions WHERE entry_id=? AND closed=0 AND state='running' LIMIT 1",(row["id"],)).fetchone():
                    # Consume every boundary before the next queued event can
                    # resume this entry. Another running session covers the same
                    # student's server time and keeps the aggregate span open.
                    preparing=event["state"]=="unknown" and self._preparing(db,row)
                    if not preparing:
                        confirmed_end=event["state"] in ("paused","stopped") and (session["state"]=="running" or self._preparing(db,row))
                        cutoff=now if confirmed_end else min(now,row["last_seen"] or row["started"])
                        closed=self._close_interval(db,row["id"],cutoff)
                        if closed is not None:
                            db.execute("UPDATE entries SET last_seen=? WHERE id=?",(closed,row["id"]))
                self.on_change()

    @staticmethod
    def _preparing(db,row):
        # Before the first calculation, registration includes case preparation.
        # Once calculation was positively seen, loss of observation must never
        # turn back into chargeable preparation. A closed interval (including
        # service recovery before the first run) also needs fresh running
        # evidence; a retained manual registration alone cannot reopen it.
        return bool(row["control_active"] and db.execute(
            "SELECT 1 FROM entry_intervals WHERE entry_id=? AND ended IS NULL LIMIT 1",(row["id"],)).fetchone() and not db.execute(
            "SELECT 1 FROM usage_sessions WHERE entry_id=? AND ever_running=1 LIMIT 1",(row["id"],)).fetchone())

    def close(self):
        for observer in self.observers.values():
            observer.stop()
        self.groups.close()

    def rows(self):
        with self.store.connect() as db:
            return [dict(row) for row in db.execute("SELECT * FROM entries WHERE tracked=1 AND ended IS NULL")]

    @staticmethod
    def identity(row):
        boot, session, auth = row["session_token"].split(":", 2)
        return row["owner"].casefold(), int(session), auth

    def controlled(self, owner, token):
        return next((row for row in self.rows() if row["control_active"] and row["owner"].casefold() == owner.casefold()
                     and row["session_token"] == token), None)

    @staticmethod
    def _group_ancestors(group_id,entry_id,groups,legacy):
        parents,visited,current=[],{group_id},group_id
        while current:
            group=groups.get(current)
            if not group or group["entry_id"]!=entry_id:
                return None
            parent=group.get("parent_group_id")
            if not parent:
                return parents
            if parent in visited:
                return None
            visited.add(parent)
            parents.append(parent)
            if parent==entry_id and entry_id in legacy:
                return parents
            ancestor=groups.get(parent)
            if not ancestor or ancestor["entry_id"]!=entry_id or ntpath.basename(ancestor["target"]).casefold() not in ("runwb2.exe","ansyswbu.exe"):
                return None
            current=parent
        return parents

    def parent_registration(self, client_pid, owner, token):
        if not client_pid:
            return None
        try:
            caller=psutil.Process(client_pid)
            chain=[caller,*caller.parents()[:8]]
            identities=[(process,process.pid,process.create_time()) for process in chain]
            with self.store.connect() as db:
                entries={r["id"]:dict(r) for r in db.execute("SELECT * FROM entries WHERE session_token=?",(token,))
                    if r["owner"].casefold()==owner.casefold()}
                groups={r["group_id"]:dict(r) for r in db.execute("SELECT * FROM launch_process_groups")}
                legacy={r[0] for r in db.execute("SELECT entry_id FROM ownership_groups")}
                anchors=[]
                for index,(_,pid,created) in enumerate(identities):
                    row=db.execute("""SELECT p.entry_id,m.group_id FROM entry_processes p
                        LEFT JOIN process_group_members m ON m.pid=p.pid AND m.created=p.created
                        WHERE p.pid=? AND p.created=? AND p.ended IS NULL""",(pid,created)).fetchone()
                    if row and row["entry_id"] in entries:
                        anchors.append((index,row["entry_id"],row["group_id"]))
            # Native inner membership wins over a farther saved Workbench or
            # batch ancestor. Query every applicable group before choosing.
            native,candidates,failed={},[],set()
            for group in [*groups.values(),*({"entry_id":entry_id,"group_id":None} for entry_id in legacy)]:
                entry_id,group_id=group["entry_id"],group["group_id"]
                if entry_id not in entries:
                    continue
                key=group_id or entry_id
                parents=self._group_ancestors(group_id,entry_id,groups,legacy) if group_id else []
                try:
                    if parents is None or (hasattr(self.groups,"exists") and not self.groups.exists(key)):
                        raise RuntimeError("Original ownership group is unavailable")
                    members={(p["pid"],p["created"]) for p in self.groups.members(key)}
                except (RuntimeError,OSError):
                    failed.add(key)
                    continue
                native[key]=members
                match=next((index for index,(_,pid,created) in enumerate(identities) if (pid,created) in members),None)
                if match is not None:
                    target=group.get("target")
                    if group_id and not target:
                        failed.add(key)
                        continue
                    if not group_id:
                        named=[process.name() for process,pid,created in identities if (pid,created) in members and hasattr(process,"name")]
                        target=next((name for name in named if ntpath.basename(name).casefold() in ("fluent.exe","runwb2.exe","ansyswbu.exe")),named[0] if named else "")
                    candidates.append((match,-len(parents),key,entry_id,group_id,target,parents))
            for index,entry_id,group_id in anchors:
                key=group_id or entry_id
                if key in failed or (group_id and (identities[index][1],identities[index][2]) not in native.get(key,set())):
                    return {**entries[entry_id],"_launch_group_unavailable":True}
            if candidates:
                candidates.sort(key=lambda item:item[:3])
                distance,_,key,entry_id,group_id,target,parents=candidates[0]
                for other in candidates[1:]:
                    if other[0]==distance and other[2] not in parents:
                        return {**entries[entry_id],"_launch_group_unavailable":True}
                return {**entries[entry_id],"_launch_group_id":group_id,
                    "_launch_group_legacy":group_id is None,"_launch_group_target":target}
            # Non-Job batch lifetime anchors retain only the original person's
            # authorization; the next independent root receives a new group.
            return dict(entries[anchors[0][1]]) if anchors else None
        except psutil.Error:
            return None

    def grant(self, owner, token, target, row=None):
        row = row or self.controlled(owner, token)
        if not row:
            return None
        if row.get("_launch_group_unavailable"):
            raise ValueError("原启动链进程组暂时无法核实，请稍后重试；未改变已有计算")
        inherited=row.get("_launch_group_id")
        legacy=bool(row.get("_launch_group_legacy"))
        parent_group_id=None
        parent_target=ntpath.basename(row.get("_launch_group_target") or "").casefold()
        if ntpath.basename(target).casefold()=="fluent.exe" and parent_target in ("runwb2.exe","ansyswbu.exe"):
            parent_group_id=inherited or (row["id"] if legacy else None)
            inherited,legacy=None,False
        group_id=inherited or (None if legacy else "session:"+uuid.uuid4().hex)
        grant_id, now = uuid.uuid4().hex, self.clock()
        with self.store.connect() as db:
            db.execute("DELETE FROM launch_grants WHERE expires<?", (now,))
            db.execute("INSERT INTO launch_grants(grant_id,entry_id,owner,session_token,target,issued,expires,used,group_id,parent_group_id) VALUES(?,?,?,?,?,?,?,0,?,?)", (grant_id, row["id"], owner, token, target, now, now+180,group_id,parent_group_id))
        return grant_id

    def valid_grant(self, grant_id, owner, token):
        with self.store.connect() as db:
            row = db.execute("SELECT * FROM launch_grants WHERE grant_id=? AND expires>=? AND used=0", (grant_id, self.clock())).fetchone()
        return dict(row) if row and row["owner"].casefold() == owner.casefold() and row["session_token"] == token else None

    def observation_plan(self,grant_id,owner,token,arguments,client_pid):
        grant=self.valid_grant(grant_id,owner,token)
        if not grant:
            raise ValueError("启动登记已失效")
        if arguments is None:
            return None
        if not isinstance(arguments,list) or not arguments or any(not isinstance(a,str) for a in arguments):
            raise ValueError("启动参数格式不正确")
        from portable_console.launch_observation import plan
        observation=plan(grant["target"],arguments,grant_id,client_pid)
        if (ntpath.basename(grant["target"]).casefold()=="fluent.exe" and observation is None
                and grant.get("group_id")):
            with self.store.connect() as db:
                inherited=db.execute("SELECT 1 FROM launch_process_groups WHERE group_id=? AND entry_id=?",
                    (grant["group_id"],grant["entry_id"])).fetchone()
            if not inherited:
                raise ValueError("内部 Fluent 节点缺少已核实的原启动链，未单独建立归属")
        if observation and observation.get("available"):
            observation["launch_arguments"]=[*arguments,*(["-sifile="+observation["server_info_file"]] if observation.get("added") else [])]
        with self.store.connect() as db:
            db.execute("UPDATE launch_grants SET observation_json=? WHERE grant_id=?",(json.dumps(observation) if observation is not None else None,grant_id))
        return observation

    def attach(self, grant_id, owner, token, pid, created, client_pid):
        with self.lock:
            grant = self.valid_grant(grant_id, owner, token)
            if not grant:
                raise ValueError("启动登记已失效，请重新登记后启动")
            if type(pid) is not int or not isinstance(created, (int, float)) or not client_pid:
                raise ValueError("启动进程信息不正确")
            process = psutil.Process(pid)
            if process.create_time() != created or created < grant["issued"] or process.ppid() != client_pid:
                raise ValueError("启动进程与本次启动登记不一致")
            from portable_console.gate import normalize
            if normalize(process.exe()) != normalize(grant["target"]):
                raise ValueError("实际启动程序与门禁授权目标不一致")
            with self.store.connect() as db:
                row = dict(db.execute("SELECT * FROM entries WHERE id=?", (grant["entry_id"],)).fetchone())
            fact = dict(pid=pid, created=created, ppid=client_pid, target=True)
            if self.scanner.identity(fact) != self.identity(row):
                raise ValueError("启动进程不属于登记的 Windows 登录会话")
            with self.store.connect() as db:
                old=db.execute("""SELECT p.entry_id,m.group_id FROM entry_processes p LEFT JOIN process_group_members m
                    ON m.pid=p.pid AND m.created=p.created WHERE p.pid=? AND p.created=?""",(pid,created)).fetchone()
            if old and old["entry_id"]!=row["id"]:
                raise ValueError("此进程已经绑定原使用人，不能重新认领")
            observation=json.loads(grant["observation_json"]) if grant.get("observation_json") else None
            if observation and observation.get("launch_arguments") and process.cmdline()!=observation["launch_arguments"]:
                raise ValueError("实际启动参数与本次签发的观察计划不一致")
            group_id=old["group_id"] if old else grant.get("group_id")
            promoted=False
            old_key=(old["group_id"] or row["id"]) if old else None
            if (old and grant.get("group_id")!=old["group_id"]
                    and grant.get("parent_group_id")==old_key):
                # A suspended, newly authorised Fluent root already inherits its
                # Workbench Job. A poll may persist that outer membership before
                # gate_started reaches us. Only this exact verified new launch
                # can refine that provisional row into its newly issued inner
                # group; an earlier attached/session root is immutable.
                with self.store.connect() as db:
                    outer=db.execute("SELECT * FROM launch_process_groups WHERE group_id=? AND entry_id=?",
                        (old["group_id"],row["id"])).fetchone() if old["group_id"] else db.execute(
                            "SELECT * FROM ownership_groups WHERE entry_id=?",(row["id"],)).fetchone()
                    prior=db.execute("SELECT 1 FROM launch_group_roots WHERE pid=? AND created=?",(pid,created)).fetchone()
                    prior_session=db.execute("""SELECT 1 FROM usage_sessions WHERE
                        (root_pid=? AND root_created=?) OR (server_pid=? AND server_created=?) LIMIT 1""",
                        (pid,created,pid,created)).fetchone()
                    requested=db.execute("SELECT 1 FROM launch_process_groups WHERE group_id=?",(grant.get("group_id"),)).fetchone()
                caller=psutil.Process(client_pid)
                if hasattr(self.groups,"exists") and not self.groups.exists(old_key):
                    raise ValueError("原启动链进程组无法重新连接；未重建或改变已有计算")
                members={(p["pid"],p["created"]) for p in self.groups.members(old_key)}
                workbench=(bool(outer) and ntpath.basename(outer["target"]).casefold() in ("runwb2.exe","ansyswbu.exe")) if old["group_id"] else any(
                    (ancestor.pid,ancestor.create_time()) in members and hasattr(ancestor,"name")
                    and ntpath.basename(ancestor.name()).casefold() in ("runwb2.exe","ansyswbu.exe")
                    for ancestor in [caller,*caller.parents()[:8]])
                if (not outer or not workbench
                        or ntpath.basename(grant["target"]).casefold()!="fluent.exe" or prior or prior_session or requested
                        or (client_pid,caller.create_time()) not in members or (pid,created) not in members):
                    raise ValueError("已有启动归属不能改为另一算例；未改变原进程组")
                group_id,promoted=grant["group_id"],True
            key=group_id or row["id"]
            if group_id:
                with self.store.connect() as db:
                    existing=db.execute("SELECT entry_id FROM launch_process_groups WHERE group_id=?",(group_id,)).fetchone()
                    if existing and existing["entry_id"]!=row["id"]:
                        raise ValueError("此启动组已经绑定原使用人，不能重新认领")
                    if existing and hasattr(self.groups,"exists") and not self.groups.exists(group_id):
                        raise ValueError("原启动链进程组无法重新连接；未重建或改变已有计算")
            else:
                with self.store.connect() as db:
                    legacy=db.execute("SELECT 1 FROM ownership_groups WHERE entry_id=?",(row["id"],)).fetchone()
                if legacy and hasattr(self.groups,"exists") and not self.groups.exists(row["id"]):
                    raise ValueError("原共享进程组无法重新连接；未重建或改变已有计算")
            group_name=self.groups.attach(key,pid,created)
            now = self.clock()
            # Keep batch-controller lifetime evidence for the registration, but
            # only the authorised root is a native member of this new Job.
            facts = [fact, *self.scanner.batch_ancestors(pid, row["started"])]
            with self.store.connect() as db:
                if group_id:
                    db.execute("INSERT OR IGNORE INTO launch_process_groups(group_id,entry_id,group_name,target,parent_group_id) VALUES(?,?,?,?,?)",
                        (group_id,row["id"],group_name,grant["target"],grant.get("parent_group_id")))
                    if promoted:
                        if old["group_id"] is None:
                            changed=db.execute("INSERT OR IGNORE INTO process_group_members VALUES(?,?,?)",(group_id,pid,created)).rowcount
                        else:
                            changed=db.execute("UPDATE process_group_members SET group_id=? WHERE pid=? AND created=? AND group_id=?",
                                (group_id,pid,created,grant["parent_group_id"])).rowcount
                        if changed!=1:
                            raise ValueError("新启动根的暂存归属已经变化，未覆盖已有绑定")
                    else:
                        db.execute("INSERT OR IGNORE INTO process_group_members VALUES(?,?,?)",(group_id,pid,created))
                else:
                    db.execute("INSERT OR REPLACE INTO ownership_groups VALUES(?,?)",(row["id"],group_name))
                for item in facts:
                    if self.scanner.identity(item) != self.identity(row):
                        continue
                    self.ignored.discard((item["pid"], item["created"]))
                    db.execute("INSERT OR IGNORE INTO entry_processes VALUES(?,?,?,?,NULL)",
                               (row["id"], item["pid"], item["created"], now))
                db.execute("UPDATE launch_grants SET used=1,group_id=? WHERE grant_id=?", (group_id,grant_id))
                db.execute("INSERT OR IGNORE INTO launch_group_roots(pid,created,group_id,grant_id) VALUES(?,?,?,?)",
                    (pid,created,group_id,grant_id))
                session=None
                if observation is not None:
                    path=observation.get("server_info_file") if observation.get("available") else None
                    db.execute("INSERT INTO usage_sessions(id,entry_id,root_pid,root_created,observer_file,state,observed_at,event,group_id) VALUES(?,?,?,?,?,'unknown',?,'awaiting_observation',?)",
                        (grant_id,row["id"],pid,created,path,now,group_id))
                    session=dict(db.execute("SELECT * FROM usage_sessions WHERE id=?",(grant_id,)).fetchone())
            if session:
                self._observe(session)
            try:
                self.task_details.attach(grant_id, row["id"], process, grant["target"], now)
            except Exception:
                # Session labels are auxiliary. A metadata/export failure must
                # never turn an otherwise verified launch into a denied launch.
                logging.exception("辅助任务明细绑定失败；原登记与进程绑定保持有效")
            return {"tracked": True, "entry_id": row["id"]}

    def tick(self, force=False):
        with self.lock:
            if not force and time.monotonic()-self.last_scan < .75:
                return
            self.last_scan = time.monotonic()
            facts = self.scanner.scan()
            now = self.clock()
            with self.store.connect() as db:
                tracked = {(row["pid"], row["created"]): dict(row) for row in db.execute("SELECT * FROM entry_processes WHERE ended IS NULL")}
                ownership={r[0] for r in db.execute("SELECT DISTINCT entry_id FROM entry_processes WHERE ended IS NULL")}
                ownership.update(r[0] for r in db.execute("SELECT DISTINCT entry_id FROM usage_sessions WHERE closed=0"))
                expected_groups={r[0] for r in db.execute("SELECT entry_id FROM ownership_groups")}
                memberships={(r["pid"],r["created"]):r["group_id"] for r in db.execute("SELECT * FROM process_group_members")}
                group_rows={r["group_id"]:dict(r) for r in db.execute("SELECT * FROM launch_process_groups")}
                sessions=[dict(r) for r in db.execute("SELECT * FROM usage_sessions WHERE closed=0")]
            # Each descriptor is an independent native Job. NULL remains the
            # original shared entry Job, without inventing finer old ownership.
            descriptors={(p["entry_id"],memberships.get(identity)) for identity,p in tracked.items()}
            descriptors.update((s["entry_id"],s["group_id"]) for s in sessions)
            uncertain_groups=set()
            uncertain_entries=set()
            def lineage(group_id,entry_id):
                return self._group_ancestors(group_id,entry_id,group_rows,expected_groups)
            lineages={(entry_id,group_id):lineage(group_id,entry_id) if group_id else []
                for entry_id,group_id in descriptors}
            def descendant(child,parent,entry_id):
                parents=lineage(child,entry_id)
                return parents is not None and parent in parents
            ordered=sorted(descriptors,key=lambda item:(-len(lineages[item] or []),item[0],item[1] or ""))
            # Membership was established before the authorised root executed.
            # Never adopt a new root merely because somebody is now registered.
            for entry_id,group_id in ordered:
                descriptor=(entry_id,group_id)
                native_key=group_id or entry_id
                try:
                    if group_id and (group_id not in group_rows or group_rows[group_id]["entry_id"]!=entry_id):
                        raise RuntimeError("Session ownership group does not match its registration")
                    if lineages[descriptor] is None:
                        raise RuntimeError("Nested process group ancestry cannot be verified")
                    expected=bool(group_id) or entry_id in expected_groups
                    if expected and hasattr(self.groups,"exists") and not self.groups.exists(native_key):
                        raise RuntimeError("Previously verified process group cannot be reopened")
                    members=self.groups.members(native_key)
                except (RuntimeError,OSError):
                    uncertain_groups.add(descriptor)
                    members=[]
                for member in members:
                    key=(member["pid"],member["created"])
                    existing=tracked.get(key)
                    bound_group=memberships.get(key)
                    if existing and existing["entry_id"]!=entry_id:
                        uncertain_groups.add(descriptor)
                        uncertain_entries.add(existing["entry_id"])
                        continue
                    if group_id is not None and bound_group is not None and bound_group!=group_id:
                        if descendant(bound_group,native_key,entry_id):
                            continue
                        uncertain_groups.add(descriptor)
                        uncertain_groups.add((entry_id,bound_group))
                        continue
                    if group_id is None and bound_group is not None:
                        if descendant(bound_group,native_key,entry_id):
                            continue
                        uncertain_groups.add(descriptor)
                        uncertain_groups.add((entry_id,bound_group))
                        continue
                    if existing and group_id is not None and bound_group!=group_id:
                        uncertain_groups.add(descriptor)
                        uncertain_groups.add((entry_id,bound_group))
                        continue
                    if not existing:
                        if any(other_entry==entry_id and other_group and descendant(other_group,native_key,entry_id)
                               for other_entry,other_group in uncertain_groups):
                            # A failed inner query cannot make its unseen child
                            # become an outer Job's newly claimed process.
                            uncertain_groups.add(descriptor)
                            continue
                        process=dict(entry_id=entry_id,pid=member["pid"],created=member["created"],last_seen=now,ended=None)
                        with self.store.connect() as db:
                            old=db.execute("SELECT entry_id FROM entry_processes WHERE pid=? AND created=?",key).fetchone()
                            if old and (old["entry_id"]!=entry_id or (group_id is not None and bound_group!=group_id)):
                                uncertain_groups.add(descriptor)
                                uncertain_entries.add(old["entry_id"])
                                continue
                            db.execute("INSERT OR IGNORE INTO entry_processes VALUES(:entry_id,:pid,:created,:last_seen,:ended)",process)
                            if group_id is not None:
                                db.execute("INSERT OR IGNORE INTO process_group_members VALUES(?,?,?)",(group_id,*key))
                                memberships[key]=group_id
                        tracked[key]=process
            self._events()
            rows={row["id"]:row for row in self.rows() if row["session_token"].startswith(self.boot+":")}
            # Keep ownership evidence even when a calculation is settled but its
            # GUI is retained. A subsequent run keeps the original student.
            all_entries=ownership | set(rows)
            alive_by_entry={entry_id:[] for entry_id in all_entries}
            alive_by_group={descriptor:[] for descriptor in descriptors}
            unknown_by_group={descriptor:descriptor in uncertain_groups for descriptor in descriptors}
            unknown_by_entry={entry_id:entry_id in uncertain_entries for entry_id in all_entries}
            for entry_id in all_entries:
                processes=[p for p in tracked.values() if p["entry_id"]==entry_id]
                with self.store.connect() as db:
                    for process in processes:
                        descriptor=(entry_id,memberships.get((process["pid"],process["created"])))
                        fact=facts.get(process["pid"])
                        state="alive" if fact and fact["created"]==process["created"] else self.scanner.state(process["pid"],process["created"])
                        if state=="unknown":
                            unknown_by_group[descriptor]=True
                        elif state=="alive":
                            alive_by_entry[entry_id].append(process)
                            alive_by_group.setdefault(descriptor,[]).append(process)
                            db.execute("UPDATE entry_processes SET last_seen=? WHERE pid=? AND created=?",(now,process["pid"],process["created"]))
                        else:
                            end=process["last_seen"] if entry_id in self.recovering else now
                            db.execute("UPDATE entry_processes SET ended=? WHERE pid=? AND created=?",(end,process["pid"],process["created"]))
            for entry_id,group_id in uncertain_groups:
                unknown_by_group[(entry_id,group_id)]=True
            for (entry_id,_),unknown in unknown_by_group.items():
                unknown_by_entry[entry_id]=unknown_by_entry.get(entry_id,False) or unknown
            with self.store.connect() as db:
                for session in sessions:
                    descriptor=(session["entry_id"],session["group_id"])
                    if not alive_by_group.get(descriptor) and not unknown_by_group.get(descriptor,False):
                        db.execute("UPDATE usage_sessions SET closed=1,state='stopped',event='process_exit',observed_at=? WHERE id=? AND closed=0",(now,session["id"]))
            with self.store.connect() as db:
                server_sessions=[dict(r) for r in db.execute("SELECT * FROM usage_sessions WHERE closed=0 AND server_pid IS NOT NULL")]
                for session in server_sessions:
                    if unknown_by_group.get((session["entry_id"],session["group_id"]),False):
                        db.execute("UPDATE usage_sessions SET state='unknown',event='server_identity_unknown' WHERE id=?",(session["id"],))
                        continue
                    fact=facts.get(session["server_pid"])
                    state="alive" if fact and fact["created"]==session["server_created"] else self.scanner.state(session["server_pid"],session["server_created"])
                    if state=="gone":
                        db.execute("UPDATE usage_sessions SET closed=1,state='stopped',event='server_exit',observed_at=? WHERE id=?",(now,session["id"]))
                    elif state=="unknown":
                        db.execute("UPDATE usage_sessions SET state='unknown',event='server_identity_unknown' WHERE id=?",(session["id"],))
            for row in rows.values():
                processes = [p for p in tracked.values() if p["entry_id"] == row["id"]]
                alive=alive_by_entry.get(row["id"],[])
                unknown=unknown_by_entry.get(row["id"],False)
                with self.store.connect() as db:
                    had_process = db.execute("SELECT 1 FROM entry_processes WHERE entry_id=? LIMIT 1", (row["id"],)).fetchone()
                    pending = db.execute("SELECT 1 FROM launch_grants WHERE entry_id=? AND used=0 AND expires>=? LIMIT 1", (row["id"], now)).fetchone()
                    sessions=[dict(r) for r in db.execute("SELECT * FROM usage_sessions WHERE entry_id=?",(row["id"],))]
                    running=[s for s in sessions if s["state"]=="running" and not s["closed"]]
                    all_stopped=bool(sessions) and all(s["state"] in ("stopped","paused") for s in sessions)
                    if unknown:
                        self._close_interval(db,row["id"],row["last_seen"] or row["started"])
                        db.execute("UPDATE entries SET note=? WHERE id=?", ("进程归属待核实；时长截至最后确认观测，没有推算", row["id"]))
                    elif had_process and not alive and not pending:
                        end=(row["last_seen"] or row["started"]) if row["id"] in self.recovering else now
                        note="服务中断期间任务已退出；按最后确认观测封存，真实停止时刻待核实" if row["id"] in self.recovering else "原使用人的任务进程已退出，停止计时；不要求求解成功"
                        self._settle(db,row,end,note)
                    elif all_stopped and not pending:
                        end=max(s["observed_at"] for s in sessions)
                        self._settle(db,row,end,"Fluent 已确认停算或暂停；本段计时已结束，操作登记由人员手动结束")
                    elif running:
                        self._advance(db,row,now,"原算例正在计算；按原使用人记录实际时段")
                    elif sessions and self._preparing(db,row):
                        self._advance(db,row,now,"正在登记准备算例；尚未收到计算开始事件")
                    elif sessions:
                        self._close_interval(db,row["id"],row["last_seen"] or row["started"])
                        db.execute("UPDATE entries SET note=? WHERE id=?",("计算状态待核实，未追加未知时长",row["id"]))
                    elif row["control_active"]:
                        self._advance(db,row,now,"正在登记操作；按实际使用时间记录")
                    elif alive:
                        ansys=any(re.fullmatch(r"(?:fluent|fl|fl\d+|fl_mpi\d+|cx\d+|runwb2|ansyswbu)\.exe",facts.get(p["pid"],{}).get("name",""),re.I) for p in alive)
                        if ansys:
                            self._close_interval(db,row["id"],row["last_seen"] or row["started"])
                            db.execute("UPDATE entries SET note=? WHERE id=?",("已交接；旧启动方式缺少停算状态，时长截至最后确认观测",row["id"]))
                        else:
                            self._advance(db,row,now,"已让出操作；已绑定的原任务仍在运行")
                    elif not had_process and not alive and not row["control_active"] and not pending:
                        self._end(db, row, row["last_seen"] or row["started"], "已让出操作，未发现后续计算；按最后实际登记时间结算")
            self.recovering.clear()
            try:
                self.task_details.sync(facts)
            except Exception:
                logging.exception("辅助任务明细同步失败；原登记计时不受影响")

    def _end(self, db, row, now, note):
        now=max(row["started"],min(now if now is not None else row["started"],self.clock()))
        before = dict(row)
        row = {**row, "ended": now, "last_seen": now, "control_active": 0, "note": note}
        self._close_interval(db,row["id"],now)
        db.execute("UPDATE entries SET ended=?,last_seen=?,control_active=0,note=? WHERE id=?", (now, now, note, row["id"]))
        self.store.audit(db, row, row["owner"], now, before)
        self.on_change()
        return row

    def _settle(self, db, row, now, note):
        """Close computation time without releasing a manually held registration.

        ``ended`` is also used by the UI and gate to find the current operator,
        so it must stay NULL until that operator explicitly releases control.
        The closed interval, rather than this outer record, is the accounting
        boundary. Retained Fluent sessions keep their immutable ownership and
        may later open another interval for the same original student.
        """
        now=max(row["started"],min(now,self.clock()))
        closed=self._close_interval(db,row["id"],now)
        cutoff=closed if closed is not None else row["last_seen"] or row["started"]
        if not row["control_active"]:
            return self._end(db,row,cutoff,note)
        before=dict(row)
        row={**row,"ended":None,"last_seen":cutoff,"note":note}
        db.execute("UPDATE entries SET ended=NULL,last_seen=?,note=? WHERE id=?",(cutoff,note,row["id"]))
        if row!=before:
            self.store.audit(db,row,row["owner"],self.clock(),before)
            self.on_change()
        return row

    def start(self, owner, token, student_id, student, purpose):
        with self.lock:
            self.tick(force=True)
            with self.store.connect() as db:
                legacy=any(row["owner"].casefold()==owner.casefold() for row in db.execute(
                    "SELECT owner FROM entries WHERE tracked=0 AND ended IS NULL"))
            if legacy:
                raise ValueError("本 Windows 账号仍有旧版手工登记，请先逐条选择并交接旧登记，再重新登记；已有 Fluent 不会停止")
            if self.controlled(owner, token):
                raise ValueError("本会话已有当前登记，请先点“结束选中使用”让出操作，再由下一位登记")
            return self.store.start(owner, student_id, student, purpose, session_token=token, tracked=True, now=self.clock())

    def legacy_handoff_status(self, owner):
        from portable_console.legacy_handoff import candidates
        with self.store.connect() as db:
            return candidates(db,owner)

    def legacy_handoff(self, entry_id, owner, token):
        """Explicit manual handoff, without ticking or controlling any task.

        A changed login token must not make a same-account 2.3 manual record
        impossible to close. Its original identity remains immutable; this
        exception never applies to a managed or previously linked registration.
        """
        from portable_console.legacy_handoff import HANDOFF_NOTE, require_eligible
        with self.lock:
            with self.store.connect() as db:
                db.execute("BEGIN IMMEDIATE")
                found=db.execute("SELECT * FROM entries WHERE id=?",(entry_id,)).fetchone()
                row=dict(found) if found else None
                require_eligible(db,row,owner)
                now=self.clock()
                if type(now) not in (int,float) or not math.isfinite(now) or now<row["started"]:
                    raise ValueError("当前时间无法用于结束旧版手工登记，未进行交接")
                before=dict(row)
                note=(row["note"]+"；" if row["note"] else "")+HANDOFF_NOTE
                row.update(ended=now,last_seen=now,control_active=0,note=note)
                changed=db.execute("""UPDATE entries SET ended=?,last_seen=?,control_active=0,note=?
                    WHERE id=? AND tracked=0 AND ended IS NULL AND owner=? AND session_token=?""",
                    (now,now,note,entry_id,before["owner"],before["session_token"])).rowcount
                if changed!=1:
                    raise ValueError("旧版手工登记状态已变化，请刷新后重试")
                self.store.audit(db,row,owner,now,before)
            self.on_change()
            return row

    def release(self, entry_id, owner, token):
        with self.lock:
            self.tick(force=True)
            with self.store.connect() as db:
                found = db.execute("SELECT * FROM entries WHERE id=?", (entry_id,)).fetchone()
                if not found or found["owner"].casefold() != owner.casefold() or found["session_token"] != token:
                    raise ValueError("只能结束当前 Windows 登录会话的登记")
                row = dict(found)
                if row["ended"] is not None:
                    raise ValueError("该记录已结束")
                if row["tracked"] and not row["control_active"]:
                    raise ValueError("此登记已让出操作；原计算仍独立计时")
                active = db.execute("SELECT 1 FROM entry_processes WHERE entry_id=? AND ended IS NULL LIMIT 1", (row["id"],)).fetchone()
                pending = db.execute("SELECT 1 FROM launch_grants WHERE entry_id=? AND used=0 AND expires>=? LIMIT 1", (row["id"], self.clock())).fetchone()
                sessions=[dict(r) for r in db.execute("SELECT * FROM usage_sessions WHERE entry_id=?",(row["id"],))]
                if not row["tracked"] and (active or pending or sessions):
                    raise ValueError("旧版手工登记存在无法核实的任务关联，请管理员核对；未结束登记或停止计算")
                if sessions and not pending and all(s["closed"] or s["state"] in ("stopped","paused") for s in sessions):
                    return self._end(db,row,self.clock(),"使用人手动结束操作登记；已停止的计算时段不追加空闲时间"),False
                if active or pending:
                    states=[r[0] for r in db.execute("SELECT state FROM usage_sessions WHERE entry_id=? AND closed=0",(row["id"],))]
                    note="已让出操作；原计算继续按原使用人记录时段" if not states or "running" in states else "已让出操作；计算状态待核实，未追加未知时长"
                    if states and "running" not in states:
                        self._close_interval(db,row["id"],self.clock())
                    row.update(control_active=0,note=note,last_seen=self.clock())
                    db.execute("UPDATE entries SET control_active=0,note=?,last_seen=? WHERE id=?", (row["note"], self.clock(), row["id"]))
                    self.store.audit(db, row, owner, self.clock())
                    return row, True
                return self._end(db, row, self.clock(), "使用人结束登记，记录实际登记起止时间"), False

    def export(self, folder):
        with self.store.connect() as db:
            originals=[dict(row) for row in db.execute("SELECT * FROM entries ORDER BY started DESC")]
            rows=[part for row in originals for part in self.store.interval_rows(db,row)]
        public = [{key: row.get(key) for key in ("id", "student_id", "student", "purpose", "started", "ended", "last_seen", "tracked", "note")} for row in rows]
        payload = {"schema_version": 1, "kind": "registration-usage", "mode": "managed", "server": self.store.meta,
                   "observed_at": self.clock(), "entries": public}
        temporary = folder/"usage-snapshot.tmp"
        temporary.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        temporary.replace(folder/"usage-snapshot.json")
        try:
            with self.lock:
                # Keep a newly verified listener from appearing between the
                # detail deduplication and its complete public snapshot.
                self.task_details.export(folder)
        except Exception:
            # The monthly ledger and its existing reporter must remain usable
            # even when the independent detail file is temporarily locked.
            logging.exception("辅助任务明细输出失败；登记快照已正常输出")

