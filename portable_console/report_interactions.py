"""Read-only report navigation, batch diagnostics and explicit bulk claims."""
from datetime import datetime, timedelta
import tkinter as tk
from tkinter import ttk, messagebox
import uuid

from local_usage.store import TZ, stamp
from portable_console import usage_widgets as ui


def adjacent(period, value, delta):
    day=datetime.strptime(value,"%Y-%m" if period=="month" else "%Y-%m-%d")
    if period=="week":
        if day.weekday()!=4:
            raise ValueError()
        return (day+timedelta(days=delta*7)).strftime("%Y-%m-%d")
    year,month=divmod(day.year*12+day.month-1+delta,12)
    return f"{year:04d}-{month+1:02d}"


def open_panel(view,title,width=810,height=450):
    panel=tk.Toplevel(view.window)
    panel.title(title)
    panel.transient(view.window)
    panel.geometry(f"{min(width,panel.winfo_screenwidth()-60)}x{min(height,panel.winfo_screenheight()-100)}")
    panel.configure(bg=ui.WHITE,padx=18,pady=16)
    panel.bind("<Escape>",lambda _:panel.destroy())
    return panel


def describe(view,key):
    row=view.batches[key]
    if "live_instances" not in row:
        return "请更新统计后台以查看采集诊断"
    if not row["live_instances"]:
        return "实例已退出，未核实时段保留" if row.get("pending_review") else "已退出"
    reasons="、".join(row.get("observations") or ["等待可靠求解证据"])
    return f"{row['live_instances']} 个未退出实例 · {reasons}"


def batch_info(view):
    keys=view.batch_tree.selection()
    if len(keys)!=1 or keys[0] not in view.batches:
        return
    key=keys[0]
    row=view.batches[key]
    panel=open_panel(view,"批次观测详情",620,355)
    ui.label(panel,ui.short_code(key)+"    "+str(row.get("student") or "待认领"),size=15,strong=True).pack(anchor="w")
    for text in (describe(view,key), "开始时间    "+(stamp(row.get("started")) or "—"),
                 "最近状态事件    "+(stamp(row.get("last_seen")) or "—"),
                 "自动观测    %.3f 小时        人工确认    %.3f 小时" %
                 (row.get("automatic_seconds",0)/3600,row.get("manual_seconds",0)/3600),
                 "仅依据求解事件或可核实的连续日志进度计时。进程存在和 CPU 占用不能证明持续求解。"):
        ui.label(panel,text,wraplength=570,justify="left").pack(anchor="w",pady=(10,0))
    ui.button(panel,"关闭",panel.destroy).pack(side="bottom",anchor="e")


class ClaimWindow:
    def __init__(self,view,keys):
        self.keys=tuple(keys)
        self.view=view
        self.window=panel=open_panel(view,"批量认领",610,390)
        ui.label(panel,f"认领所选 {len(keys)} 个批次",size=15,strong=True).pack(anchor="w")
        ui.label(panel,"、".join(ui.short_code(i) for i in keys[:6])+(" …" if len(keys)>6 else ""),
                 color=ui.MUTED,wraplength=555).pack(anchor="w",pady=(6,12))
        self.name=tk.StringVar(master=panel)
        self.number=tk.StringVar(master=panel)
        for title,variable in (("原提交人姓名",self.name),("学号或唯一编号",self.number)):
            ui.label(panel,title,size=10).pack(anchor="w")
            ttk.Entry(panel,textvariable=variable,style="Ledger.TEntry").pack(fill="x",pady=(4,8))
        self.note=tk.StringVar(master=panel,value="只认领本人能核实的批次。保存一条已归档的认领记录，不改变当前登记，不补算缺失时段。关联后不能自行改名。")
        ui.label(panel,textvariable=self.note,color=ui.MUTED,wraplength=548,justify="left").pack(anchor="w",pady=6)
        self.submit_button=ui.button(panel,"核对并认领",self.submit,"Action")
        self.submit_button.pack(side="bottom",anchor="e")
        self.ids={}

    def submit(self):
        name,num=self.name.get().strip(),self.number.get().strip()
        if not name or not num:
            self.note.set("请填写姓名和编号。")
            return
        if not messagebox.askyesno("确认归属",f"将 {len(self.keys)} 个批次归给 {name}（{num}）？同一脚本下后续可识别的任务也将延续该归属。",
                                   default="no",parent=self.window):
            return
        rid=self.ids.setdefault((name,num),uuid.uuid4().hex)
        body=dict(action="solver_claim",batch_ids=list(self.keys),student=name,student_id=num,request_id=rid)
        self.submit_button.configure(state="disabled")
        def done(result):
            if self.window.winfo_exists():
                self.window.destroy()
            self.view.history_loaded=False
            self.view.app.refresh()
            self.view.refresh(reset=True)
        def failed(reason):
            if self.window.winfo_exists():
                self.note.set(str(reason))
                self.submit_button.configure(state="normal")
        if not self.view.request(body,done,True,failed):
            failed("请等当前刷新结束后再确认。")


