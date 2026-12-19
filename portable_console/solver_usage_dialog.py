"""Async local solver history, explicit batch confirmation, and report export.

No solver control, installation, registry action, or direct database access lives
in this view. Every backend request shares ConsoleApp's bounded async transport.
"""
import base64
from datetime import datetime, timedelta
from pathlib import Path
import re
import tkinter as tk
from tkinter import filedialog, messagebox, ttk, font as tkfont
from portable_console import usage_widgets as ui
from portable_console import report_interactions as interactions
import uuid

from local_usage.store import TZ, parse_stamp, stamp


def batch_id(row):
    return row.get("batch_id") or row.get("id") or ""


def period_body(action, period, value):
    """Validate the exact displayed period before reading or exporting it."""
    if period == "month":
        if not isinstance(value, str) or not re.fullmatch(r"20\d\d-(0[1-9]|1[0-2])", value):
            raise ValueError("月份请填写 YYYY-MM。")
        return {"action": action, "period": "month", "month": value}
    if period != "week":
        raise ValueError("请选择周报或月报。")
    try:
        day = datetime.strptime(value, "%Y-%m-%d")
    except (ValueError, TypeError):
        raise ValueError("周报请填写周五截止日期 YYYY-MM-DD。") from None
    if day.weekday() != 4 or not re.fullmatch(r"20\d\d-\d\d-\d\d", value):
        raise ValueError("周报截止日必须是周五；一期为上周六至本周五。")
    return {"action": action, "period": "week", "week_ending": value}


def confirmation_body(batch, registration_id, started, ended, note, request_id):
    """Build an explicit statement, never infer a missing solving interval."""
    begin, finish = parse_stamp(started), parse_stamp(ended)
    if finish <= begin:
        raise ValueError("确认结束时间必须晚于开始时间。")
    note = note.strip()
    if not note or len(note) > 1000 or any(ord(char) < 32 for char in note):
        raise ValueError("请填写核实依据，最长 1000 字，不含换行或控制字符。")
    key = batch_id(batch)
    if not key:
        raise ValueError("批次编号缺失，请刷新后重试。")
    body = {"action": "solver_confirm", "batch_id": key,
            "started": begin, "ended": finish, "note": note, "request_id": request_id}
    if not batch.get("registration_id"):
        if not registration_id:
            raise ValueError("请选择本 Windows 账号的一条原登记，明确这批计算的归属。")
        body["registration_id"] = registration_id
    return body


def elapsed(seconds):
    if not isinstance(seconds, (float,int)):
        return "—"
    minutes, sec = divmod(int(max(0,seconds)),60)
    hours, mins = divmod(minutes,60)
    return f"{hours:02d}:{mins:02d}:{sec:02d}"

def current_friday(now=None):
    now = now or datetime.now(TZ)
    return (now + timedelta(days=(4 - now.weekday()) % 7)).strftime("%Y-%m-%d")


def selected_registration(value, choices):
    """Recent choices are bounded; an older own registration may be entered by ID."""
    value = value.strip()
    return choices.get(value, value)


def open_solver_usage(app):
    previous = getattr(app, "solver_usage_window", None)
    if previous is not None and previous.window.winfo_exists():
        previous.window.deiconify()
        previous.window.lift()
        return previous
    result = SolverUsageWindow(app)
    app.solver_usage_window = result
    return result


