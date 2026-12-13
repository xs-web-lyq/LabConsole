"""In-app monthly overview: the same chart the service saves next to the CSVs."""
from datetime import datetime
import tkinter as tk
from tkinter import ttk, filedialog, messagebox

from portable_console.report_chart import render, preview_name
from local_usage.store import TZ

BG, INK, MUTED = "#f4f7fb", "#0f1f36", "#64748b"
FONT = "Microsoft YaHei UI"


def shift(month, delta):
    year, number = map(int, month.split("-"))
    number += delta
    year += (number-1)//12
    number = (number-1) % 12 + 1
    return f"{year:04d}-{number:02d}"


class ReportWindow:
    def __init__(self, app, month):
        self.app, self.month, self.report, self.image = app, month, None, None
        self.window = top = tk.Toplevel(app.root)
        top.title("月度报表预览")
        top.configure(bg=BG)
        top.geometry("1180x860")
        top.minsize(820, 620)
        top.transient(app.root)
        bar = tk.Frame(top, bg=BG, padx=20, pady=14)
        bar.pack(fill="x")
        ttk.Button(bar, text="‹ 上月", command=lambda: self.load(shift(self.month, -1))).pack(side="left")
        self.title = tk.Label(bar, text="", bg=BG, fg=INK, font=(FONT,14,"bold"), width=12)
        self.title.pack(side="left", padx=10)
        ttk.Button(bar, text="下月 ›", command=lambda: self.load(shift(self.month, 1))).pack(side="left")
        ttk.Button(bar, text="导出汇总 + 明细 CSV", command=self.export).pack(side="right")
        ttk.Button(bar, text="保存图片", style="Primary.TButton", command=self.save).pack(side="right", padx=8)
        self.canvas = tk.Label(top, bg=BG, text="正在生成预览…", fg=MUTED, font=(FONT,11))
        self.canvas.pack(fill="both", expand=True, padx=20, pady=(0,18))
        self.canvas.bind("<Configure>", lambda _e: self.fit())
        self.load(month)

    def load(self, month):
        if month > datetime.now(TZ).strftime("%Y-%m") or month < "2000-01":
            messagebox.showinfo("月份范围", "请选择 2000 年 1 月至本月之间的月份。", parent=self.window)
            return
        self.month = month
        self.report = self.image = None
        self.canvas.configure(image="", text="正在生成预览…")
        self.title.configure(text=month)
        def show(data):
            if not self.window.winfo_exists() or self.month != month:
                return
            self.report = data["report"]
            try:
                self.image = render(self.report)
            except Exception as exc:
                self.image = None
                self.canvas.configure(image="", text=f"预览生成失败：{exc}")
                return
            self.fit()
        def ask():
            if not self.window.winfo_exists() or self.month != month:
                return
            if self.app.busy:  # The shared connection is refreshing; try again shortly.
                self.window.after(200, ask)
                return
            def failed(error):
                if self.window.winfo_exists() and self.month == month:
                    self.canvas.configure(image="", text="月报读取失败，请重试。"+str(error))
            self.app.request({"action": "report", "month": month}, show, failure=failed)
        ask()

    def fit(self):
        if self.image is None:
            return
        from PIL import Image, ImageTk
        width = max(200, self.canvas.winfo_width())
        height = max(150, self.canvas.winfo_height())
        scale = min(width/self.image.width, height/self.image.height)
        size = (max(1, int(self.image.width*scale)), max(1, int(self.image.height*scale)))
        self.photo = ImageTk.PhotoImage(self.image.resize(size, Image.LANCZOS))
        self.canvas.configure(image=self.photo, text="")

    def save(self):
        if self.image is None:
            return
        path = filedialog.asksaveasfilename(parent=self.window, title="保存月报图片", defaultextension=".png",
                                            initialfile=preview_name(self.report), filetypes=[("PNG 图片", "*.png")])
        if path:
            try:
                self.image.save(path)
                messagebox.showinfo("已保存", path, parent=self.window)
            except OSError as exc:
                messagebox.showerror("无法保存", str(exc), parent=self.window)

    def export(self):
        self.app.month.set(self.month)
        self.app.export()
