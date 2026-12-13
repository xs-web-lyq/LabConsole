"""Local authenticated IPC and monthly export; no sockets or HTTP clients."""
import logging
from logging.handlers import RotatingFileHandler
from pathlib import Path
import threading
import time

from agent.ipc import serve
from local_usage.store import Store, parse_stamp, stamp, write_report

PIPE = "LabUsage.Local.v1"


class Service:
    def __init__(self, folder, server_name):
        self.folder = Path(folder)
        self.store = Store(self.folder / "usage.db", server_name)
        self.dirty = threading.Event()
        self.dirty.set()

    def dispatch(self, owner, body):
        if not isinstance(body, dict):
            raise ValueError("请求格式错误")
        action = body.get("action")
        if action == "list":
            rows, active = self.store.listing()
            return dict(owner=owner, entries=rows, active_count=active, server=self.store.meta, now=time.time())
        if action == "start":
            row = self.store.start(owner, body.get("student_id"), body.get("student"), body.get("purpose", ""))
            self.dirty.set()
            return {"entry": row}
        if action == "finish":
            end = parse_stamp(body["end"]) if body.get("end") else None
            row = self.store.finish(body.get("id"), owner, end, body.get("note", ""))
            self.dirty.set()
            return {"entry": row}
        if action == "report":
            month = body.get("month", "")
            if not isinstance(month, str):
                raise ValueError("月份格式不正确")
            report = self.store.report(month)
            if len(report["details"]) > 1500:
                raise ValueError("该月明细超过交互导出上限，请管理员从 ProgramData\\LabUsageLocal\\reports 获取自动报表")
            return {"report": report}
        raise ValueError("不支持的操作")

    def export_due(self):
        now = time.time()
        for month in self.store.past_months(now):
            write_report(self.store.report(month, now), self.folder / "reports" / month)


def handle(service, owner, body, session_id=None):
    return service.dispatch(owner, body)


def run(folder, server_name, pipe=PIPE):
    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(level=logging.INFO, handlers=[RotatingFileHandler(folder / "local.log", maxBytes=512*1024, backupCount=2, encoding="utf-8")])
    service = Service(folder, server_name)
    ready = threading.Event()
    thread = threading.Thread(target=serve, args=(service, pipe, ready, handle), daemon=True)
    thread.start()
    if not ready.wait(10):
        raise RuntimeError("本机登记服务未启动，可能已存在同名服务")
    last_day = ""
    while thread.is_alive():
        day = stamp(time.time())[:10]
        if service.dirty.is_set() or day != last_day:
            service.dirty.clear()
            try:
                service.export_due()
                last_day = day
            except Exception:
                service.dirty.set()
                logging.exception("月报生成失败，将于一分钟后重试")
        time.sleep(60)
    raise RuntimeError("本机登记服务意外结束")