class SolverUsageWindow:
    def __init__(self, app):
        self.app = app
        self.busy = False
        self.offset = 0
        self.limit = 100
        self.batches, self.registrations = {}, {}
        self.has_more = False
        self.history_registrations = {}
        self.history_offset, self.history_has_more = 0, False
        self.history_loaded = False
        self.window = window = tk.Toplevel(app.root)
        window.title("历史与报表 · 纯求解统计")
        width = min(1140, max(860, window.winfo_screenwidth()-60))
        height = min(675, max(540, window.winfo_screenheight()-105))
        window.geometry(f"{width}x{height}")
        window.minsize(860, 540)
        window.configure(bg=ui.BG)
        _, self.icons = ui.styles(app.root)
        self.face = tkfont.Font(root=window, font=(ui.FONT, 10))
        self.buttons, self.nav = [], {}
        self.controllers = []
        self.assignment_supported = False
        self.claim_supported = False
        self.entry_filter = None
        self.preview = None
        self.status = tk.StringVar(value="正在读取本机批次…")
        head = tk.Frame(window, bg=ui.WHITE, padx=23)
        head.pack(fill="x")
        ui.tile(head, "\ue9d2", self.icons, ui.WHITE, ui.BLUE, 36).pack(side="left", pady=15, padx=(0,11))
        ui.label(head, "历史与报表", size=16, color=ui.INK, strong=True).pack(side="left")
        tk.Frame(head, bg=ui.LINE, width=1, height=22).pack(side="left", padx=24)
        ui.button(head, "统计说明", self.show_help, "Quiet").pack(side="right")
        tk.Frame(window, bg=ui.LINE, height=1).pack(fill="x")
        panel = tk.Frame(window, bg=ui.BG, padx=22, pady=0)
        panel.pack(fill="both", expand=True, pady=(18,0))
        bottom = tk.Frame(panel, bg=ui.BG)
        bottom.pack(side="bottom", fill="x", pady=(10,12))
        tk.Label(bottom, text="\ue946", font=(self.icons,10), fg=ui.MUTED, bg=ui.BG, bd=0).pack(side="left")
        ui.label(bottom, "北京时间  UTC+8", size=9, color=ui.MUTED, bg=ui.BG).pack(side="right")
        self.status_text = ui.label(bottom, textvariable=self.status, bg=ui.BG, color=ui.MUTED,
                                    size=9, anchor="w", justify="left")
        self.status_text.pack(side="left", fill="x", expand=True, padx=(7,12))
        def wrap_status(event):
            width = max(450, event.width - 3)
            if self.status_text.cget("wraplength") != width:
                self.status_text.configure(wraplength=width)
        self.status_text.bind("<Configure>", wrap_status)
        self.tabs = ttk.Notebook(panel, style="Ledger.TNotebook")
        self.tabs.pack(fill="both", expand=True)
        self.batch_tab, self.history_tab, self.report_tab = [tk.Frame(self.tabs, bg=ui.BG) for _ in range(3)]
        for tab, title in ((self.batch_tab,"批次与待核实"), (self.history_tab,"登记与归档历史"), (self.report_tab,"周报与月报")):
            self.tabs.add(tab, text=title)
            slot = tk.Frame(head, bg=ui.WHITE)
            slot.pack(side="left", fill="y", padx=(0,8))
            line = tk.Frame(slot, height=3, bg=ui.WHITE)
            line.pack(side="bottom", fill="x", padx=10)
            item = ui.button(slot, title, lambda target=tab:self.select_tab(target), "Nav")
            item.pack(expand=True, pady=(3,0))
            self.nav[str(tab)] = (item,line)
        self.build_batches()
        self.build_history()
        self.build_reports()
        self.tabs.bind("<<NotebookTabChanged>>", self.tab_changed)
        self.window.bind("<F5>", self.refresh_current)
        self.tab_changed()
        self.timer = app.root.after(30000, self.auto_refresh)
        def cancel_timer(event):
            if event.widget is window:
                app.root.after_cancel(self.timer)
        window.bind("<Destroy>", cancel_timer, add="+")
        if getattr(app, "solver_mode", False):
            self.refresh()
        else:
            self.status.set("当前后台未提供纯求解统计。请通过旧口径月报预览查看历史。")
            self.set_buttons(False)

    def auto_refresh(self):
        if not self.window.winfo_exists():
            return
        self.timer = self.app.root.after(30000, self.auto_refresh)
        if (not self.busy and not self.app.busy and self.window.winfo_viewable()
                and getattr(self.app,"solver_mode",False) and not getattr(self.app,"awaiting_readback",False)
                and not any(isinstance(w,tk.Toplevel) and w.winfo_viewable() for w in self.window.winfo_children())):
            if self.tabs.select()==str(self.report_tab) and (not self.preview or self.window.focus_get()==self.date):
                return
            self.refresh_current()

    def claim_selected(self):
        keys=self.batch_tree.selection()
        if self.claim_supported and keys and all(k in self.batches and not self.batches[k].get("registration_id") for k in keys):
            self.claim_window=interactions.ClaimWindow(self,keys)

    def show_help(self):
        messagebox.showinfo("统计说明",
            "只计有可靠证据的求解时间，准备、加载和暂停不计时。时长按时、分、秒显示，报表单位为小时。\n\n"
            "同一人在本机重叠的求解时段只计一次。人工确认须有依据，确认记录保留备查。\n\n"
            "关联脚本可让同一脚本后续启动的算例沿用原登记人。候选脚本可能包含与计算无关的程序，请核实后操作。"
            "仅关联批次不会绑定其他脚本。\n\n归档不停止正在运行的计算。", parent=self.window)

    def refresh_current(self, _event=None):
        if self.busy:
            return
        action = {str(self.batch_tab): self.refresh, str(self.history_tab): self.refresh_history,
                  str(self.report_tab): self.load_report}
        action[self.tabs.select()]()

    def action(self, parent, text, command, variant="Outline", side="right"):
        button = ui.button(parent, text, command, variant)
        button.pack(side=side, padx=(8,0) if side=="right" else (0,8))
        self.buttons.append(button)
        return button

    def section(self, parent, title):
        shell = ui.card(parent)
        shell.pack(fill="both", expand=True)
        bar = tk.Frame(shell, bg=ui.WHITE)
        bar.pack(fill="x", padx=17, pady=13)
        ui.label(bar, title, size=12, strong=True, color=ui.INK).pack(side="left", padx=(0,16))
        return shell, bar

    def pager(self, parent, prev, nxt):
        footer = tk.Frame(parent, bg=ui.WHITE)
        footer.pack(side="bottom", fill="x", padx=16, pady=10)
        tk.Frame(parent, bg=ui.LINE, height=1).pack(side="bottom", fill="x")
        forward = self.action(footer, "下一页", nxt)
        back = self.action(footer, "上一页", prev)
        info = ui.label(footer, "正在读取…", size=9, color=ui.MUTED)
        info.pack(side="right", padx=(0,8))
        return footer, info, back, forward

    def build_batches(self):
        self.metrics = ui.metric_row(self.batch_tab, self.icons, (
            ("本页批次", "\ue8b7", ui.BLUE, "#eaf1ff"),
            ("本页求解中", "\ue768", "#008667", "#def8ef"),
            ("本页待核实", "\ue823", "#c5760d", "#fff2dc"),
            ("候选脚本", "\ue943", "#7351cf", "#f1ebff")))
        shell, bar = self.section(self.batch_tab, "批次明细")
        self.include_archived = tk.BooleanVar(value=False)
        check = ttk.Checkbutton(bar, text="包括已归档登记的批次", variable=self.include_archived,
                                style="Ledger.TCheckbutton", command=lambda:self.refresh(reset=True))
        check.pack(side="left")
        self.buttons.append(check)
        self.assign_button = self.action(bar, "关联脚本 / 原登记人", self.assign_owner, "Action")
        self.confirm_button = self.action(bar, "人工确认时段", self.confirm_selected)
        self.action(bar, "刷新", self.refresh)
        footer, self.page_label, self.prev, self.next = self.pager(shell, self.previous_page, self.next_page)
        self.selected_label = ui.label(footer, "选择一个批次查看编号", size=9, color=ui.MUTED)
        self.selected_label.pack(side="left", padx=(0,8))
        self.copy_batch = self.action(footer, "复制批次编号", self.copy_batch_id, "Quiet", "left")
        filters=tk.Frame(shell,bg=ui.WHITE)
        filters.pack(fill="x",padx=16,pady=(0,9))
        self.only_unknown=tk.BooleanVar(value=False)
        self.unknown_toggle=ttk.Checkbutton(filters,text="只看未归属",variable=self.only_unknown,
            style="Ledger.TCheckbutton",command=lambda:self.refresh(reset=True))
        self.claim_button=self.action(filters,"认领所选",self.claim_selected,"Action")
        self.detail_button=self.action(filters,"查看诊断",lambda:interactions.batch_info(self))
        self.clear_filter=ui.button(filters,"全部登记",self.all_batches,"Quiet")
        self.batch_tree = ui.table(shell, (("#0","运行状态",116), ("batch","批次",119),
            ("student","使用人",110), ("automatic","自动观测",91), ("manual","人工确认",91),
            ("started","开始时间",150), ("observed","最后观测",150)), indicators=True)
        ui.search(filters,self.batch_tree)
        self.unknown_toggle.pack(side="left",padx=8)
        self.buttons.append(self.unknown_toggle)
        self.batch_tree.configure(selectmode="extended")
        self.batch_tree.bind("<Double-1>",lambda e:interactions.batch_info(self) if self.batch_tree.identify_row(e.y) else None)
        self.batch_tree.bind("<Return>",lambda _:interactions.batch_info(self))
        self.batch_tree.bind("<<TreeviewSelect>>", self.sync_actions)
        self.batch_tree.bind("<Control-c>", self.copy_batch_id)
        ui.empty(self.batch_tree, "正在读取批次…")

    def build_history(self):
        shell, bar = self.section(self.history_tab, "登记历史")
        ui.label(bar, "归档后，已有任务继续运行", size=9, color=ui.MUTED).pack(side="left")
        self.archive_button = self.action(bar, "结束并归档选中登记", self.archive_selected, "Action")
        self.copy_history = self.action(bar, "复制登记编号", self.copy_registration_id)
        self.action(bar, "刷新", self.refresh_history)
        footer, self.history_page_label, self.hist_prev, self.hist_next = self.pager(
            shell, self.previous_history_page, self.next_history_page)
        self.history_hint = ui.label(footer, "仅可归档本 Windows 账号的登记", size=9, color=ui.MUTED)
        self.history_hint.pack(side="left")
        self.history_tree = ui.table(shell, (("student","姓名",92), ("id","学号 / 编号",100),
            ("registration","登记编号",110), ("started","登记开始",150), ("archived","归档时间",150),
            ("duration","可靠求解",90), ("state","记录状态",145)))
        ui.search(bar,self.history_tree,width=11)
        self.history_tree.bind("<<TreeviewSelect>>", self.sync_actions)
        self.history_tree.bind("<Double-1>",self.history_batches)
        self.history_tree.bind("<Control-c>", lambda _:self.copy_registration_id())
        ui.empty(self.history_tree, "正在读取登记…")

    def build_reports(self):
        bar = tk.Frame(self.report_tab, bg=ui.BG)
        bar.pack(fill="x", pady=(0,13))
        self.period = tk.StringVar(value="周报")
        selector = ttk.Combobox(bar, textvariable=self.period, values=("周报", "月报"),
                                width=6, state="readonly", style="Ledger.TCombobox")
        selector.pack(side="left")
        self.selector=selector
        selector.bind("<<ComboboxSelected>>", lambda _event: self.choose_period())
        self.action(bar,"上一期",lambda:self.shift_period(-1),side="left")
        self.period_value = tk.StringVar(value=current_friday())
        self.date=date = ttk.Entry(bar, textvariable=self.period_value, width=13, style="Ledger.TEntry")
        date.pack(side="left", padx=8)
        date.bind("<Return>", lambda _:self.load_report() if not self.busy else None)
        self.action(bar,"下一期",lambda:self.shift_period(1),side="left")
        self.action(bar, "读取报表", self.load_report, "Action", "left")
        self.action(bar, "导出 CSV", self.export_report, side="left")
        ui.button(bar, "本期", self.choose_period,"Quiet").pack(side="left")
        self.report_note = tk.StringVar()
        self.chart_card = ui.card(self.report_tab)
        self.chart = tk.Canvas(self.chart_card, height=143, background=ui.WHITE, highlightthickness=0)
        self.chart.pack(fill="x", padx=10, pady=6)
        self.chart_rows = None
        self.chart.bind("<Configure>", lambda e:self.paint_chart())
        self.report_shell = shell = ui.card(self.report_tab)
        shell.pack(fill="both", expand=True)
        ui.label(shell, textvariable=self.report_note, size=9, color=ui.MUTED, wraplength=790,
                 justify="left").pack(side="bottom", anchor="w", padx=16, pady=10)
        self.report_tree = ui.table(shell, (("student","姓名",115), ("id","学号 / 编号",130),
            ("automatic","自动观测（小时）",135), ("manual","人工确认（小时）",135),
            ("total","合计（小时）",120), ("pending","核实状态",125)))
        self.report_tree.bind("<ButtonRelease-1>",self.open_detail)
        self.report_tree.bind("<Return>",self.open_detail)
        self.chart.bind("<Button-1>",self.chart_click)
        controls=tk.Frame(self.report_tab,bg=ui.BG)
        controls.pack(fill="x",before=shell,pady=(0,9))
        ui.search(controls,self.report_tree)
        ui.label(controls,"点击人员查看明细",size=9,color=ui.MUTED,bg=ui.BG).pack(side="left")
        ui.button(controls,"导出旧月报",self.legacy_export).pack(side="right")
        ui.button(controls,"旧口径月报预览",self.legacy_report).pack(side="right",padx=8)
        self.period_value.trace_add("write", self.clear_preview)
        self.period.trace_add("write", self.clear_preview)
        self.clear_preview()

    def clear_preview(self, *_args):
        ui.reset_table(self.report_tree)
        self.preview=None
        self.chart_rows = None
        self.chart_card.pack_forget()
        self.paint_chart()
        self.report_note.set("周报截止日为周五，格式 YYYY-MM-DD。月报请填写 YYYY-MM。")
        ui.empty(self.report_tree, "选择统计期间，点击「读取报表」")

    def set_buttons(self, enabled):
        for button in self.buttons:
            button.configure(state="normal" if enabled else "disabled")
        if enabled:
            self.sync_actions()

    def sync_actions(self, _event=None):
        if self.busy or not hasattr(self, "batch_tree") or not getattr(self.app,"solver_mode",False):
            return
        def enable(widget, allowed):
            widget.configure(state="normal" if allowed else "disabled")
        enable(self.prev, self.offset>0)
        enable(self.next, self.has_more)
        enable(self.hist_prev, self.history_offset>0)
        enable(self.hist_next, self.history_has_more)
        selection = self.batch_tree.selection()
        key = selection[0] if len(selection)==1 else None
        row = self.batches.get(key)
        enable(self.copy_batch, row)
        enable(self.confirm_button, row)
        enable(self.assign_button, len(selection)<=1 and self.assignment_supported and
               (self.controllers or (row and not row.get("registration_id"))))
        enable(self.claim_button,self.claim_supported and selection and
               all(i in self.batches and not self.batches[i].get("registration_id") for i in selection))
        enable(self.unknown_toggle,self.claim_supported and not self.entry_filter)
        enable(self.detail_button,row)
        hint=f"已选 {len(selection)} 个批次" if selection else "按 Ctrl 或 Shift 多选批次"
        self.selected_label.configure(text=ui.fit(interactions.describe(self,key),self.face,345) if row else hint)
        selection = self.history_tree.selection()
        reg = self.history_registrations.get(selection[0]) if selection else None
        enable(self.copy_history, reg)
        enable(self.archive_button, reg and not reg.get("archived") and
               reg.get("owner","").casefold()==self.app.owner.casefold())
        self.history_hint.configure(text=ui.fit(selection[0], self.face, 420) if reg else "仅可归档本 Windows 账号的登记")

    def copy_batch_id(self, _event=None):
        selection = self.batch_tree.selection()
        if selection and selection[0] in self.batches:
            self.window.clipboard_clear()
            self.window.clipboard_append(selection[0])
            self.status.set("已复制完整批次编号  " + selection[0])
        return "break"

    def request(self, body, completed, mutation=False, failed=None):
        if not self.window.winfo_exists():
            return False
        if self.busy:
            if not mutation:
                self.window.after(150, lambda: self.request(body, completed, mutation, failed))
            return False
        if not getattr(self.app, "solver_mode", False):
            self.status.set("当前后台尚未提供该功能，请使用旁路后台。")
            return False
        if self.app.busy or (mutation and getattr(self.app, "awaiting_readback", False)):
            if mutation:
                self.status.set("正在核对上次操作结果，请稍候再提交。")
                return False
            self.window.after(150, lambda: self.request(body, completed, mutation, failed))
            return False
        self.busy = True
        self.set_buttons(False)
        self.status.set("正在处理本机请求…")

        def finish(result):
            if not self.window.winfo_exists():
                return
            self.busy = False
            self.set_buttons(True)
            try:
                completed(result)
            except (KeyError, TypeError, ValueError) as error:
                self.status.set("返回数据未能完整显示，请刷新核对：" + str(error))

        def failure(error):
            if not self.window.winfo_exists():
                return
            self.busy = False
            self.set_buttons(True)
            self.status.set("请求未完成：" + str(error))
            if failed:
                failed(error)
            if mutation:
                self.app.refresh()

        self.app.request(body, finish, mutation, failure=failure)
        return True

    def refresh(self, reset=False):
        if reset:
            self.offset = 0
        body = {"action": "solver_list", "include_archived": self.include_archived.get(), "include_live": True,
                "offset": self.offset, "limit": self.limit}

        def display(result):
            self.registrations = {row["id"]: row for row in result.get("registrations", [])}
            self.assignment_supported="controllers" in result
            self.claim_supported=result.get("claim_supported",False)
            self.controllers=result.get("controllers",[])
            self.controller_ids={c["batch_id"]:c for c in self.controllers}
            self.batches = {batch_id(row): row for row in result.get("batches", []) if batch_id(row)}
            self.has_more = bool(result.get("has_more"))
            selected = self.batch_tree.selection()
            ui.reset_table(self.batch_tree)
            running = pending = 0
            for i, (key,row) in enumerate(self.batches.items()):
                registration = self.registrations.get(row.get("registration_id"), {})
                running += row.get("state")=="running"
                pending += bool(row.get("pending_review") or not row.get("registration_id"))
                controller = self.controller_ids.get(key)
                title = (f"{controller['kind']} · {controller['pid']}" if controller else
                         row.get("title") or row.get("kind") or ui.short_code(key))
                student = row.get("student") or registration.get("student") or "待核实归属"
                if row.get("registration_id") and row.get("pending_review"):
                    student = ui.fit(student,self.face,53)+" · 待核实"
                if row.get("archived") or registration.get("archived"):
                    title = ui.fit(title,self.face,60)+" · 已归档"
                self.batch_tree.insert("", "end", iid=key, tags=ui.row_tags(i),
                    **ui.state_indicator(self.batch_tree,"present" if row.get("live_instances") and row.get("state")=="unknown" else row.get("state")),
                    values=(ui.fit(title,self.face,110), ui.fit(student,self.face,106),
                        elapsed(row.get("automatic_seconds")), elapsed(row.get("manual_seconds")),
                        stamp(row.get("started")) or "—", stamp(row.get("last_seen")) or "—"))
            ui.empty(self.batch_tree, None if self.batches else "本页暂无批次，可查看已归档登记的批次或稍后刷新。")
            ui.order_table(self.batch_tree)
            retain=[i for i in selected if i in self.batch_tree.get_children()]
            if retain:
                self.batch_tree.selection_set(*retain)
                self.batch_tree.see(retain[0])
            for widget, n in zip(self.metrics,(len(self.batches), running, pending,
                                               len(self.controllers) if self.assignment_supported else "—")):
                widget.configure(text=str(n))
            self.page_label.configure(text=f"共 {result.get('total',len(self.batches))} 个批次   ·   第 {self.offset//self.limit+1} 页")
            self.sync_actions()
            self.batch_note = ("本页有待核实的批次。请核对原登记人或求解时段，缺失时长不会自动补算。" if pending else
                               "仅统计可靠的求解时间，准备和加载不计入。")
            if result.get("registrations_truncated"):
                self.batch_note += " 更早登记可在历史中复制编号。"
            self.show_tab_note()

        if self.only_unknown.get():
            body["unassigned_only"]=True
        if self.entry_filter:
            body.update(entry_id=self.entry_filter,include_archived=True)
        self.request(body, display)

    def previous_page(self):
        if self.offset:
            self.offset = max(0, self.offset - self.limit)
            self.refresh()

    def next_page(self):
        if self.has_more:
            self.offset += self.limit
            self.refresh()

    def show_tab_note(self):
        tab = self.tabs.select()
        if tab==str(self.batch_tab):
            self.status.set(getattr(self,"batch_note","正在读取本机批次…"))
        elif tab==str(self.history_tab):
            self.status.set("旧登记时长与求解时长分开统计。复制登记编号后可在关联或人工确认时使用。")
        else:
            self.status.set("同一人在本机重叠的求解时段只计一次。旧口径月报单独查看。")

    def select_tab(self,target):
        self.tabs.select(target)
        if target==self.report_tab and not self.busy:
            self.load_report()

    def tab_changed(self, _event=None):
        current = self.tabs.select()
        for key, (item,line) in self.nav.items():
            item.configure(style="LedgerCurrent.TButton" if key==current else "LedgerNav.TButton")
            line.configure(bg=ui.BLUE if key==current else ui.WHITE)
        if not self.busy:
            self.show_tab_note()
        if current == str(self.history_tab) and not self.history_loaded:
            self.refresh_history()

    def all_batches(self):
        self.entry_filter=None
        self.clear_filter.pack_forget()
        self.refresh(reset=True)

    def history_batches(self,event):
        key=self.history_tree.identify_row(event.y)
        if key and key in self.history_registrations:
            self.entry_filter=key
            self.clear_filter.configure(text=f"{ui.short_code(key)} × 清除")
            self.clear_filter.pack(side="left")
            self.only_unknown.set(False)
            self.include_archived.set(True)
            self.batch_tree.query.set("")
            self.tabs.select(self.batch_tab)
            self.refresh(reset=True)

    def refresh_history(self):
        body = {"action": "list", "include_archived": True, "offset": self.history_offset, "limit": self.limit}

        def display(result):
            self.history_registrations = {row["id"]: row for row in result.get("entries", [])}
            self.history_has_more = bool(result.get("has_more"))
            self.history_loaded = True
            selected = self.history_tree.selection()
            ui.reset_table(self.history_tree)
            for i, (key,row) in enumerate(self.history_registrations.items()):
                state = "已归档" if row.get("archived") else "主记录"
                if row.get("legacy"):
                    state += " · 旧口径"
                if row.get("pending_review"):
                    state += " · 待核实"
                self.history_tree.insert("", "end", iid=key, tags=ui.row_tags(i),
                    values=(ui.fit(row["student"],self.face,88),ui.fit(row["student_id"],self.face,96),
                    ui.short_code(key), stamp(row.get("started")), stamp(row.get("archived_at")) or "—",
                    elapsed(row.get("solver_seconds")),state))
            ui.empty(self.history_tree, None if self.history_registrations else "暂无登记记录")
            ui.order_table(self.history_tree)
            if selected and selected[0] in self.history_tree.get_children():
                self.history_tree.selection_set(selected[0])
                self.history_tree.see(selected[0])
            self.history_page_label.configure(text=f"共 {result.get('total',len(self.history_registrations))} 条登记   ·   第 {self.history_offset//self.limit+1} 页")
            self.sync_actions()
            self.show_tab_note()

        self.request(body, display)

    def previous_history_page(self):
        if self.history_offset:
            self.history_offset = max(0, self.history_offset - self.limit)
            self.refresh_history()

    def next_history_page(self):
        if self.history_has_more:
            self.history_offset += self.limit
            self.refresh_history()

    def copy_registration_id(self):
        selected = self.history_tree.selection()
        if selected and selected[0] in self.history_registrations:
            self.window.clipboard_clear()
            self.window.clipboard_append(selected[0])
            self.status.set("已复制原登记编号，可在未知归属批次的人工确认中填写。")

    def assign_owner(self):
        if not getattr(self,"assignment_supported",False):
            messagebox.showinfo("关联原登记人","请先更新本机统计后台至 2.6.4。",parent=self.window)
            return
        selection=self.batch_tree.selection()
        row=self.batches.get(selection[0]) if selection else None
        if not self.controllers and (not row or row.get("registration_id")):
            messagebox.showinfo("关联原登记人","请选中待核实的批次，或刷新后选择仍在运行的脚本。",parent=self.window)
            return
        self.assignment_window=AssignmentWindow(self,row)

    def confirm_selected(self):
        selected = self.batch_tree.selection()
        row = self.batches.get(selected[0]) if selected else None
        if row is None:
            messagebox.showinfo("请选择批次", "先在批次列表选择需要核实的批次。", parent=self.window)
            return
        ConfirmationWindow(self, row)

    def archive_selected(self):
        selected = self.history_tree.selection()
        row = self.history_registrations.get(selected[0]) if selected else None
        if not row:
            messagebox.showinfo("请选择登记", "先在历史列表选择要结束并归档的登记。", parent=self.window)
            return
        if row.get("owner", "").casefold() != self.app.owner.casefold():
            messagebox.showinfo("账号不匹配", "只能归档本 Windows 账号的登记。", parent=self.window)
            return
        def refreshed():
            self.refresh_history()
            self.refresh()
        self.app.archive_row(row, refreshed)

    def choose_period(self):
        self.default_period()
        self.load_report()

    def shift_period(self,delta):
        try:
            value=interactions.adjacent(self.selected_period(),self.period_value.get().strip(),delta)
        except (ValueError,OverflowError):
            self.status.set("请先填写有效的统计期间。")
            return
        ceiling=current_friday() if self.selected_period()=="week" else datetime.now(TZ).strftime("%Y-%m")
        if value>ceiling:
            self.status.set("已经是当前统计期。")
            return
        self.period_value.set(value)
        self.load_report()

    def chart_click(self,event):
        index=round((event.y-48)/26)
        if self.chart_rows and 0<=index<len(self.chart_rows) and abs(event.y-48-index*26)<=12:
            self.report_tree.query.set("")
            self.report_tree.selection_set(str(index))
            self.report_tree.see(str(index))
            self.open_detail()

    def open_detail(self,event=None):
        keys=self.report_tree.selection()
        if not keys or not self.preview:
            return
        if event and event.keysym!="Return" and self.report_tree.identify_row(event.y)!=keys[0]:
            return
        row=self.preview["summary"][int(keys[0])]
        self.detail_window=interactions.ReportDetails(self,row)

    def selected_period(self):
        return {"月报": "month", "周报": "week"}.get(self.period.get(), self.period.get())

    def default_period(self):
        now = datetime.now(TZ)
        self.period_value.set(now.strftime("%Y-%m") if self.selected_period() == "month" else current_friday(now))

    def report_request(self, action):
        try:
            return period_body(action, self.selected_period(), self.period_value.get().strip())
        except ValueError as error:
            messagebox.showinfo("统计期间", str(error), parent=self.window)
            return None

    def load_report(self):
        body = self.report_request("solver_report")
        if body is None:
            return

        def display(result):
            report = result["report"]
            if hasattr(self, "chart"):
                try:
                    current = period_body("solver_report",self.selected_period(),self.period_value.get().strip())
                except ValueError:
                    return
                if current != body:
                    return
            if hasattr(self, "chart"):
                self.draw_chart(report.get("summary", []))
            self.preview=report
            self.report_body=dict(body)
            ui.reset_table(self.report_tree)
            ui.empty(self.report_tree, None if report.get("summary") else "暂无可归属的求解时长，请查看待核实批次。")
            for index, row in enumerate(report.get("summary", [])):
                self.report_tree.insert("", "end", iid=str(index), tags=ui.row_tags(index),
                    values=(ui.fit(row["student"],self.face,110), ui.fit(row["student_id"],self.face,125),
                    f"{row.get('automatic_hours', 0):.3f}", f"{row.get('manual_hours', 0):.3f}",
                    f"{row.get('total_hours', 0):.3f}", "有待核实时段" if row.get("pending_review") else "无待核实项"))
            ui.order_table(self.report_tree)
            coverage = "统计覆盖不完整，空结果不代表没有计算。" if report.get("coverage") == "partial" else "已按可靠证据统计。"
            if "unassigned_hours" in report:
                coverage+=f" 未归属 {report['unassigned_batches']} 批 · 去重 {report['unassigned_hours']:.3f} 小时（未计入个人）。"
            preview = f"仅预览前200名，共{report.get('summary_total', len(report.get('summary', [])))}名；导出包含完整汇总。" if report.get("summary_truncated") else ""
            self.report_note.set(f"{stamp(report.get('begin'))} 至 {stamp(report.get('end'))}   ·   账本版本 {report.get('ledger_revision', '—')}   ·   {coverage}{preview}")
            self.status.set("报表已读取。" + preview + "同一人在本机重叠的求解时段只计一次。")

        self.request(body, display)

    def draw_chart(self, rows):
        self.chart_rows = rows[:4]
        self.chart_card.pack(fill="x", pady=(0,14), before=self.report_shell)
        self.paint_chart()

    def paint_chart(self):
        c = self.chart
        c.delete("all")
        if self.chart_rows is None:
            return
        width = max(520,c.winfo_width())
        def text(x,y,s,fg=ui.TEXT,bold=False,anchor="w"):
            c.create_text(x,y,text=s,anchor=anchor,fill=fg,font=(ui.FONT,10,"bold" if bold else "normal"))
        text(9,19,"求解时长前四名",ui.INK,True)
        for left,color,title in ((width-205,ui.BLUE,"自动观测"),(width-100,"#eda33c","人工确认")):
            c.create_oval(left,15,left+9,24,fill=color,outline="")
            text(left+16,19,title,ui.MUTED)
        if not self.chart_rows:
            text(width/2,79,"该期间暂无可归属的求解时长",ui.MUTED,anchor="center")
            return
        maximum = max([r.get("total_hours",0) for r in self.chart_rows]+[1e-12])
        for i,row in enumerate(self.chart_rows):
            y = 48+i*26
            text(9,y,ui.fit(str(row["student"]),self.face,119))
            x = 145
            bar = width-x-140
            c.create_rectangle(x,y-5,x+bar,y+5,fill="#f1f5fa",outline="")
            for key,color in (("automatic_hours",ui.BLUE),("manual_hours","#eda33c")):
                span = bar*row.get(key,0)/maximum
                if span>0:
                    c.create_rectangle(x,y-5,x+span,y+5,fill=color,outline="")
                x += span
            text(width-8,y,f"{row.get('total_hours',0):.3f} 小时",anchor="e")

    def export_report(self):
        body = self.report_request("solver_export")
        if body is None:
            return

        def exported(result):
            if result.get("ticket"):
                self.save_csv(result, body)
                return
            files = result.get("files", [])
            self.status.set("CSV 已保存：" + str(result.get("directory", "")) + ("；" + "、".join(map(str, files)) if files else ""))

        self.request(body, exported)

    def save_csv(self, result, body):
        # The UI writes with the user's own permissions, never as SYSTEM.
        folder = filedialog.askdirectory(title="选择汇总与明细的保存位置", parent=self.window)
        if not folder:
            self.status.set("已取消另存。后台报表仍保留。")
            return
        label = body.get("month") or body["week_ending"]
        dest = Path(folder)/("求解报表-"+label+"-"+uuid.uuid4().hex[:8])
        try:
            dest.mkdir()
        except OSError:
            self.status.set("无法创建报表目录，请选择有写入权限的文件夹。")
            return

        def read(index, offset):
            target = dest/("summary.csv","details.csv")[index]
            temp = target.with_suffix(".part")
            def receive(page):
                try:
                    data = base64.b64decode(page["content"], validate=True)
                    end = offset+len(data)
                    if end>page["size"] or (not data and end!=page["size"]):
                        raise ValueError()
                    with temp.open("xb" if offset==0 else "ab") as stream:
                        if stream.tell()!=offset:
                            raise ValueError()
                        stream.write(data)
                    if end<page["size"]:
                        self.window.after(1, lambda: read(index, end))
                        return
                    temp.rename(target)
                except (OSError, ValueError):
                    self.status.set("CSV 另存未完成，请检查目录权限或重新导出。")
                    return
                if index==0:
                    self.window.after(1, lambda: read(1, 0))
                else:
                    self.status.set("汇总和明细已保存至 "+str(dest))
            self.request(dict(action="solver_csv",ticket=result["ticket"],index=index,offset=offset),receive)
        read(0,0)

    def legacy_export(self):
        self.app.month.set(datetime.now(TZ).strftime("%Y-%m") if self.selected_period() != "month" else self.period_value.get().strip())
        self.app.export()

    def legacy_report(self):
        self.app.month.set(datetime.now(TZ).strftime("%Y-%m") if self.selected_period() != "month" else self.period_value.get().strip())
        self.app.preview_report()


