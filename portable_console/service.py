import json
import logging
from logging.handlers import RotatingFileHandler
from pathlib import Path
import socket
import threading
import time

from agent.ipc import serve
from local_usage.service import Service as LedgerService
from local_usage.store import stamp
from portable_console.platform import PIPE
from portable_console.version import VERSION
from portable_console.monthly import MonthlyReports
from portable_console.usage import EntriesTracker


class Service(LedgerService):
    def __init__(self, folder, server_name, boot=None, scanner=None, clock=time.time,groups=None,observer_factory=None):
        kernel_boot = None
        if boot is None:
            from portable_console.boot_identity import windows_boot_guid
            kernel_boot = windows_boot_guid()
        super().__init__(folder, server_name)
        if boot is None:
            from portable_console.boot_identity import resolve_boot_prefix
            self.boot = resolve_boot_prefix(self.store, boot_guid=kernel_boot, scanner=scanner, groups=groups)
        else:
            self.boot = str(boot)
        self.monthly=MonthlyReports(self.store,self.folder/"reports")
        self.tracker = EntriesTracker(self.store,self.boot,scanner,clock,self.dirty.set,groups,observer_factory)

    def session_token(self, session_id, auth_id):
        if session_id is None or auth_id is None:
            raise ValueError("无法核实当前 Windows 登录会话")
        return f"{self.boot}:{session_id}:{auth_id}"

    def authorized(self, owner, token):
        with self.store.connect() as db:
            return bool(db.execute("SELECT 1 FROM entries WHERE owner=? COLLATE NOCASE AND session_token=? AND ended IS NULL AND tracked=1 AND control_active=1 LIMIT 1", (owner, token)).fetchone())

    def gate_state(self):
        import os
        import sys
        from portable_console.gate import status
        state = status(self.folder)
        # Rules still pointing at an older support EXE need "修复 / 更新服务".
        launcher = state.pop("launcher", "")
        state["stale"] = bool(getattr(sys, "frozen", False) and state["enabled"] and launcher
                              and os.path.normcase(os.path.abspath(launcher)) != os.path.normcase(os.path.abspath(sys.executable)))
        return state

    def stop_computation(self, owner, token):
        """Compatibility hook: ending a registration never stops computation."""
        return 0

    def dispatch_session(self, owner, body, session_id, auth_id, client_pid=None):
        if not isinstance(body, dict):
            raise ValueError("请求格式不正确")
        token = self.session_token(session_id, auth_id)
        action = body.get("action")
        if action == "upgrade_status":
            # Administrator recovery preflight: no tick or state mutation.
            return {"version": VERSION, "device_id": self.store.meta["device_id"]}
        if action == "legacy_handoff":
            # Explicit manual close only: do not tick and incidentally advance
            # another student's managed intervals while handing off old data.
            if "end" in body or "note" in body:
                raise ValueError("旧版手工登记只能按当前时刻交接，不支持补填或更正")
            row=self.tracker.legacy_handoff(body.get("id"),owner,token)
            row.pop("session_token",None)
            return {"entry":row,"continued":False,"stopped":0}
        if action == "gate_started":
            return self.tracker.attach(body.get("grant"), owner, token, body.get("pid"), body.get("created"), client_pid)
        if action == "gate_validate":
            grant=self.tracker.valid_grant(body.get("grant"),owner,token)
            return {"allowed":bool(grant),"grant":body.get("grant"),
                    "observation":json.loads(grant["observation_json"]) if grant and grant.get("observation_json") else None}
        if action == "gate_context":
            # Read-only preflight: no tick, grant, authorization mutation, or
            # accounting advancement while the student types a task label.
            allowed, target, parent = self.gate_permission(owner, token, body, client_pid)
            registration = parent or self.tracker.controlled(owner, token)
            task = self.tracker.task_details.context(target, body.get("arguments"), client_pid,
                registration["id"] if registration else None) if allowed else {"needs_title": False, "title": None, "task_id": None}
            return {"allowed": bool(allowed), "task": task}
        if action == "task_rename":
            return {"task": self.tracker.task_details.rename(body.get("id"), body.get("title"), owner, token)}
        if action == "task_list":
            return {"tasks": self.tracker.task_details.listing(owner, token)}
        self.tracker.tick()
        if action == "finish" and ("end" in body or "note" in body):
            raise ValueError("不支持补填或更正，只能按当前时间结束正在使用的登记")
        if action == "start":
            row = self.tracker.start(owner, token, body.get("student_id"), body.get("student"), body.get("purpose", ""))
            self.dirty.set()
            return {"entry": row}
        if action == "finish":
            row, continued = self.tracker.release(body.get("id"), owner, token)
            row.pop("session_token", None)
            self.dirty.set()
            return {"entry": row, "continued": continued, "stopped": 0}
        if action == "gate_authorize":
            allowed, target, parent = self.gate_permission(owner, token, body, client_pid)
            title = self.tracker.task_details.title(body.get("task_title"))
            grant = self.tracker.grant(owner, token, target, parent) if allowed else None
            observation=self.tracker.observation_plan(grant,owner,token,body.get("arguments"),client_pid) if grant else None
            if grant:
                registration = parent or self.tracker.controlled(owner, token)
                try:
                    self.tracker.task_details.prepare_grant(grant, target, body.get("arguments"), client_pid,
                        registration["id"], title)
                except Exception:
                    logging.exception("辅助任务名称保存失败；原门禁授权不受影响")
            return {"allowed": bool(allowed and grant), "grant": grant,"observation":observation}
        result = super().dispatch(owner, body)
        if action == "list":
            result["version"] = VERSION
            result["monthly"]=self.monthly.info()
            result["gate"] = self.gate_state()
            result["registered"] = self.authorized(owner, token)
            result["current_ids"] = [row["id"] for row in result["entries"] if row.get("session_token") == token and row["owner"].casefold() == owner.casefold() and row["ended"] is None and (not row["tracked"] or row["control_active"])]
            result["legacy_current_ids"] = [row["id"] for row in result["entries"] if row["id"] in result["current_ids"] and not row["tracked"]]
            result.update(self.tracker.legacy_handoff_status(owner))
            result["finishable_ids"] = [row["id"] for row in result["entries"]
                if row["id"] in result["current_ids"] and row["tracked"]]
            result["finishable_ids"].extend(result["legacy_handoff_ids"])
            # Authentication identifiers are internal and never sent to other students.
            for row in result["entries"]:
                row.pop("session_token", None)
        return result

    def gate_permission(self, owner, token, body, client_pid):
        """One permission rule shared by preflight and actual authorization."""
        from portable_console.gate import normalize
        state = self.gate_state()
        target = normalize(body.get("target", ""))
        parent = self.tracker.parent_registration(client_pid, owner, token)
        allowed = (state["enabled"] and target in [normalize(p) for p in state["targets"]]
                   and (self.authorized(owner, token) or bool(parent)))
        return bool(allowed), target, parent


