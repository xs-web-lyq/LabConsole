"""Auxiliary local labels/state view. No solver controls and no new accounting."""
import threading
from datetime import datetime, timezone, timedelta


def open_task_details(app):
    import tkinter as tk
    from tkinter import messagebox, ttk
    from agent.ipc import call
    from portable_console.platform import PIPE, data_dir

    previous = getattr(app, "task_details_window", None)
    if previous is not None and previous.winfo_exists():
        previous.lift()
        return
    window = tk.Toplevel(app.root)
    app.task_details_window = window
    window.title("历史会话明细 · 辅助查看")
    window.geometry("1050x460")
    window.minsize(760, 360)
    window.configure(bg="#f3f7fc")
    panel = tk.Frame(window, bg="#f3f7fc", padx=20, pady=18)
    panel.pack(fill="both", expand=True)
    tk.Label(panel, text="本机 Fluent 会话", font=("Microsoft YaHei UI", 15, "bold"),
             fg="#142b44", bg="#f3f7fc").pack(anchor="w")
    tk.Label(panel, text="旧版辅助明细，标签可选；不操作 Fluent，也不作为新纯求解报表的账本。",
             font=("Microsoft YaHei UI", 9), fg="#66788b", bg="#f3f7fc").pack(anchor="w", pady=(6, 12))
    table_frame = ttk.Frame(panel)
    columns = ("student", "title", "cores", "state", "created", "ended")
    table = ttk.Treeview(table_frame, columns=columns, show="headings", selectmode="browse", height=5)
    for key, title, width in (("student", "使用人", 105), ("title", "算例名称", 230),
                              ("cores", "并行核数", 75), ("state", "状态", 110),
                              ("created", "启动时间", 155), ("ended", "退出时间", 155)):
        table.heading(key, text=title)
        table.column(key, width=width, minwidth=65)
    scroll = ttk.Scrollbar(table_frame, orient="vertical", command=table.yview)
    table.configure(yscrollcommand=scroll.set)
    scroll.pack(side="right", fill="y")
    table.pack(side="left", fill="both", expand=True)
    editor = tk.Frame(panel, bg="#f3f7fc")
    tk.Label(editor, text="标签（选填）", bg="#f3f7fc", fg="#243c56").pack(side="left")
    title_value = tk.StringVar()
    title_entry = ttk.Entry(editor, textvariable=title_value, width=40, state="disabled")
    title_entry.pack(side="left", fill="x", expand=True, padx=10)
    status = tk.StringVar(value="正在读取本机会话…")
    tk.Label(panel, textvariable=status, bg="#f3f7fc", fg="#66788b", wraplength=960,
             justify="left", anchor="w").pack(side="bottom", fill="x")
    editor.pack(side="bottom", fill="x", pady=(14, 8))
    table_frame.pack(fill="both", expand=True)
    rows = {}
    busy = False
    labels = {"starting": "启动中", "loading": "加载中", "ready": "就绪", "running": "计算中",
              "paused": "已暂停", "stopped": "已停止", "unknown": "状态待确认"}

    def date(value):
        return datetime.fromtimestamp(value, timezone(timedelta(hours=8))).strftime("%m-%d %H:%M:%S") if value is not None else "—"

    def selected(event=None):
        chosen = table.selection()
        item = rows.get(chosen[0]) if chosen else None
        title_value.set(item.get("title") or "" if item else "")
        editable = bool(item and item.get("editable") and not busy)
        title_entry.configure(state="normal" if editable else "disabled")
        save_button.configure(state="normal" if editable else "disabled")
        if item:
            status.set("修改的只是任务标签；同窗口换 Case 后可更新名称，原使用人与计时保持不变。" if editable
                       else "此会话只读：只有原操作登记仍有效时才能改名，交接后的旧会话仍归原使用人。")

    def request(body, completed):
        nonlocal busy
        if busy:
            return
        busy = True
        save_button.configure(state="disabled")
        refresh_button.configure(state="disabled")
        def finish(result, error):
            nonlocal busy
            if not window.winfo_exists():
                return
            busy = False
            refresh_button.configure(state="normal")
            selected()
            if error:
                status.set(str(error))
            else:
                completed(result)
        def worker():
            try:
                result, error = call(app.pipe, body, expected_server_root=data_dir()/"runtime" if app.pipe == PIPE else None), None
            except Exception as exc:
                result, error = None, exc
            try:
                window.after(0, finish, result, error)
            except (RuntimeError, tk.TclError):
                pass
        threading.Thread(target=worker, daemon=True).start()

    def refresh():
        status.set("正在读取本机会话…")
        def display(result):
            rows.clear()
            table.delete(*table.get_children())
            for item in sorted(result.get("tasks", []), key=lambda v: v["started"], reverse=True):
                rows[item["id"]] = item
                state = "会话已退出" if item.get("ended") is not None else labels.get(item.get("state"), "状态待确认")
                table.insert("", "end", iid=item["id"], values=(item["student"], item.get("title") or "未知",
                             item.get("cores") if item.get("cores") is not None else "未知", state,
                             date(item.get("started")), date(item.get("ended"))))
            status.set(f"已读取 {len(rows)} 个会话。这里没有停止、启动或修改计算参数的操作。")
        request({"action": "task_list"}, display)

    def rename():
        chosen = table.selection()
        item = rows.get(chosen[0]) if chosen else None
        if not item or not item.get("editable"):
            return
        title = title_value.get().strip()
        if len(title) > 120 or any(ord(c) < 32 for c in title):
            messagebox.showwarning("可选标签", "标签最多 120 个字符，不支持换行；可以留空。", parent=window)
            return
        def saved(result):
            item["title"] = title
            title_value.set(title)
            table.set(item["id"], "title", title)
            status.set("名称已保存，使用人和计时未改变。")
        request({"action": "task_rename", "id": item["id"], "title": title}, saved)

    save_button = ttk.Button(editor, text="保存名称", command=rename, state="disabled")
    save_button.pack(side="left")
    refresh_button = ttk.Button(editor, text="刷新", command=refresh)
    refresh_button.pack(side="left", padx=(8, 0))
    table.bind("<<TreeviewSelect>>", selected)
    refresh()
