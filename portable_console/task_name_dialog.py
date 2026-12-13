"""One task label at a new Fluent launch; never asks for resource estimates."""


def prompt_task_title(initial=""):
    import tkinter as tk
    from tkinter import messagebox, ttk
    from portable_console.platform import apply_icon

    root = tk.Tk()
    root.title("启动 Fluent · 算例名称")
    root.configure(bg="#f3f7fc")
    root.resizable(False, False)
    apply_icon(root)
    result = None
    frame = tk.Frame(root, bg="#f3f7fc", padx=24, pady=20)
    frame.pack(fill="both", expand=True)
    tk.Label(frame, text="这次运行的算例叫什么？", font=("Microsoft YaHei UI", 14, "bold"),
             fg="#142b44", bg="#f3f7fc").pack(anchor="w")
    tk.Label(frame, text="沿用当前使用人登记；核数读取 Fluent 启动设置。",
             font=("Microsoft YaHei UI", 9), fg="#66788b", bg="#f3f7fc").pack(anchor="w", pady=(8, 18))
    tk.Label(frame, text="算例名称", font=("Microsoft YaHei UI", 10),
             fg="#243c56", bg="#f3f7fc").pack(anchor="w")
    value = tk.StringVar(value=initial)
    entry = ttk.Entry(frame, textvariable=value, width=43, font=("Microsoft YaHei UI", 11))
    entry.pack(fill="x", pady=(6, 8), ipady=4)
    tk.Label(frame, text="名称用于任务明细；原有计时和月度统计规则保持不变。",
             font=("Microsoft YaHei UI", 9), fg="#66788b", bg="#f3f7fc").pack(anchor="w")

    def submit(event=None):
        nonlocal result
        title = value.get().strip()
        if not title or len(title) > 120 or any(ord(c) < 32 for c in title):
            messagebox.showwarning("算例名称", "请输入算例名称，最多 120 个字符，不支持换行。", parent=root)
            entry.focus_set()
            return
        result = title
        root.destroy()

    def cancel(event=None):
        root.destroy()

    buttons = tk.Frame(frame, bg="#f3f7fc")
    buttons.pack(fill="x", pady=(20, 0))
    ttk.Button(buttons, text="继续启动", command=submit).pack(side="right", padx=(8, 0))
    ttk.Button(buttons, text="取消启动", command=cancel).pack(side="right")
    root.protocol("WM_DELETE_WINDOW", cancel)
    root.bind("<Return>", submit)
    root.bind("<Escape>", cancel)
    root.update_idletasks()
    width, height = root.winfo_reqwidth(), root.winfo_reqheight()
    root.geometry(f"+{max(0, (root.winfo_screenwidth()-width)//2)}+{max(0, (root.winfo_screenheight()-height)//3)}")
    root.after(100, entry.focus_set)
    root.mainloop()
    return result