class AssignmentWindow:
    def __init__(self,history,selected):
        self.history=history
        self.request_id=uuid.uuid4().hex
        self.window=window=tk.Toplevel(history.window)
        window.title("关联脚本与原登记人")
        window.transient(history.window)
        body=ttk.Frame(window,padding=18)
        body.pack(fill="both",expand=True)
        self.targets={}
        for c in history.controllers:
            kind="Python" if c["kind"]=="python" else "Workbench"
            label=f"{kind} · PID {c['pid']} · 启动于 {stamp(c['created'])}"
            self.targets[label]=c["batch_id"]
        choice=""
        if selected and not selected.get("registration_id"):
            key=batch_id(selected)
            choice=next((k for k,v in self.targets.items() if v==key),"")
            if not choice:
                choice="仅所选批次 · "+key
                self.targets[choice]=key
        self.choices={f"{row['student']}（{row['student_id']}） · {stamp(row['started'])} · {key}":key
                      for key,row in history.registrations.items()}
        self.target=tk.StringVar(value=choice)
        self.registration=tk.StringVar()
        for title,variable,values,state in (("待核实脚本或批次",self.target,self.targets,"readonly"),
                ("原登记人或历史登记编号",self.registration,self.choices,"normal")):
            ttk.Label(body,text=title).pack(anchor="w",pady=(6,2))
            ttk.Combobox(body,textvariable=variable,values=list(values),width=70,state=state).pack(fill="x")
        self.status=tk.StringVar(value="请核对进程号和启动时间。关联脚本后，该脚本后续可识别的算例沿用原登记人。仅关联批次不会绑定其他脚本。此操作只确定归属，不补记时长，已确认的归属不能覆盖。")
        ttk.Label(body,textvariable=self.status,wraplength=535).pack(anchor="w",pady=12)
        self.submit_button=ui.button(body,"确认归属并留痕",self.submit,"Action")
        self.submit_button.pack(anchor="e")

    def submit(self):
        bid=self.targets.get(self.target.get())
        reg=selected_registration(self.registration.get(),self.choices)
        if not bid or not reg:
            self.status.set("请同时选择脚本或批次及原登记人。")
            return
        self.submit_button.configure(state="disabled")
        def done(_):
            if self.window.winfo_exists():
                self.window.destroy()
            self.history.app.refresh()
            self.history.refresh(reset=True)
        def failed(error):
            if self.window.winfo_exists():
                self.status.set(str(error))
                self.submit_button.configure(state="normal")
        body=dict(action="solver_assign",batch_id=bid,registration_id=reg,request_id=self.request_id)
        if not self.history.request(body,done,True,failed):
            failed("正在刷新，请稍后再试。")


