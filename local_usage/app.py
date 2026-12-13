"""Chinese offline registration UI, running as the signed-in Windows user."""
from datetime import datetime
import os
import threading
import tkinter as tk
from tkinter import ttk, messagebox, simpledialog, filedialog

from agent.ipc import call
from local_usage.store import TZ, stamp, write_report


class App:
    def __init__(self, root, pipe):
        self.root, self.pipe, self.owner, self.rows = root, pipe, "", {}
        self.busy = False
        self.polling = False
        root.title("服务器使用登记 · 本机版")
        root.geometry("1040x680")
        root.minsize(900, 620)
        frame = ttk.Frame(root, padding=20)
        frame.pack(fill="both", expand=True)
        ttk.Label(frame, text="服务器使用登记", font=("Microsoft YaHei UI", 22, "bold")).pack(anchor="w")
        self.identity = tk.StringVar(value="正在连接本机登记服务…")
        ttk.Label(frame, textvariable=self.identity).pack(anchor="w", pady=(6, 8))
        ttk.Label(frame, text="开始使用前登记，使用完毕后结束。关闭窗口、断开远程桌面均不结束计时。", foreground="#334155").pack(anchor="w")
        form = ttk.LabelFrame(frame, text="开始一次使用", padding=12)
        form.pack(fill="x", pady=12)
        self.fields = {}
        for index, (key, label, width) in enumerate([("student", "姓名", 16), ("student_id", "学号 / 唯一编号", 20), ("purpose", "算例或用途（选填）", 32)]):
            ttk.Label(form, text=label).grid(row=0, column=index, sticky="w", padx=5)
            self.fields[key] = tk.StringVar()
            ttk.Entry(form, textvariable=self.fields[key], width=width).grid(row=1, column=index, sticky="ew", padx=5, pady=5)
            form.columnconfigure(index, weight=1)
        self.start_button = ttk.Button(form, text="开始使用", command=self.start)
        self.start_button.grid(row=1, column=3, padx=5)
        ttk.Label(frame, text="本机使用记录（优先展示未结束记录，最多显示最近 300 条；完整记录在月报中）").pack(anchor="w", pady=(0, 6))
        table = ttk.Frame(frame)
        table.pack(fill="both", expand=True)
        columns = ("student", "id", "purpose", "start", "duration", "state")
        self.tree = ttk.Treeview(table, columns=columns, show="headings", selectmode="browse")
        for name, title, width in zip(columns, ["姓名", "学号/编号", "算例或用途", "开始时间（北京）", "登记时长", "状态"], [80,110,180,160,110,160]):
            self.tree.heading(name, text=title)
            self.tree.column(name, width=width, minwidth=70)
        self.tree.tag_configure("pending", foreground="#9a5800")
        scroll = ttk.Scrollbar(table, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=scroll.set)
        self.tree.pack(side="left", fill="both", expand=True)
        scroll.pack(side="right", fill="y")
        controls = ttk.Frame(frame)
        controls.pack(fill="x", pady=10)
        self.end_button = ttk.Button(controls, text="结束选中的使用", command=self.finish)
        self.end_button.pack(side="left")
        self.correct_button = ttk.Button(controls, text="补填 / 更正结束时间", command=self.correct)
        self.correct_button.pack(side="left", padx=8)
        ttk.Button(controls, text="刷新", command=self.refresh).pack(side="right")
        reports = ttk.LabelFrame(frame, text="月度报表 · CSV 可用 Excel 打开", padding=10)
        reports.pack(fill="x")
        self.month = tk.StringVar(value=datetime.now(TZ).strftime("%Y-%m"))
        ttk.Label(reports, text="月份").pack(side="left")
        ttk.Entry(reports, textvariable=self.month, width=10).pack(side="left", padx=8)
        ttk.Button(reports, text="导出学生汇总和登记明细", command=self.export).pack(side="left")
        ttk.Label(reports, text="未结束记录列为待确认，不计入已确认小时。", foreground="#9a5800").pack(side="left", padx=10)
        self.status = tk.StringVar(value="无需联网。计时按手工登记起止时间计算。")
        ttk.Label(frame, textvariable=self.status, wraplength=980).pack(anchor="w", pady=(10, 0))
        root.after(100, self.refresh)
        root.after(15000, self.tick)

    def request(self, body, success, mutation=False):
        if self.busy:
            return
        self.busy = True
        for button in [self.start_button, self.end_button, self.correct_button]:
            button.configure(state="disabled")
        def done(result, error):
            self.busy = False
            for button in [self.start_button, self.end_button, self.correct_button]:
                button.configure(state="normal")
            if error:
                self.status.set("操作未完成：" + error)
                if mutation:
                    messagebox.showerror("操作未完成", error)
            else:
                success(result)
        def worker():
            try:
                result = call(self.pipe, body)
                error = None
            except Exception as exc:
                result, error = None, str(exc)
                if not isinstance(exc, ValueError):
                    error = "无法连接本机服务。请确认已安装本机登记版，或请管理员检查 LabUsageLocal 计划任务。"
            try:
                self.root.after(0, done, result, error)
            except (RuntimeError, tk.TclError):
                pass
        threading.Thread(target=worker, daemon=True).start()

    def refresh(self):
        def display(data):
            self.owner = data["owner"]
            self.identity.set(f"服务器：{data['server']['server_name']}    Windows 账号：{self.owner}")
            selection = self.tree.selection()
            self.tree.delete(*self.tree.get_children())
            self.rows = {r["id"]: r for r in data["entries"]}
            for row in self.rows.values():
                seconds = max(0, (row["ended"] if row["ended"] is not None else data["now"])-row["started"])
                state = "使用中 / 待确认" if row["ended"] is None else "已结束"
                if row["ended"] is None and seconds > 24*3600:
                    state = "超过24小时，请核对"
                self.tree.insert("", "end", iid=row["id"], values=(row["student"], row["student_id"], row["purpose"], stamp(row["started"]), f"{seconds/3600:.2f} 小时", state), tags=("pending",) if row["ended"] is None else ())
            if selection and selection[0] in self.rows:
                self.tree.selection_set(selection[0])
            self.status.set(f"当前未结束：{data['active_count']} 条。共享 Windows 账号下请核对姓名后操作；学号/编号请在各台服务器保持一致。")
        self.request({"action": "list"}, display)

    def tick(self):
        if not self.polling:
            self.refresh()
        self.root.after(15000, self.tick)

    def start(self):
        self.request({"action": "start", **{key: var.get() for key, var in self.fields.items()}}, lambda _: self.refresh(), True)

    def selected(self):
        selection = self.tree.selection()
        if not selection:
            messagebox.showinfo("请选择记录", "先在列表中选中自己的使用记录。")
            return None
        row = self.rows[selection[0]]
        if row["owner"].casefold() != self.owner.casefold():
            messagebox.showinfo("账号不匹配", "只能操作当前 Windows 账号登记的记录。")
            return None
        return row

    def finish(self):
        row = self.selected()
        if not row:
            return
        self.polling = True
        try:
            confirmed = messagebox.askyesno("确认结束使用", f"结束 {row['student']}（{row['student_id']}）的使用登记？\n用途：{row['purpose'] or '未填写'}\n仅结束计时，不会停止计算程序。")
        finally:
            self.polling = False
        if confirmed:
            self.request({"action": "finish", "id": row["id"]}, lambda _: self.refresh(), True)

    def correct(self):
        row = self.selected()
        if not row:
            return
        self.polling = True
        try:
            end = simpledialog.askstring("补填 / 更正结束", f"{row['student']}，开始于 {stamp(row['started'])}\n请填写实际结束时间（北京时间，YYYY-MM-DD HH:MM:SS）：", initialvalue=stamp(row["ended"]) if row["ended"] else "", parent=self.root)
            if not end:
                return
            note = simpledialog.askstring("更正说明", "请说明原因（例如：昨天用完后忘记结束登记）。更正会保留审计记录。", parent=self.root)
            if not note:
                return
        finally:
            self.polling = False
        self.request({"action": "finish", "id": row["id"], "end": end, "note": note}, lambda _: self.refresh(), True)

    def export(self):
        self.polling = True
        try:
            folder = filedialog.askdirectory(title="选择报表保存文件夹", parent=self.root)
        finally:
            self.polling = False
        if not folder:
            return
        def save(data):
            try:
                paths = write_report(data["report"], folder)
                messagebox.showinfo("导出完成", "已导出两个 CSV 文件：\n" + "\n".join(str(p) for p in paths) + "\n\n跨月自动拆分；同一学生的重叠登记已在汇总中去重。")
            except OSError as exc:
                messagebox.showerror("无法保存报表", str(exc))
        month = self.month.get().strip()
        def fetch():
            if self.busy:
                self.root.after(150, fetch)
                return
            if hasattr(self, "solver_mode"):
                self.request({"action":"report","month":month}, save,
                    failure=lambda error:messagebox.showerror("月报读取失败", str(error), parent=self.root))
            else:
                self.request({"action":"report","month":month}, save)
        fetch()


def run(pipe, smoke=False):
    root = tk.Tk()
    App(root, pipe)
    if smoke:
        root.after(2000, root.destroy)
    root.mainloop()