class ReportDetails:
    def __init__(self,view,row):
        self.view=view
        self.row=row
        self.body=view.report_body.copy()
        self.report=view.preview
        self.offset=0
        panel=self.window=open_panel(view,"求解明细",920,490)
        ui.label(panel,f"{row['student']}   ·   {row['student_id']}    已去重 {row.get('total_hours',0):.3f} 小时",size=13,strong=True).pack(anchor="w")
        ui.label(panel,"明细按证据时段列出。并行或重叠时段不直接相加。",size=9,color=ui.MUTED).pack(anchor="w",pady=(4,12))
        footer=tk.Frame(panel,bg=ui.WHITE)
        footer.pack(side="bottom",fill="x",pady=(12,0))
        self.next=ui.button(footer,"下一页",lambda:self.load(self.offset+100))
        self.prev=ui.button(footer,"上一页",lambda:self.load(self.offset-100))
        self.next.pack(side="right")
        self.prev.pack(side="right",padx=8)
        self.note=tk.StringVar(master=panel)
        ui.label(footer,textvariable=self.note,color=ui.MUTED).pack(side="left")
        self.table=ui.table(panel,(("batch","批次",114),("start","开始时间",171),("end","结束时间",171),
                                   ("source","来源",95),("hours","小时",90)))
        self.load(0)

    def load(self,offset):
        self.prev.configure(state="disabled")
        self.next.configure(state="disabled")
        self.note.set("正在读取…")
        def show(items,count,partial=False):
            if not self.window.winfo_exists():
                return
            self.offset=offset
            ui.reset_table(self.table)
            for i,d in enumerate(items):
                self.table.insert("","end",tags=ui.row_tags(i),values=(
                    ui.short_code(d["batch_id"]),stamp(d["started"]),stamp(d["ended"]),
                    "自动观测" if d["evidence"]=="observed" else "人工确认",f"{d['hours']:.4f}"))
            ui.empty(self.table,None if items else "本期没有已确认的个人求解时段")
            self.prev.configure(state="normal" if offset else "disabled")
            self.next.configure(state="normal" if offset+100<count else "disabled")
            self.note.set(f"共 {count} 条    第 {offset//100+1} 页"+("    当前预览仅提供部分明细，请导出 CSV" if partial else ""))
        student=self.row["student_id"]
        if self.report.get("details_truncated") and self.report.get("detail_pages"):
            def complete(result):
                if not self.window.winfo_exists():
                    return
                if result.get("revision")!=self.report.get("ledger_revision"):
                    self.note.set("账本已更新，请刷新报表后再次查看。")
                    return
                show(result["details"],result["total"])
            def fail(_):
                if self.window.winfo_exists():
                    self.note.set("读取失败，请刷新报表。")
            self.view.request(dict(self.body,detail_ticket=self.report["detail_ticket"],detail_student=student,offset=offset,limit=100),complete,failed=fail)
        else:
            rows=[d for d in self.report.get("details",[]) if d["student_id"]==student]
            show(rows[offset:offset+100],len(rows),self.report.get("details_truncated"))