class ConfirmationWindow:
    def __init__(self, history, batch):
        self.history, self.batch = history, batch
        self.request_id = uuid.uuid4().hex
        self.window = window = tk.Toplevel(history.window)
        window.title("按批次人工确认求解时段")
        window.transient(history.window)
        body = ttk.Frame(window, padding=20)
        body.pack(fill="both", expand=True)
        ttk.Label(body, text="人工确认仅补充有依据的实际求解时段，不包含准备和加载；保留操作者、确认时间和原因。",
                  wraplength=580).grid(row=0, column=0, columnspan=2, sticky="w", pady=(0, 12))
        self.choices = {f"{row['student']}（{row['student_id']}） · {key}": key for key, row in history.registrations.items()
                        if row.get("owner", "").casefold() == history.app.owner.casefold()}
        self.registration = tk.StringVar(value="")
        if not batch.get("registration_id"):
            ttk.Label(body, text="归属登记 / 原登记编号").grid(row=1, column=0, sticky="w")
            ttk.Combobox(body, textvariable=self.registration, values=list(self.choices), state="normal", width=55).grid(row=1, column=1, sticky="ew", pady=5)
        self.started, self.ended, self.note = tk.StringVar(), tk.StringVar(), tk.StringVar()
        for index, (label, variable) in enumerate((("求解开始（北京时间）", self.started), ("求解结束（北京时间）", self.ended), ("核实依据 / 原因", self.note)), start=2):
            ttk.Label(body, text=label).grid(row=index, column=0, sticky="w", padx=(0, 12))
            ttk.Entry(body, textvariable=variable, width=55).grid(row=index, column=1, sticky="ew", pady=5)
        ttk.Label(body, text="时间格式：YYYY-MM-DD HH:MM:SS。登记可从近期下拉选择，或填写历史页复制的原登记编号。不会按 CPU 占用推断，也不会操作计算。",
                  wraplength=580).grid(row=5, column=0, columnspan=2, sticky="w", pady=(8, 10))
        self.status = tk.StringVar(value="请核实批次归属及实际起止时间后提交。")
        ttk.Label(body, textvariable=self.status, wraplength=580).grid(row=6, column=0, columnspan=2, sticky="w", pady=6)
        self.submit_button = ui.button(body, "确认并留痕", self.submit, "Action")
        self.submit_button.grid(row=7, column=1, sticky="e", pady=(8, 0))

    def submit(self):
        try:
            body = confirmation_body(self.batch, selected_registration(self.registration.get(), self.choices), self.started.get(),
                                     self.ended.get(), self.note.get(), self.request_id)
        except ValueError as error:
            self.status.set(str(error))
            return

        def completed(_result):
            if self.window.winfo_exists():
                self.window.destroy()
            self.history.app.refresh()
            self.history.refresh()

        def failed(error):
            if self.window.winfo_exists():
                self.status.set("未完成，请先核对刷新结果：" + str(error))
                self.submit_button.configure(state="normal")

        self.submit_button.configure(state="disabled")
        if not self.history.request(body, completed, True, failed):
            self.submit_button.configure(state="normal")
            self.status.set("正在核对上次操作或刷新，请稍候再提交；本次尚未发送。")