def handle(service, owner, body, session_id, auth_id, client_pid=None):
    with service.tracker.lock:
        return service.dispatch_session(owner, body, session_id, auth_id, client_pid)


def run(folder, pipe=PIPE, *, migration=None, isolated=False):
    if isolated and not pipe.startswith("LabConsole.Test."):
        raise ValueError("隔离测试仅可使用测试管道")
    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(level=logging.INFO, handlers=[RotatingFileHandler(folder/"console.log", maxBytes=512*1024, backupCount=2, encoding="utf-8")])
    from portable_console.process_access import allow_path_query
    allow_path_query()
    # Historical Service/EntriesTracker remain available to recovery tools and
    # legacy fixtures; only one passive engine writes the production ledger.
    from portable_console.monitor_service import MonitorService
    from portable_console.host_guard import HostGuard
    with HostGuard(folder,pipe):
        # Test hosts must never open an event stream on a real solver.
        class EmptyScanner:
            def scan(self):
                return {}
            def state(self, pid, created):
                return "unknown"
        service = MonitorService(folder, socket.gethostname(), migration=migration,
                                 scanner=EmptyScanner() if isolated else None)
        try:
            ready = threading.Event()
            thread = threading.Thread(target=serve, args=(service, pipe, ready, handle, True, True), daemon=True)
            thread.start()
            if not ready.wait(10):
                raise RuntimeError("本机服务未启动，可能已有另一实例")
            last_report_tick = 0
            last_snapshot_tick = 0
            while thread.is_alive():
                if migration:
                    from portable_console.live_migration import active_key, pending, restart_requested
                    if restart_requested(folder) or (active_key(folder.parents[1]) != migration and not pending(folder)):
                        return
                dirty=service.dirty.is_set()
                service.dirty.clear()
                try:
                    service.tick()
                    if dirty or time.monotonic()-last_snapshot_tick >= 30:
                        service.export(folder)
                        last_snapshot_tick = time.monotonic()
                    if dirty or time.monotonic()-last_report_tick >= 60:
                        service.export_due()
                        last_report_tick = time.monotonic()
                except Exception:
                    service.dirty.set()
                    service.last_error="统计输出暂不可用，保留上一版本；计算不受影响"
                    logging.exception("FC_MONITOR_EXPORT_RETRY：计算不受影响")
                time.sleep(1)
            raise RuntimeError("本机服务意外结束")
        finally:
            service.close()
