"""Async local solver history, explicit batch confirmation, and report export.

No solver control, installation, registry action, or direct database access lives
in this view. Every backend request shares ConsoleApp's bounded async transport.
"""
import base64
from datetime import datetime, timedelta
from pathlib import Path
import re
import tkinter as tk
from tkinter import filedialog, messagebox, ttk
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


def seconds_text(value):
    return f"{max(0, value) / 3600:.3f} 小时" if isinstance(value, (int, float)) else "—"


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
        window.geometry("1140x720")
        window.minsize(920, 580)
        window.configure(bg="#f4f7fb")
        panel = ttk.Frame(window, padding=18)
        panel.pack(fill="both", expand=True)
        ttk.Label(panel, text="历史与报表", font=("Microsoft YaHei UI", 17, "bold")).pack(anchor="w")
        ttk.Label(panel, text="只计可靠求解；准备和加载不计。归档不停止计算；人工确认有独立记录，不与自动观测重复计时。",
                  wraplength=1050).pack(anchor="w", pady=(5, 12))
        self.status = tk.StringVar(value="正在读取本机批次…")
        ttk.Label(panel, textvariable=self.status, wraplength=1050).pack(side="bottom", fill="x", pady=(12, 0))
        self.tabs = ttk.Notebook(panel)
        self.tabs.pack(fill="both", expand=True)
        self.batch_tab, self.history_tab, self.report_tab = [ttk.Frame(self.tabs, padding=12) for _ in range(3)]
        for tab, label in ((self.batch_tab, "批次与待核实"), (self.history_tab, "登记与归档历史"), (self.report_tab, "周报与月报")):
            self.tabs.add(tab, text=label)
        self.buttons = []
        self.build_batches()
        self.build_history()
        self.build_reports()
        self.tabs.bind("<<NotebookTabChanged>>", self.tab_changed)
        if getattr(app, "solver_mode", False):
            self.refresh()
        else:
            self.status.set("当前后台未提供纯求解统计。旧月报仍可通过“旧口径月报预览”查看；新功能需要旁路后台。")
            self.set_buttons(False)

    def table(self, parent, columns):
        frame = ttk.Frame(parent)
        frame.pack(fill="both", expand=True)
        tree = ttk.Treeview(frame, columns=[item[0] for item in columns], show="headings", selectmode="browse", height=7)
        for key, title, width in columns:
            tree.heading(key, text=title)
            tree.column(key, width=width, minwidth=65)
        tree.pack(side="left", fill="both", expand=True)
        scroll = ttk.Scrollbar(frame, orient="vertical", command=tree.yview)
        tree.configure(yscrollcommand=scroll.set)
        scroll.pack(side="right", fill="y")
        return tree

    def build_batches(self):
        controls = ttk.Frame(self.batch_tab)
        controls.pack(fill="x", pady=(0, 10))
        self.include_archived = tk.BooleanVar(value=False)
        ttk.Checkbutton(controls, text="包括已归档登记的批次", variable=self.include_archived,
                        command=lambda: self.refresh(reset=True)).pack(side="left")
        for text, command in (("刷新", self.refresh), ("上一页", self.previous_page), ("下一页", self.next_page)):
            button = ttk.Button(controls, text=text, command=command)
            button.pack(side="right", padx=3)
            self.buttons.append(button)
        self.page_label = ttk.Label(controls, text="")
        self.page_label.pack(side="right", padx=10)
        footer = ttk.Frame(self.batch_tab)
        footer.pack(side="bottom", fill="x", pady=(10, 0))
        button = ttk.Button(footer, text="人工确认选中批次的求解时段", command=self.confirm_selected)
        button.pack(side="left")
        self.buttons.append(button)
        ttk.Label(footer, text="无法核实的空档不会自动补算。").pack(side="left", padx=12)
        self.batch_tree = self.table(self.batch_tab, (("student", "使用人", 110), ("batch", "批次", 180),
            ("state", "状态", 120), ("automatic", "自动观测", 110), ("manual", "人工确认", 110),
            ("started", "开始", 150), ("observed", "最后观测", 150)))

    def build_history(self):
        ttk.Label(self.history_tab, text="完整登记历史独立分页读取。旧登记不在人工确认下拉列表时，可复制原登记编号填写；后台会核验所属 Windows 账号。",
                  wraplength=1000).pack(anchor="w", pady=(0, 10))
        controls = ttk.Frame(self.history_tab)
        controls.pack(fill="x", pady=(0, 10))
        for text, command in (("刷新", self.refresh_history), ("上一页", self.previous_history_page),
                              ("下一页", self.next_history_page)):
            button = ttk.Button(controls, text=text, command=command)
            button.pack(side="right", padx=3)
            self.buttons.append(button)
        self.history_page_label = ttk.Label(controls, text="尚未读取")
        self.history_page_label.pack(side="right", padx=10)
        footer = ttk.Frame(self.history_tab)
        footer.pack(side="bottom", fill="x", pady=(10, 0))
        archive = ttk.Button(footer, text="结束并归档选中登记", command=self.archive_selected)
        archive.pack(side="left")
        self.buttons.append(archive)
        copy = ttk.Button(footer, text="复制登记编号", command=self.copy_registration_id)
        copy.pack(side="left", padx=8)
        self.buttons.append(copy)
        ttk.Label(footer, text="仅本 Windows 账号；已有任务继续运行。").pack(side="left", padx=12)
        self.history_tree = self.table(self.history_tab, (("student", "姓名", 110), ("id", "学号", 110),
            ("registration", "登记编号", 180),
            ("started", "登记开始", 155), ("archived", "归档时间", 155), ("duration", "可靠求解", 120),
            ("state", "记录状态", 230)))

    def build_reports(self):
        controls = ttk.Frame(self.report_tab)
        controls.pack(fill="x", pady=(0, 10))
        self.period = tk.StringVar(value="周报")
        selector = ttk.Combobox(controls, textvariable=self.period, values=("周报", "月报"), width=8, state="readonly")
        selector.pack(side="left")
        selector.bind("<<ComboboxSelected>>", lambda _event: self.default_period())
        self.period_value = tk.StringVar(value=current_friday())
        ttk.Entry(controls, textvariable=self.period_value, width=15).pack(side="left", padx=8)
        for text, command in (("读取报表", self.load_report), ("导出 CSV", self.export_report)):
            button = ttk.Button(controls, text=text, command=command)
            button.pack(side="left", padx=3)
            self.buttons.append(button)
        ttk.Button(controls, text="旧口径月报预览", command=self.legacy_report).pack(side="right")
        ttk.Button(controls, text="导出旧月报", command=self.legacy_export).pack(side="right", padx=6)
        ttk.Label(self.report_tab, text="月报填写 YYYY-MM；周报填写周五 YYYY-MM-DD（上周六至本周五）。旧口径包含准备/登记，与纯求解分别查看。",
                  wraplength=1000).pack(anchor="w", pady=(0, 12))
        self.report_note = tk.StringVar(value="选择期间后读取。")
        self.chart = tk.Canvas(self.report_tab, height=130, background="white", highlightthickness=0)
        self.chart.pack(fill="x", pady=(0, 8))
        ttk.Label(self.report_tab, textvariable=self.report_note, wraplength=1000).pack(side="bottom", fill="x", pady=(10, 0))
        self.report_tree = self.table(self.report_tab, (("student", "姓名", 125), ("id", "学号", 130),
            ("automatic", "自动观测小时", 150), ("manual", "人工确认小时", 150),
            ("total", "并集总小时", 150), ("pending", "待核实", 160)))
        self.period_value.trace_add("write", self.clear_preview)
        self.period.trace_add("write", self.clear_preview)

    def clear_preview(self, *_args):
        self.report_tree.delete(*self.report_tree.get_children())
        self.chart.delete("all")
        self.report_note.set("已切换统计期间，请读取报表。")

    def set_buttons(self, enabled):
        for button in self.buttons:
            button.configure(state="normal" if enabled else "disabled")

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
        body = {"action": "solver_list", "include_archived": self.include_archived.get(),
                "offset": self.offset, "limit": self.limit}

        def display(result):
            self.registrations = {row["id"]: row for row in result.get("registrations", [])}
            self.batches = {batch_id(row): row for row in result.get("batches", []) if batch_id(row)}
            self.has_more = bool(result.get("has_more"))
            selected = self.batch_tree.selection()
            self.batch_tree.delete(*self.batch_tree.get_children())
            labels = {"running": "求解中", "paused": "已暂停", "stopped": "已停止", "unknown": "待核实",
                      "starting": "准备中", "loading": "加载中", "ready": "等待求解"}
            for key, row in self.batches.items():
                registration = self.registrations.get(row.get("registration_id"), {})
                state = "待核实" if row.get("pending_review") else labels.get(row.get("state"), "待核实")
                if row.get("archived") or registration.get("archived"):
                    state += " · 已归档"
                self.batch_tree.insert("", "end", iid=key, values=(row.get("student") or registration.get("student") or "归属待确认",
                    row.get("title") or row.get("kind") or key, state, seconds_text(row.get("automatic_seconds")),
                    seconds_text(row.get("manual_seconds")), stamp(row.get("started")) or "—", stamp(row.get("last_seen")) or "—"))
            if selected and selected[0] in self.batches:
                self.batch_tree.selection_set(selected[0])
            self.page_label.configure(text=f"第 {self.offset // self.limit + 1} 页 · {result.get('total', len(self.batches))} 个批次")
            recent_note = "；更早登记请到登记历史分页查看并复制编号" if result.get("registrations_truncated") else ""
            self.status.set(f"已读取 {len(self.batches)} 个批次、{len(self.registrations)} 条近期登记{recent_note}。只读观察，不操作计算。")

        self.request(body, display)

    def previous_page(self):
        if self.offset:
            self.offset = max(0, self.offset - self.limit)
            self.refresh()

    def next_page(self):
        if self.has_more:
            self.offset += self.limit
            self.refresh()

    def tab_changed(self, _event=None):
        if self.tabs.select() == str(self.history_tab) and not self.history_loaded:
            self.refresh_history()

    def refresh_history(self):
        body = {"action": "list", "include_archived": True, "offset": self.history_offset, "limit": self.limit}

        def display(result):
            self.history_registrations = {row["id"]: row for row in result.get("entries", [])}
            self.history_has_more = bool(result.get("has_more"))
            self.history_loaded = True
            selected = self.history_tree.selection()
            self.history_tree.delete(*self.history_tree.get_children())
            for key, row in self.history_registrations.items():
                state = "已归档" if row.get("archived") else "主记录"
                if row.get("legacy"):
                    state += " · 旧口径历史"
                if row.get("pending_review"):
                    state += " · 待核实"
                self.history_tree.insert("", "end", iid=key, values=(row["student"], row["student_id"], key,
                    stamp(row.get("started")), stamp(row.get("archived_at")) or "—",
                    seconds_text(row.get("solver_seconds")), state))
            if selected and selected[0] in self.history_registrations:
                self.history_tree.selection_set(selected[0])
            self.history_page_label.configure(text=f"第 {self.history_offset // self.limit + 1} 页 · {result.get('total', len(self.history_registrations))} 条登记")
            self.status.set(f"本页 {len(self.history_registrations)} 条登记。归档保留历史并继续跟踪原批次；旧口径与纯求解分别统计。")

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
            self.report_tree.delete(*self.report_tree.get_children())
            for index, row in enumerate(report.get("summary", [])):
                self.report_tree.insert("", "end", iid=str(index), values=(row["student"], row["student_id"],
                    f"{row.get('automatic_hours', 0):.3f}", f"{row.get('manual_hours', 0):.3f}",
                    f"{row.get('total_hours', 0):.3f}", "有待核实时段" if row.get("pending_review") else "无"))
            coverage = "覆盖不完整：含切换前历史或待核实批次；空结果不代表没有计算。" if report.get("coverage") == "partial" else "按本期间已取得的可靠证据统计。"
            preview = f"仅预览前200名，共{report.get('summary_total', len(report.get('summary', [])))}名；导出包含完整汇总。" if report.get("summary_truncated") else ""
            self.report_note.set(f"{stamp(report.get('begin'))} 至 {stamp(report.get('end'))} · 纯求解口径 · 账本版本 {report.get('ledger_revision', '—')}。{preview}{coverage}人工确认与自动观测取并集，不直接相加。")
            self.status.set("报表已读取。" + preview + coverage + "明细导出由后台生成，超过交互分页的记录也保留。")

        self.request(body, display)

    def draw_chart(self, rows):
        canvas = self.chart
        canvas.delete("all")
        canvas.create_text(12, 15, anchor="w", text="按求解时长排序 · 前 4 位", fill="#203958")
        canvas.create_text(340, 15, anchor="w", text="■ 自动观测", fill="#2563eb")
        canvas.create_text(445, 15, anchor="w", text="■ 人工补记", fill="#b45309")
        if not rows:
            canvas.create_text(12, 66, anchor="w", text="该期间暂无可归属的求解时长", fill="#64748b")
            return
        maximum = max([r.get("total_hours", 0) for r in rows]+[1e-12])
        width = max(400, canvas.winfo_width()-285)
        for i, row in enumerate(rows[:4]):
            y = 42+i*23
            canvas.create_text(12,y,anchor="w",text=str(row["student"])[:10],fill="#334155")
            x = 165
            for key, color in (("automatic_hours","#2563eb"),("manual_hours","#f59e0b")):
                w = width*row.get(key,0)/maximum
                if w>0:
                    canvas.create_rectangle(x,y-6,x+w,y+6,fill=color,outline="")
                x += w
            canvas.create_text(x+8,y,anchor="w",text=f"{row.get('total_hours',0):.3f} 小时",fill="#334155")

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
        self.submit_button = ttk.Button(body, text="确认并留痕", command=self.submit)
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
