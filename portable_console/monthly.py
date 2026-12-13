"""Calendar-month settlement at first service tick after midnight UTC+08."""
import json
from datetime import datetime
from pathlib import Path
import time

from local_usage.store import TZ,month_bounds,write_report,stamp


class MonthlyReports:
    def __init__(self,store,folder):
        self.store=store
        self.folder=Path(folder)
        self.last_month=""
        self.last_error=""
        self.generated=""

    def tick(self,now=None,dirty=False):
        now=time.time() if now is None else now
        current=datetime.fromtimestamp(now,TZ).strftime("%Y-%m")
        with self.store.connect() as db:
            db.execute("INSERT OR IGNORE INTO meta(key,value) VALUES('report_start_month',?)",(current,))
            first=db.execute("SELECT value FROM meta WHERE key='report_start_month'").fetchone()[0]
        if current==self.last_month and not dirty and not self.last_error:
            return
        months=set(self.store.past_months(now))
        month=first
        while month<current:
            months.add(month)
            month=datetime.fromtimestamp(month_bounds(month)[1],TZ).strftime("%Y-%m")
        try:
            for month in sorted(months):
                report=self.store.report(month,now)
                write_report(report,self.folder/month)
                try:
                    from portable_console.report_chart import save,preview_name
                    save(report,self.folder/month/preview_name(report))
                except Exception:
                    # The chart is a convenience; CSV settlement must not depend on it.
                    import logging
                    logging.warning("月报预览图生成失败：%s",month,exc_info=True)
            self.generated=stamp(now)
            self.last_error=""
            self.last_month=current
        except OSError:
            self.last_error="自动月报保存失败（文件被占用、磁盘空间或权限问题），一分钟后重试"
            raise

    def info(self):
        return {"directory":str(self.folder),"last_checked":self.generated,"error":self.last_error,
                "schedule":"北京时间每月1日 00:00 后一分钟内结算上月；关机时下次启动补导出"}
