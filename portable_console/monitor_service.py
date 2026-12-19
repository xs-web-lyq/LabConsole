"""Production monitoring service. Never participates in solver launch permission."""
from __future__ import annotations

import base64
import json
import logging
from pathlib import Path
import sqlite3
import threading
import time
import uuid
from contextlib import closing

from local_usage.service import Service as LocalService
from portable_console.solver_ledger import BASIS, CAPABILITIES, SolverLedger, period_bounds
from portable_console.version import VERSION


# Expose only these descriptions, never raw observer messages or file paths.
_OBSERVATION = {
    "existing_endpoint_unavailable":"缺少可用事件接口，尚无连续日志进度",
    "instance_identity_unknown":"进程身份待核实",
    "instance_login_identity_conflict":"Windows 登录身份冲突",
    "instance_process_visibility_unknown":"进程状态不可见",
    "process_scan_unavailable":"进程扫描暂不可用",
    "server_info_nonlocal_endpoint":"接口不属于已核实的本机进程",
    "endpoint_identity_unconfirmed":"事件接口身份未核实",
    "server_info_unavailable":"事件接口信息无法读取",
    "server_info_incomplete":"事件接口信息不完整",
    "observer_dependency_unavailable":"事件采集依赖不可用",
    "observer_capacity_unavailable":"事件连接数已满",
    "grpc_unauthenticated":"事件接口认证失败",
    "grpc_permission_denied":"事件接口拒绝访问",
    "grpc_unavailable":"事件接口暂不可用",
    "connect_timeout":"连接事件接口超时",
    "connected_state_unconfirmed":"已连接，等待求解事件",
    "observer_transport_failure":"事件通信异常",
    "event_stream_closed":"事件流中断",
    "calculations_started":"Fluent 开始事件",
    "calculations_resumed":"Fluent 恢复事件",
    "calculations_paused":"Fluent 暂停事件",
    "calculations_ended":"Fluent 结束事件",
    "calculation_progress":"Fluent 求解进度事件",
    "transcript_progress":"自动日志连续进度",
    "transcript_discontinued":"自动日志进度中断，等待新的求解证据",
    "clock_discontinuity":"系统时间不连续",
}


def describe_observations(snapshot):
    result={}
    for item in snapshot.get("instances",[]):
        row=result.setdefault(item.get("batch_id"),dict(live_instances=0,observations=[]))
        if item.get("closed"):
            continue
        row["live_instances"]+=1
        reason=_OBSERVATION.get(item.get("reason"),"等待可靠求解证据")
        if reason not in row["observations"]:
            row["observations"].append(reason)
    return result


def backup_before_migration(folder):
    path=Path(folder)/"usage.db"
    if not path.is_file():
        return None
    with closing(sqlite3.connect(path.resolve().as_uri()+"?mode=ro",uri=True,timeout=3)) as check:
        if check.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='solver_meta'").fetchone():
            if check.execute("SELECT 1 FROM solver_meta WHERE key='effective_from'").fetchone():
                return None
    directory=Path(folder)/"backups"/("monitor-26-"+uuid.uuid4().hex)
    directory.mkdir(parents=True,exist_ok=False)
    target=directory/"usage.db"
    try:
        with closing(sqlite3.connect(path.resolve().as_uri()+"?mode=ro",uri=True,timeout=3)) as source:
            with closing(sqlite3.connect(target)) as destination:
                source.backup(destination)
        return target
    except Exception:
        # A failed protected backup refuses the migration, never a Fluent start.
        raise RuntimeError("FC_MONITOR_BACKUP_FAILED：未迁移登记库，计算不受影响") from None


class MonitorService(LocalService):
    def __init__(self,folder,server_name,boot=None,scanner=None,clock=time.time,observer_factory=None,monitor_factory=None,*,migration=None):
        folder=Path(folder)
        self.migration=migration
        self.imported_rows=None
        if migration:
            from portable_console.live_migration import validate_import
            info=validate_import(folder,migration)
        folder.mkdir(parents=True,exist_ok=True)
        self.backup=backup_before_migration(folder)
        super().__init__(folder,server_name)
        self.clock=clock
        if boot is None:
            from portable_console.boot_identity import windows_boot_guid
            boot="winboot-"+windows_boot_guid()
        self.boot=str(boot)
        self.lock=threading.RLock()
        self.tracker=self  # Legacy IPC lock adapter; no EntriesTracker/Job exists.
        self.ledger=SolverLedger(self.store,self.boot,clock)
        if migration:
            from portable_console.live_migration import finish_import
            self.imported_rows=finish_import(self,info)
            if scanner is None:
                from portable_console.passive_monitor import PassiveScanner
                scanner=PassiveScanner()
        self.last_error=None
        self._last_report=None
        self._last_report_at=None
        self._report_lock=threading.Lock()
        self._downloads={}
        self._previews={}
        if monitor_factory is None:
            from portable_console.passive_monitor import PassiveMonitor
            monitor_factory=PassiveMonitor
        self.controller_seeds=[]
        seeds=self._legacy_seeds(scanner)
        existing=self.ledger.restored_assignments()
        for item in self.controller_seeds:
            bid=item["batch_id"]
            if bid in existing:
                continue
            self.ledger.assign(item["owner"],bid,item["registration_id"],"legacy-"+bid,
                               evidence=item,reason="verified_legacy_controller")
        self.monitor=monitor_factory(self.boot,scanner=scanner,observer_factory=observer_factory,clock=clock,
                                     initial_state=self.ledger.monitor_state(),seed_bindings=seeds)
        if hasattr(self.monitor,"restore_assignments"):
            self.monitor.restore_assignments(self.ledger.restored_assignments(),self.controller_seeds)
        # Establish a baseline before accepting a new declaration. Pre-existing
        # unbound Python/WB windows must not silently become the new person's.
        self.tick()

    def _legacy_seeds(self,scanner=None):
        with self.store.connect() as db:
            tables={r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if "usage_sessions" not in tables and not (self.migration and "entry_processes" in tables):
                return []
            # Only the protected boot marker can establish cross-version boot
            # continuity. No process-name adoption or Job assignment is used.
            prefix=self.boot
            if "console_boot_identity" in tables:
                marker=db.execute("SELECT boot_guid,token_prefix FROM console_boot_identity WHERE singleton=1").fetchone()
                if not marker or self.boot != "winboot-"+marker[0]:
                    return []
                prefix=marker[1]
            elif not any(r[0].startswith(self.boot+":") for r in db.execute("SELECT session_token FROM entries WHERE tracked=1")):
                return []
            columns={r[1] for r in db.execute("PRAGMA table_info(usage_sessions)")}
            seeds=[]
            for session in (db.execute("SELECT * FROM usage_sessions WHERE closed=0") if "usage_sessions" in tables else ()):
                reg=db.execute("SELECT * FROM entries WHERE id=?",(session["entry_id"],)).fetchone()
                if not reg:
                    continue
                server=columns >= {"server_pid","server_created"} and session["server_pid"] is not None
                pid,created=(session["server_pid"],session["server_created"]) if server else (session["root_pid"],session["root_created"])
                if self.migration:
                    from portable_console.live_migration import verified_binding
                    if not verified_binding(scanner,dict(reg),prefix,pid,created):
                        continue
                # Never assign a registration-wide shared Job to each of its
                # independent servers. Only this session's exact saved roots.
                members=[dict(pid=session["root_pid"],created=session["root_created"])]
                if server:
                    members.append(dict(pid=session["server_pid"],created=session["server_created"]))
                seeds.append(dict(pid=pid,created=created,registration_id=reg["id"],owner=reg["owner"],session_token=reg["session_token"],members=members))
            if self.migration:
                from portable_console.live_migration import controller_bindings
                self.controller_seeds=controller_bindings(db,scanner,prefix,self.boot,seeds)
            return seeds

    def tick(self,force=False):
        # Declaration changes and batch discovery share one ordering boundary.
        # This lock can delay this UI only; no Fluent launch waits on the service.
        with self.lock:
            self._tick()

    def _tick(self):
        try:
            events=self.monitor.tick(self.ledger.controls())
            for event in events:
                self.ledger.consume(event)
            self.ledger.save_monitor_state(self.monitor.snapshot_state())
            self.last_error="监控采集暂不可用；计算不受影响" if getattr(self.monitor,"last_error",None) else None
        except Exception:
            # This service never owns a solver handle with control rights.
            self.last_error="监控记录暂不可用；Fluent 和批量计算不受影响"
            logging.exception("FC_PASSIVE_MONITOR_UNAVAILABLE")

    def close(self):
        self.monitor.close()

    def export(self,folder=None):
        try:
            return self.ledger.export(folder or self.folder)
        except Exception:
            self.last_error="用量快照暂未更新；保留上一完整版本，计算不受影响"
            raise

    def export_due(self):
        with self._report_lock:
            now=self.clock()
            week=period_bounds("week",now=now)[0]
            month=period_bounds("month",now=now)[0]
            periods=(week,month)
            # Progress evidence can change every second. Refresh hourly and at
            # calendar boundaries, rather than leaving thousands of bundles/day.
            if (self._last_report_at is not None and self._last_report is not None
                    and periods==self._last_report[:2] and 0<=now-self._last_report_at<3600):
                return
            with self.store.connect() as db:
                revision=self.ledger._revision(db)
            marker=(*periods,revision)
            if marker!=self._last_report:
                # Also refresh historical periods: a late confirmation may fix
                # last week's gap, and an offline service may miss rollover.
                for period in ("week","month"):
                    cursor=min(self.ledger.effective_from,now)
                    while cursor<=now:
                        label,_,end=period_bounds(period,now=cursor)
                        option={"week_ending" if period=="week" else "month":label}
                        self.ledger.export_report(self.folder/"reports",automatic=True,period=period,**option)
                        cursor=end
                self._last_report=marker
            self._last_report_at=now

    def session_token(self,session_id,auth_id):
        if session_id is None or auth_id is None:
            raise ValueError("无法核实当前 Windows 登录会话")
        return f"{self.boot}:{session_id}:{auth_id}"

    def gate_state(self):
        from portable_console.gate import status
        state=status(self.folder.parents[1] if self.migration else self.folder)
        state.pop("launcher",None)
        return {**state,"monitor_only":True,"stale":False}

    @staticmethod
    def _page(body):
        offset,limit=body.get("offset",0),body.get("limit",100)
        if type(offset) is not int or offset<0 or type(limit) is not int or not 1<=limit<=200:
            raise ValueError("分页参数无效")
        return offset,limit

    def dispatch_session(self,owner,body,session_id,auth_id,client_pid=None):
        if not isinstance(body,dict):
            raise ValueError("请求格式不正确")
        token=self.session_token(session_id,auth_id)
        action=body.get("action")
        if action=="upgrade_status":
            return dict(version=VERSION,device_id=self.store.meta["device_id"],capabilities=CAPABILITIES,monitor_only=True,
                        migration=self.migration,imported_rows=self.imported_rows)
        if self.migration:
            from portable_console.live_migration import active_key
            if active_key(self.folder.parents[1])!=self.migration:
                raise ValueError("迁移校验中，请稍后在新窗口登记。")
        # Compatibility replies prevent an old, already-installed IFEO helper
        # from rejecting a new launch during the migration. They confer no OS
        # privilege and do not claim that any solver time has been observed.
        if action in ("gate_context","gate_authorize","gate_validate"):
            return dict(allowed=True,grant=None,observation=None,task={"needs_title":False},monitor_only=True)
        if action=="gate_started":
            return dict(tracked=True,monitor_only=True,attribution="pending_passive_verification")
        if action=="start":
            row=self.ledger.start(owner,token,body.get("student_id"),body.get("student"))
            row.pop("session_token",None)
            self.dirty.set()
            return dict(entry=row)
        if action in ("archive_registration","finish","legacy_handoff"):
            request_id=body.get("request_id") if action=="archive_registration" else body.get("request_id") or uuid.uuid4().hex
            result=self.ledger.archive(body.get("id"),owner,request_id)
            self.dirty.set()
            return result
        if action=="list":
            offset,limit=self._page(body)
            rows=self.ledger.registrations(bool(body.get("include_archived",False)))
            controls=[r for r in self.ledger.controls() if r["owner"].casefold()==owner.casefold()]
            ids=[r["id"] for r in controls]
            rows.sort(key=lambda row:(row["id"] not in ids,-row["started"],row["id"]))
            page=rows[offset:offset+limit]
            # Always retain the current declaration, plus archive actions for
            # this page only. Historical IDs remain usable by the ID endpoint.
            finishable=list(dict.fromkeys([*ids,*[r["id"] for r in page
                if r["owner"].casefold()==owner.casefold() and not r["archived"]]]))
            return dict(owner=owner,observation=self.ledger.observation_counts(),entries=page,total=len(rows),has_more=offset+limit<len(rows),offset=offset,
                        active_count=sum(bool(r["control_active"]) for r in rows),server=self.store.meta,now=self.clock(),
                        current_ids=ids,finishable_ids=finishable,registered=bool(ids),legacy_current_ids=[],legacy_handoff_ids=[],legacy_pending_ids=[],
                        version=VERSION,capabilities=CAPABILITIES,basis=BASIS,gate=self.gate_state(),
                        monthly=dict(directory=str(self.folder/"reports"/"solver"),error=self.last_error),monitor_only=True)
        if action=="solver_list":
            offset,limit=self._page(body)
            archived=bool(body.get("include_archived",False))
            live=bool(body.get("include_live",False))
            rows=self.ledger.batches(archived or live,body.get("entry_id"))
            registrations=[r for r in self.ledger.registrations(True) if r["owner"].casefold()==owner.casefold()]
            controllers=self.monitor.pending_controllers(owner,token) if hasattr(self.monitor,"pending_controllers") else []
            states=describe_observations(self.ledger.monitor_state() or {})
            for row in rows:
                row.update(states.get(row["batch_id"],dict(live_instances=0,observations=[])))
            if live and not archived:
                rows=[row for row in rows if not row.get("archived") or row["live_instances"]]
            if body.get("unassigned_only"):
                rows=[row for row in rows if not row.get("registration_id")]
            rows.sort(key=lambda r:(not r.get("live_instances"),r["state"]!="running",-r["last_seen"],r["batch_id"]))
            return dict(claim_supported=True,version=VERSION,batches=rows[offset:offset+limit],controllers=controllers,registrations=registrations[:200],registrations_total=len(registrations),registrations_truncated=len(registrations)>200,
                        total=len(rows),has_more=offset+limit<len(rows),now=self.clock(),basis=BASIS)
        if action=="solver_claim":
            ids=body.get("batch_ids")
            if not isinstance(ids,list) or not 1<=len(ids)<=100 or any(not isinstance(bid,str) for bid in ids):
                raise ValueError("请选择本页待认领批次")
            with self.lock:
                for bid in ids:
                    if hasattr(self.monitor,"check_assignment"):
                        self.monitor.check_assignment(bid,owner,token)
                result=self.ledger.claim(owner,token,ids,body.get("student_id"),body.get("student"),body.get("request_id"))
                self.dirty.set()
                for bid in ids:
                    for event in self.monitor.confirm_batch(bid,dict(id=result["registration_id"])):
                        self.ledger.consume(event)
                self.ledger.save_monitor_state(self.monitor.snapshot_state())
                return result
        if action=="solver_assign":
            bid=body.get("batch_id")
            if not isinstance(bid,str):
                raise ValueError("请选择脚本或批次")
            evidence=self.monitor.check_assignment(bid,owner,token)
            result=self.ledger.assign(owner,bid,body.get("registration_id"),body.get("request_id"),evidence=evidence)
            self.dirty.set()
            for event in self.monitor.confirm_batch(bid,dict(id=result["registration_id"])):
                self.ledger.consume(event)
            self.ledger.save_monitor_state(self.monitor.snapshot_state())
            return result
        if action=="solver_confirm":
            if body.get("registration_id") and hasattr(self.monitor,"check_assignment"):
                self.monitor.check_assignment(body.get("batch_id"),owner,token)
            result=self.ledger.confirm(owner,body.get("batch_id"),body.get("started"),body.get("ended"),body.get("note"),body.get("request_id"),body.get("registration_id"))
            confirmation=result["confirmation"]
            with self.store.connect() as db:
                row=db.execute("SELECT * FROM entries WHERE id=?",(confirmation["registration_id"],)).fetchone()
            try:
                for event in self.monitor.confirm_batch(confirmation["batch_id"],dict(row)):
                    self.ledger.consume(event)
                self.ledger.save_monitor_state(self.monitor.snapshot_state())
            except Exception:
                logging.exception("FC_PASSIVE_ASSIGNMENT_RETRY")
            self.dirty.set()
            return result
        if action=="solver_csv":
            # The client cannot specify a service-side path. Use only the
            # immutable pair created by this login session's explicit export.
            with self._report_lock:
                ticket=self._downloads.get(body.get("ticket"))
            index,offset=body.get("index"),body.get("offset")
            if (not ticket or ticket[:2]!=(owner,token) or ticket[2]<time.monotonic()
                    or type(index) is not int or index not in (0,1) or type(offset) is not int or offset<0):
                raise ValueError("导出凭据失效，请重新导出")
            with Path(ticket[3][index]).open("rb") as stream:
                size=stream.seek(0,2)
                if offset>size:
                    raise ValueError("CSV 读取位置无效")
                stream.seek(offset)
                data=stream.read(256*1024)
            return dict(content=base64.b64encode(data).decode("ascii"),size=size)
        if action in ("solver_report","solver_export"):
            options=dict(period=body.get("period","week"),month=body.get("month"),week_ending=body.get("week_ending"))
            if action=="solver_export":
                result=self.ledger.export_report(self.folder/"reports",**options)
                key=uuid.uuid4().hex
                with self._report_lock:
                    if len(self._downloads)>=32:
                        self._downloads.pop(next(iter(self._downloads)))
                    self._downloads[key]=(owner,token,time.monotonic()+900,tuple(result["files"]))
                return {**result,"ticket":key}
            if "detail_student" in body:
                offset,limit=self._page(body)
                with self._report_lock:
                    cache=self._previews.get(body.get("detail_ticket"))
                if not cache or cache[:3]!=(owner,token,options) or cache[3]<time.monotonic():
                    raise ValueError("预览已失效，请重新读取报表")
                details=[r for r in cache[5] if r["student_id"]==body["detail_student"]]
                return dict(details=details[offset:offset+limit],total=len(details),revision=cache[4])
            report=self.ledger.report(detail_limit=None,**options)
            rows=report["details"]
            if len(rows)>200:
                report.update(details=rows[:200],details_truncated=True)
                if len(rows)<=25000:
                    key=uuid.uuid4().hex
                    with self._report_lock:
                        if len(self._previews)>=4:
                            self._previews.pop(next(iter(self._previews)))
                        self._previews[key]=(owner,token,options,time.monotonic()+600,report["ledger_revision"],rows)
                    report.update(detail_ticket=key,detail_pages=True)
            summary=report["summary"]
            return dict(report={**report,"summary":summary[:200],"summary_total":len(summary),"summary_truncated":len(summary)>200})
        if action=="task_list":
            # Auxiliary historical snapshot only; never used as the new ledger.
            path=self.folder/"task-snapshot.json"
            if path.is_file() and path.stat().st_size<=1_800_000:
                try:
                    return dict(tasks=json.loads(path.read_text(encoding="utf-8")).get("tasks",[]),auxiliary=True)
                except (OSError,ValueError):
                    pass
            return dict(tasks=[],auxiliary=True)
        return super().dispatch(owner,body)

    def stop_computation(self,owner,token):
        return 0
