"""Local registration and passive solver accounting; never a launch permission UI."""
from datetime import datetime
import queue
import threading
import uuid
import tkinter as tk
from tkinter import ttk, messagebox

from agent.ipc import call
from local_usage.app import App as LedgerApp
from local_usage.store import TZ, stamp
from portable_console import autostart, live_migration
from portable_console.platform import PIPE, elevated, data_dir, asset, apply_icon
from portable_console.version import VERSION
from portable_console.platform import helper_exit_code

BG = "#f4f7fb"
SURFACE = "#ffffff"
BORDER = "#e2e8f0"
NAVY = "#0f1f36"
NAVY_HOVER = "#1a2f4f"
BLUE = "#2563eb"
BLUE_SOFT = "#eaf1ff"
GREEN = "#059669"
AMBER = "#c2410c"
RED = "#dc2626"
INK = "#0f1f36"
MUTED = "#64748b"
FONT = "Microsoft YaHei UI"
ICONS = "Segoe Fluent Icons"
TITLE = "研算 · 服务器控制台 "+VERSION
PASSIVE_CAPABILITIES = frozenset(("solver_usage_v1", "archive_registration", "solver_confirmation"))
LEGACY_WRITABLE_BACKENDS = frozenset(("2.5.9", "2.5.10", "2.5.11"))


def icon_font(root):
    import tkinter.font as tkfont
    families = set(tkfont.families(root))
    return next((name for name in (ICONS, "Segoe MDL2 Assets") if name in families), FONT)


def compatible_backend(version):
    # Client-only refresh fixes retain the preceding service's protocol.
    # Opening a fixed client must not replace that already running service.
    previous = {
        "2.5.5": ("2.5.4",),
        "2.5.10": ("2.5.9",),
        "2.5.11": ("2.5.10", "2.5.9"),
        "2.6.1": ("2.6.0",),
        "2.6.2": ("2.6.0", "2.6.1"),
        "2.6.3": ("2.6.0", "2.6.1", "2.6.2"),
        "2.6.4": ("2.6.0", "2.6.1", "2.6.2", "2.6.3"),
        "2.6.5": ("2.6.0", "2.6.1", "2.6.2", "2.6.3", "2.6.4"),
        "2.6.6": ("2.6.0", "2.6.1", "2.6.2", "2.6.3", "2.6.4", "2.6.5"),
        "2.6.7": ("2.6.0", "2.6.1", "2.6.2", "2.6.3", "2.6.4", "2.6.5", "2.6.6"),
        "2.6.9": tuple(f"2.6.{n}" for n in range(9)),
        "2.6.8": ("2.6.0", "2.6.1", "2.6.2", "2.6.3", "2.6.4", "2.6.5", "2.6.6", "2.6.7"),
    }
    # 2.6 introduces a separate passive accounting protocol. Older backends are
    # readable for historical reports but must not be treated as this service.
    return version == VERSION or version in previous.get(VERSION, ())


def backend_mode(version, capabilities=()):
    if compatible_backend(version) and PASSIVE_CAPABILITIES.issubset(capabilities or ()):
        return "solver"
    # These releases have the safe legacy handoff protocol. Keep registration
    # usable while their installed IFEO rules await the passive migration.
    return "legacy" if version in LEGACY_WRITABLE_BACKENDS else "readonly"


class ConsoleApp(LedgerApp):
    def __init__(self, root, pipe=PIPE, auto_setup=True):
        self.root, self.pipe, self.owner, self.rows = root, pipe, "", {}
        self.busy = self.polling = False
        self.mutating = False
        self.pending_mutation = None
        self.awaiting_readback = False
        self.current = set()
        self.finishable = set()
        self.legacy_handoff_ids = set()
        self.targets = []
        self.gate_info = {"unavailable": True}
        self.auto_setup = auto_setup
        self.setup_attempted = False
        self.first_response = False
        self.registered = False
        self.legacy_pending = False
        self.connected=False
        self.solver_mode = False
        self.old_backend_readonly = False
        self.backend_version = None
        self.archiveable = set()
        self.setup_running=False
        self.setup_handle=None
        self.connection_error="正在连接本机服务"
        self.glyphs = icon_font(root)
        root.title(TITLE)
        apply_icon(root)
        root.geometry("1200x830")
        root.minsize(1080, 770)
        root.configure(bg=BG)
        self.style_widgets(root)
        self.build_sidebar(root)
        main = tk.Frame(root, bg=BG)
        main.pack(side="left", fill="both", expand=True, padx=28, pady=24)
        self.build_header(main)
        self.build_cards(main)
        self.build_form(main)
        # Bottom rows are packed first so a short window shrinks the list, not them.
        self.status = tk.StringVar(value="登记使用人后照常计算；结束并归档不停止已有任务，求解统计只计可靠观测。")
        tk.Label(main, textvariable=self.status, bg=BG, fg=MUTED, wraplength=900, justify="left", font=(FONT,9)).pack(side="bottom", anchor="w", pady=(10,0))
        self.build_reports(main)
        self.build_table(main)
        self.update_autostart()
        root.after(200, self.refresh)
        root.after(30000, self.tick)

    def style_widgets(self, root):
        style = ttk.Style(root)
        style.theme_use("clam")
        style.configure("TFrame", background=BG)
        style.configure("TLabel", background=BG, foreground=INK, font=(FONT,10))
        style.configure("TButton", background=SURFACE, foreground=INK, font=(FONT,10), padding=(14,8), borderwidth=1, bordercolor=BORDER, lightcolor=SURFACE, darkcolor=SURFACE, focuscolor=SURFACE)
        style.map("TButton", background=[("active", "#eef3fa"), ("disabled", "#f1f5f9")], foreground=[("disabled", "#a0acbd")])
        style.configure("Primary.TButton", background=BLUE, foreground="white", font=(FONT,10,"bold"), bordercolor=BLUE, lightcolor=BLUE, darkcolor=BLUE, focuscolor=BLUE)
        style.map("Primary.TButton", background=[("active", "#1d4ed8"), ("disabled", "#a9bde6")], bordercolor=[("disabled", "#a9bde6")], foreground=[("disabled", "white")])
        style.configure("Accent.TButton", background=BLUE_SOFT, foreground=BLUE, font=(FONT,10,"bold"), bordercolor=BLUE_SOFT, lightcolor=BLUE_SOFT, darkcolor=BLUE_SOFT, focuscolor=BLUE_SOFT)
        style.map("Accent.TButton", background=[("active", "#d8e5ff")])
        style.configure("Link.TButton", background=SURFACE, foreground=BLUE, font=(FONT,9), padding=(6,2), borderwidth=0, focuscolor=SURFACE)
        style.map("Link.TButton", background=[("active", BLUE_SOFT)])
        style.configure("TEntry", fieldbackground="#f8fafc", bordercolor=BORDER, lightcolor=BORDER, darkcolor=BORDER, padding=8)
        style.map("TEntry", bordercolor=[("focus", BLUE)], lightcolor=[("focus", BLUE)], fieldbackground=[("focus", SURFACE)])
        style.configure("Treeview", background=SURFACE, fieldbackground=SURFACE, foreground=INK, rowheight=40, borderwidth=0, font=(FONT,10))
        style.configure("Treeview.Heading", background="#f1f5f9", foreground=MUTED, font=(FONT,9,"bold"), padding=(10,10), relief="flat", borderwidth=0)
        style.map("Treeview.Heading", background=[("active", "#e8eef6")])
        style.map("Treeview", background=[("selected", "#dbeafe")], foreground=[("selected", "#1e3a8a")])
        style.configure("Vertical.TScrollbar", background="#e2e8f0", troughcolor=SURFACE, bordercolor=SURFACE, arrowcolor=MUTED, lightcolor="#e2e8f0", darkcolor="#e2e8f0")
        style.configure("TCheckbutton", background=SURFACE, foreground=INK, font=(FONT,10))
        style.map("TCheckbutton", background=[("active", SURFACE)])

    def build_sidebar(self, root):
        sidebar = tk.Frame(root, bg=NAVY, width=210)
        sidebar.pack(side="left", fill="y")
        sidebar.pack_propagate(False)
        brand = tk.Frame(sidebar, bg=NAVY)
        brand.pack(fill="x", padx=22, pady=(28,30))
        try:
            self.logo = tk.PhotoImage(file=str(asset("logo-48.png")))
            tk.Label(brand, image=self.logo, bg=NAVY).pack(side="left")
        except tk.TclError:
            self.logo = None
        words = tk.Frame(brand, bg=NAVY)
        words.pack(side="left", padx=(12,0))
        tk.Label(words, text="研算", bg=NAVY, fg="white", font=(FONT,20,"bold")).pack(anchor="w")
        tk.Label(words, text="SERVER CONSOLE", bg=NAVY, fg="#7f93b0", font=("Segoe UI",8,"bold")).pack(anchor="w")
        tk.Label(sidebar, text="工作台", bg=NAVY, fg="#5d7290", font=(FONT,9)).pack(anchor="w", padx=26, pady=(0,6))
        self.nav_items = []
        for text, glyph, command, active in [
            ("使用登记", "\uE70F", self.focus_registration, True),
            ("批次与归档", "\uE8B7", self.history_reports, False),
            ("周报预览", "\uE787", lambda: self.report_shortcut("week"), False),
            ("导出周报", "\uE896", lambda: self.report_shortcut("week", True), False),
            ("月报预览", "\uE9F9", lambda: self.report_shortcut("month"), False),
            ("导出月报", "\uE896", lambda: self.report_shortcut("month", True), False),
            ("ANSYS 门禁", "\uE72E", self.settings, False),
            ("开机自启动", "\uE7E8", self.autostart_dialog, False),
            ("修复 / 更新服务", "\uE90F", self.setup, False),
        ]:
            self.nav(sidebar, text, glyph, command, active)
        foot = tk.Frame(sidebar, bg=NAVY)
        foot.pack(side="bottom", fill="x", padx=12, pady=16)
        tk.Frame(foot, bg="#22395a", height=1).pack(fill="x", pady=(0,14))
        self.nav(foot, "检查更新", "", self.check_updates, False)
        self.nav(foot, "使用说明", "", self.help, False)
        tk.Label(foot, text="本机数据 · 无需云端", bg=NAVY, fg="#94a6bf", font=(FONT,9)).pack(anchor="w")
        tk.Label(foot, text="便携版 "+VERSION, bg=NAVY, fg="#5d7290", font=(FONT,9)).pack(anchor="w", pady=(2,0))

    def nav(self, sidebar, text, glyph, command, active):
        background = NAVY_HOVER if active else NAVY
        row = tk.Frame(sidebar, bg=background, cursor="hand2")
        row.pack(fill="x", padx=12, pady=2)
        tk.Frame(row, bg=BLUE if active else background, width=3).pack(side="left", fill="y")
        icon = tk.Label(row, text=glyph, bg=background, fg="white" if active else "#8ea2bf", font=(self.glyphs,12))
        icon.pack(side="left", padx=(14,10), pady=8)
        label = tk.Label(row, text=text, bg=background, fg="white" if active else "#c3cfdf", font=(FONT,10,"bold" if active else "normal"))
        label.pack(side="left")
        parts = [row, icon, label]
        def hover(on):
            if active:
                return
            for part in parts:
                part.configure(bg=NAVY_HOVER if on else NAVY)
        for part in parts:
            part.bind("<Enter>", lambda _e: hover(True))
            part.bind("<Leave>", lambda _e: hover(False))
            part.bind("<Button-1>", lambda _e: command())

    def build_header(self, main):
        header = tk.Frame(main, bg=BG)
        header.pack(fill="x")
        left = tk.Frame(header, bg=BG)
        left.pack(side="left")
        tk.Label(left, text="服务器使用登记", bg=BG, fg=INK, font=(FONT,22,"bold")).pack(anchor="w")
        self.identity = tk.StringVar(value="正在连接本机服务…")
        tk.Label(left, textvariable=self.identity, bg=BG, fg=MUTED, font=(FONT,10)).pack(anchor="w", pady=(4,0))
        self.pill = tk.Frame(header, bg="#fff7ed", padx=12, pady=6)
        self.pill.pack(side="right", anchor="n", pady=(6,0))
        self.pill_dot = tk.Label(self.pill, text="●", bg="#fff7ed", fg=AMBER, font=(FONT,9))
        self.pill_dot.pack(side="left")
        self.pill_text = tk.Label(self.pill, text="正在连接", bg="#fff7ed", fg=AMBER, font=(FONT,9,"bold"))
        self.pill_text.pack(side="left", padx=(5,0))

    def set_pill(self, ok, text):
        bg, fg = ("#ecfdf5", GREEN) if ok else ("#fef2f2", RED)
        for widget in (self.pill, self.pill_dot, self.pill_text):
            widget.configure(bg=bg)
        self.pill_dot.configure(fg=fg)
        self.pill_text.configure(fg=fg, text=text)

    def build_cards(self, main):
        cards = tk.Frame(main, bg=BG)
        cards.pack(fill="x", pady=(20,0))
        self.cards, self.card_labels = {}, {}
        specs = [("mine", "当前使用登记", "", "等待连接"), ("active", "主记录", "", "—"),
                 ("gate", "ANSYS 门禁", "\uE72E", "等待连接"), ("boot", "开机自启动", "", "检测中")]
        for index, (key, label, glyph, value) in enumerate(specs):
            card = tk.Frame(cards, bg=SURFACE, highlightbackground=BORDER, highlightthickness=1)
            card.grid(row=0, column=index, sticky="nsew", padx=(0,12 if index<len(specs)-1 else 0))
            cards.columnconfigure(index, weight=1, uniform="cards")
            body = tk.Frame(card, bg=SURFACE, padx=16, pady=14)
            body.pack(fill="both", expand=True)
            top = tk.Frame(body, bg=SURFACE)
            top.pack(fill="x")
            tk.Label(top, text=glyph, bg=BLUE_SOFT, fg=BLUE, font=(self.glyphs,11), width=2, pady=3).pack(side="left")
            tk.Label(top, text=label, bg=SURFACE, fg=MUTED, font=(FONT,9)).pack(side="left", padx=(9,0))
            if key == "boot":
                ttk.Button(top, text="设置", style="Link.TButton", command=self.autostart_dialog).pack(side="right")
            elif key == "gate":
                ttk.Button(top, text="检查", style="Link.TButton", command=self.settings).pack(side="right")
            self.cards[key] = tk.StringVar(value=value)
            self.card_labels[key] = tk.Label(body, textvariable=self.cards[key], bg=SURFACE, fg=INK, font=(FONT,15,"bold"))
            self.card_labels[key].pack(anchor="w", pady=(10,0))

    def card(self, key, text, tone=INK):
        self.cards[key].set(text)
        self.card_labels[key].configure(fg=tone)

    def build_form(self, main):
        form = tk.Frame(main, bg=SURFACE, highlightbackground=BORDER, highlightthickness=1, padx=18, pady=14)
        form.pack(fill="x", pady=(14,12))
        tk.Label(form, text="开始一次使用", bg=SURFACE, fg=INK, font=(FONT,11,"bold")).grid(row=0, column=0, columnspan=3, sticky="w")
        tk.Label(form, text="首次准备和加载不计入求解时长", bg=SURFACE, fg=MUTED, font=(FONT,9)).grid(row=0, column=2, sticky="e")
        self.fields = {}
        for index, (key,label,width) in enumerate([("student","姓名",18), ("student_id","学号 / 唯一编号",24)]):
            tk.Label(form, text=label, bg=SURFACE, fg=MUTED, font=(FONT,9)).grid(row=1, column=index, sticky="w", padx=(0,12), pady=(10,0))
            variable = tk.StringVar()
            self.fields[key] = variable
            if key == "student":
                self.name_box = ttk.Combobox(form, textvariable=variable, width=width, font=(FONT,10))
                self.name_box.grid(row=2, column=index, sticky="ew", padx=(0,12), pady=(5,0))
                self.name_box.bind("<<ComboboxSelected>>", lambda _e: self.pick_person())
            else:
                ttk.Entry(form, textvariable=variable, width=width, font=(FONT,10)).grid(row=2, column=index, sticky="ew", padx=(0,12), pady=(5,0))
            form.columnconfigure(index, weight=1)
        self.start_button = ttk.Button(form, text="开始使用", style="Primary.TButton", command=self.start)
        self.start_button.grid(row=2, column=2, sticky="ew", pady=(5,0), ipadx=10)
        self.start_button.configure(state="disabled")
        tk.Label(form, text="可选择最近登记的人；Python / Workbench 批量计算无需逐算例填写名称或用途", bg=SURFACE, fg=MUTED, font=(FONT,8)).grid(row=3, column=0, columnspan=3, sticky="w", pady=(6,0))
        self.load_people(prefill=True)
        self.build_gate_banner(main)

    def load_people(self, prefill=False):
        from portable_console import people
        self.people = people.recent()
        self.name_box.configure(values=[f"{p['student']}（{p['student_id']}）" for p in self.people])
        # Recent identities remain selectable, but never silently reuse the last student.

    def fill_person(self, person):
        self.fields["student"].set(person["student"])
        self.fields["student_id"].set(person["student_id"])
        if "purpose" in self.fields:
            self.fields["purpose"].set("")

    def pick_person(self):
        index = self.name_box.current()
        if 0 <= index < len(self.people):
            self.fill_person(self.people[index])

    def start(self):
        if getattr(self, "old_backend_readonly", False):
            self.status.set("当前后台只提供旧口径历史。请使用左侧“修复 / 更新服务”后开始使用。")
            return
        values = {key: var.get().strip() for key, var in self.fields.items()}
        values["purpose"] = ""
        def done(_):
            from portable_console import people
            people.remember(values["student"], values["student_id"], values["purpose"])
            self.load_people()
            self.refresh()
        self.request({"action": "start", **values}, done, True)

    def focus_registration(self):
        if not self.connected:
            self.refresh()
            return
        if self.registered:
            selected = next((rid for rid in self.current if self.tree.exists(rid)), None)
            if selected:
                self.tree.selection_set(selected)
                self.tree.see(selected)
                self.tree.focus_set()
            return
        self.name_box.focus_set()

    def history_reports(self):
        from portable_console.solver_usage_dialog import open_solver_usage
        if not self._reports_ready():
            return
        if not self.solver_mode:
            messagebox.showinfo("批次与归档", "当前后台只提供旧版登记。可以结束旧登记、预览或导出旧月报。2.5 版可从首页点“运行中迁移”启用批次归档，无需等待算例结束。", parent=self.root)
            return
        previous = getattr(self, "solver_usage_window", None)
        view = open_solver_usage(self)
        view.tabs.select(view.batch_tab)
        if view is previous:
            view.all_batches()

    def _reports_ready(self):
        if self.connected:
            return True
        self.refresh()
        self.status.set("本机统计服务未连接，正在重新核对。连接恢复后可查看和导出报表。")
        return False

    def report_shortcut(self, period, export=False):
        from portable_console.solver_usage_dialog import open_solver_usage, current_friday
        if not self._reports_ready():
            return
        if period == "month" and not self._valid_month():
            return
        if not self.solver_mode:
            if period == "month":
                return self.export() if export else self.preview_report()
            messagebox.showinfo("周报预览", "当前后台仅支持旧口径月报。2.5 版可从首页选择“运行中迁移”启用纯求解周报。", parent=self.root)
            return
        view = open_solver_usage(self)
        view.tabs.select(view.report_tab)
        view.period.set("月报" if period == "month" else "周报")
        view.period_value.set(self.month.get().strip() if period == "month" else current_friday())
        if export:
            view.export_report()
        else:
            view.load_report()

    def build_gate_banner(self, main):
        """Passive status only: no enable/repair button can block a solver launch."""
        self.banner = tk.Frame(main, bg=BLUE_SOFT, padx=16, pady=11)
        self.banner.pack(fill="x", pady=(0,12))
        self.banner_icon = tk.Label(self.banner, text="\uE7BA", bg=BLUE_SOFT, fg=BLUE, font=(self.glyphs,14))
        self.banner_icon.pack(side="left", padx=(0,10))
        texts = tk.Frame(self.banner, bg=BLUE_SOFT)
        texts.pack(side="left", fill="x", expand=True)
        self.banner_title = tk.Label(texts, text="正在读取本机统计状态…", bg=BLUE_SOFT, fg=INK, font=(FONT,10,"bold"), anchor="w")
        self.banner_title.pack(fill="x")
        self.banner_text = tk.Label(texts, text="", bg=BLUE_SOFT, fg=MUTED, font=(FONT,9), anchor="w", justify="left", wraplength=860)
        self.banner_text.pack(fill="x", pady=(2,0))
        self.banner_buttons = {}
        self.migration_button = ttk.Button(self.banner, text="运行中迁移", command=self.migrate_live)
        self.banner_parts = [self.banner, self.banner_icon, texts, self.banner_title, self.banner_text]

    def set_gate_banner(self, info, registered):
        self.gate_info = dict(info)
        if info.get("unavailable"):
            self.card("gate", "待检查", MUTED)
        elif any(info.get(k) for k in ("needs_recovery", "enabled", "stale")):
            self.card("gate", "旧规则待查", AMBER)
        else:
            self.card("gate", "不拦截", GREEN)
        if info.get("unavailable"):
            tone, bg, fg, glyph = "unknown", BLUE_SOFT, MUTED, "\uE7BA"
            title = "本机统计连接待恢复"
            text = "保留上次确认的记录；本窗口不暂停、关闭或限制计算。恢复连接后可在“历史与报表”核对缺失时段。"
        elif info.get("needs_recovery") or info.get("enabled") or info.get("stale"):
            tone, bg, fg, glyph = "legacy", "#fff7ed", AMBER, "\uE7BA"
            title = "检测到旧版 ANSYS 拦截配置"
            text = "请管理员完成旁路服务迁移并核对旧规则。本窗口不再提供开启门禁入口，也不会为此操作已有 Fluent。"
        elif getattr(self, "solver_mode", False) and not registered:
            tone, bg, fg, glyph = "reminder", "#fff7ed", AMBER, "\uE7BA"
            title = "当前未登记 · Fluent 与批量计算照常启动"
            text = "批量计算前登记一次即可。已在运行且无法确认提交人的批次会保留为待核实，不会自动归给下一位使用人。"
        elif getattr(self, "solver_mode", False):
            tone, bg, fg, glyph = "passive", "#ecfdf5", GREEN, "\uE73E"
            title = "旁路求解统计 · 计算无需等待许可"
            text = "登记后照常运行 Python / Workbench 批次。准备和加载不计求解时长；未知时段不推算，可按批次人工确认并留痕。"
        else:
            tone, bg, fg, glyph = "legacy", BLUE_SOFT, BLUE, "\uE7BA"
            title = "当前后台仍使用旧统计口径"
            text = ("旧记录可能包含准备和加载时间；当前只读查看。请使用左侧“修复 / 更新服务”后使用新登记、归档和批次确认；历史月报保留原口径。"
                    if getattr(self, "old_backend_readonly", False) else
                    "可继续开始使用和结束旧版登记，旧口径可能包含准备和加载。请使用左侧“修复 / 更新服务”；新版归档、求解统计和人工确认在更新后使用，历史月报保留原口径。")
        offer_migration = (getattr(self,"pipe",None)==PIPE and
                           (str(getattr(self,"backend_version","")).startswith("2.5") or
                            (info.get("unavailable") and (data_dir()/"runtime").is_dir())))
        if hasattr(self,"migration_button"):
            if offer_migration:
                title="旧版登记可在线迁移 · 计算照常运行"
                text="迁移时暂停在旧窗口登记。迁移后请到“批次与归档”核对正在运行的脚本归属。"+(
                    "检测到旧启动规则，请管理员核对。" if info.get("enabled") or info.get("needs_recovery") else "")
                self.migration_button.pack(side="right",padx=(12,0))
            else:
                self.migration_button.pack_forget()
        for part in self.banner_parts:
            part.configure(bg=bg)
        self.banner_icon.configure(text=glyph, fg=fg)
        self.banner_title.configure(text=title)
        self.banner_text.configure(text=text, wraplength=600 if offer_migration or tone in self.banner_buttons else 860)
        for key, button in self.banner_buttons.items():
            if key == tone:
                button.pack(side="right", padx=(12,0))
            else:
                button.pack_forget()

    def build_table(self, main):
        heading = tk.Frame(main, bg=BG)
        heading.pack(fill="x", pady=(2,8))
        tk.Label(heading, text="本机登记记录", bg=BG, fg=INK, font=(FONT,11,"bold")).pack(side="left")
        self.show_all_link = tk.Label(heading, text="历史与报表", bg=BG, fg=BLUE, font=(FONT,9,"underline"), cursor="hand2")
        self.show_all_link.bind("<Button-1>", lambda _e: self.show_all_rows())
        self.list_note = tk.StringVar(value="仅主记录 · 已归档记录在历史中保留")
        tk.Label(heading, textvariable=self.list_note, bg=BG, fg=MUTED, font=(FONT,9)).pack(side="right")
        actions = ttk.Frame(main)
        actions.pack(side="bottom", fill="x", pady=(12,12))
        table = tk.Frame(main, bg=SURFACE, highlightbackground=BORDER, highlightthickness=1)
        table.pack(fill="both", expand=True)
        columns = ("student", "id", "purpose", "start", "duration", "state")
        self.tree = ttk.Treeview(table, columns=columns, show="headings", selectmode="browse", height=3)
        for col, label, width in zip(columns,["姓名","学号 / 编号","批次 / 口径","开始时间（北京）","可靠求解","状态"],[75,110,140,150,105,150]):
            self.tree.heading(col, text=label, anchor="w")
            self.tree.column(col, width=width, minwidth=65, anchor="w")
        self.tree.tag_configure("odd", background="#f8fafc")
        self.tree.tag_configure("pending", foreground=AMBER)
        self.tree.tag_configure("mine", foreground=BLUE)
        scroll = ttk.Scrollbar(table, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=scroll.set)
        self.tree.pack(side="left", fill="both", expand=True)
        scroll.pack(side="right", fill="y")
        self.end_button = ttk.Button(actions, text="结束并归档", command=self.finish)
        self.end_button.pack(side="left")
        self.end_button.configure(state="disabled")
        ttk.Button(actions, text="历史与报表", command=self.history_reports).pack(side="left", padx=8)
        self.tree.bind("<<TreeviewSelect>>", lambda _event: self.update_action_state())

    def build_reports(self, main):
        reports = tk.Frame(main, bg=BLUE_SOFT, padx=16, pady=12)
        reports.pack(side="bottom", fill="x")
        tk.Label(reports, text="", bg=BLUE_SOFT, fg=BLUE, font=(self.glyphs,12)).pack(side="left")
        tk.Label(reports, text="月度报表", bg=BLUE_SOFT, fg=INK, font=(FONT,10,"bold")).pack(side="left", padx=(8,0))
        self.month = tk.StringVar(value=datetime.now(TZ).strftime("%Y-%m"))
        ttk.Entry(reports, textvariable=self.month, width=10).pack(side="left", padx=10)
        ttk.Button(reports, text="导出汇总 + 明细", command=lambda: self.report_shortcut("month", True)).pack(side="left")
        ttk.Button(reports, text="预览图表", command=lambda: self.report_shortcut("month")).pack(side="left", padx=8)
        ttk.Button(reports, text="本周周报", command=lambda: self.report_shortcut("week")).pack(side="right")
        self.report_basis = tk.StringVar(value="正在核对报表口径")
        tk.Label(reports, textvariable=self.report_basis, bg=BLUE_SOFT, fg=MUTED, font=(FONT,9)).pack(side="right", padx=10)

    def update_autostart(self):
        try:
            info = autostart.tidy() if self.auto_setup else autostart.status()
        except OSError:
            self.card("boot", "无法读取", RED)
            return None
        tone = GREEN if info["machine_enabled"] or info["user"] else AMBER
        self.card("boot", autostart.describe(info), tone)
        return info

    def autostart_dialog(self):
        info = self.update_autostart() or {"machine": False, "machine_enabled": False, "user": False}
        dialog = tk.Toplevel(self.root)
        dialog.title("开机自启动")
        dialog.configure(bg=BG)
        dialog.resizable(False, False)
        dialog.transient(self.root)
        body = tk.Frame(dialog, bg=BG, padx=24, pady=22)
        body.pack(fill="both", expand=True)
        tk.Label(body, text="开机自启动", bg=BG, fg=INK, font=(FONT,17,"bold")).pack(anchor="w")
        tk.Label(body, text="开机任务负责统计。登录启动项控制登记窗口是否自动弹出。", bg=BG, fg=MUTED, font=(FONT,9), wraplength=500, justify="left").pack(anchor="w", pady=(4,14))

        def section(title, state, ok):
            box = tk.Frame(body, bg=SURFACE, highlightbackground=BORDER, highlightthickness=1, padx=16, pady=14)
            box.pack(fill="x", pady=(0,12))
            top = tk.Frame(box, bg=SURFACE)
            top.pack(fill="x")
            tk.Label(top, text=title, bg=SURFACE, fg=INK, font=(FONT,11,"bold")).pack(side="left")
            box.badge = tk.Label(top, text=state, bg="#ecfdf5" if ok else "#fff7ed", fg=GREEN if ok else AMBER, font=(FONT,9,"bold"), padx=8, pady=2)
            box.badge.pack(side="right")
            return box

        boot_label, boot_enabled = autostart.boot_status()
        boot_label += " · 已连接" if self.connected else " · 未连接"
        box = section("后台服务 · 开机自动运行", boot_label, boot_enabled and self.connected)
        migrated = self.pipe == live_migration.PIPE
        task_name = live_migration.TASK if migrated else autostart.MACHINE_NAME
        tk.Label(box, text=f"计划任务 {task_name} 在开机后自动运行，无需登录。", bg=SURFACE, fg=MUTED, font=(FONT,9), wraplength=470, justify="left").pack(anchor="w", pady=(8,10))
        def configure():
            dialog.destroy()
            self.setup()
        ttk.Button(box, text="修复 / 更新旁路后台（需管理员）", style="Primary.TButton", command=configure).pack(anchor="w")

        if migrated:
            label, complete = autostart.legacy_boot_status()
            box = section("旧版后台 · LabConsolePortable", label, complete)
            tk.Label(box, text="仅禁用已核实的 2.5 系列开机任务。保留当前进程和账本，不影响登录窗口。",
                     bg=SURFACE, fg=MUTED, font=(FONT,9), wraplength=470, justify="left").pack(anchor="w", pady=(6,8))
            def retire():
                dialog.destroy()
                self.disable_legacy_boot()
            ttk.Button(box, text="核验并禁用旧版自启", command=retire,
                       state="disabled" if complete or self.setup_running else "normal").pack(anchor="w")

        user_ok = info["machine_enabled"] or info["user"]
        box = section("登录后自动打开登记窗口", "已开启" if user_ok else "未开启", user_ok)
        enabled = tk.BooleanVar(value=info["user"] or info["machine_enabled"])
        def toggle():
            try:
                autostart.set_user(enabled.get())
                autostart.remember_choice()
            except OSError as exc:
                messagebox.showerror("未能更改", str(exc), parent=dialog)
            actual = self.update_autostart()
            if actual is None:
                enabled.set(user_ok)
                box.badge.configure(text="状态待核实", bg="#fff7ed", fg=AMBER)
            else:
                active = actual["machine_enabled"] or actual["user"]
                enabled.set(active)
                box.badge.configure(text="已开启" if active else "未开启",
                    bg="#ecfdf5" if active else "#fff7ed", fg=GREEN if active else AMBER)
        check = ttk.Checkbutton(box, text="仅当前 Windows 账号，无需管理员", variable=enabled, command=toggle)
        check.pack(anchor="w", pady=(8,0))
        if info["machine_enabled"]:
            check.configure(state="disabled")
            note = "管理员已为全部账号开启，无需单独设置。"
        elif info["machine"]:
            note = "全员登录项在任务管理器中已禁用。管理员可在空闲时通过上方按钮修复。"
        else:
            note = "此选项仅管理登录后打开登记窗口，后台开机任务需另行配置。"
        tk.Label(box, text=note, bg=SURFACE, fg=MUTED, font=(FONT,9), wraplength=470, justify="left").pack(anchor="w", pady=(4,0))
        ttk.Button(body, text="关闭", command=dialog.destroy).pack(anchor="e", pady=(4,0))
        dialog.update_idletasks()
        x = self.root.winfo_rootx() + (self.root.winfo_width()-dialog.winfo_width())//2
        y = self.root.winfo_rooty() + (self.root.winfo_height()-dialog.winfo_height())//3
        dialog.geometry(f"+{max(x,0)}+{max(y,0)}")
        dialog.grab_set()

    def update_action_state(self):
        committing = self.mutating or self.pending_mutation is not None
        if hasattr(self,"migration_button"):
            self.migration_button.configure(state="disabled" if committing or self.setup_running else "normal")
        committing = committing or getattr(self,"setup_running",False)
        ready = self.connected and not committing and not getattr(self, "awaiting_readback", False) and not getattr(self, "old_backend_readonly", False)
        modern = getattr(self, "solver_mode", False)
        can_start = not self.registered and (modern or not getattr(self, "legacy_pending", False))
        can_archive = getattr(self, "archiveable", set()) if modern else getattr(self, "finishable", self.current)
        self.start_button.configure(state="normal" if ready and can_start else "disabled")
        self.end_button.configure(state="normal" if ready and can_archive else "disabled")
        for widget in self.name_box.master.grid_slaves(row=2):
            if widget is not self.start_button:
                widget.configure(state="disabled" if self.registered or not ready else "normal")

    def request(self, body, success, mutation=False, failure=None):
        if mutation and getattr(self,"setup_running",False):
            self.status.set("服务切换中，登记未提交。请完成后重试。")
            return
        if self.busy:
            if mutation and not self.mutating and self.pending_mutation is None:
                self.pending_mutation = (dict(body), success, failure)
                self.status.set("正在完成状态刷新，随后提交本次操作…")
                self.update_action_state()
            return
        self.busy = True
        self.mutating = mutation
        if mutation:
            self.awaiting_readback = True
        self.update_action_state()
        def done(result, error, connection_failed, repairable, client_error):
            self.busy = False
            self.mutating = False
            pending, self.pending_mutation = self.pending_mutation, None
            if error:
                if connection_failed:
                    self.connected=False
                    self.connection_error=error
                    self.card("mine", "连接检查异常" if client_error else "连接待恢复", RED)
                    self.card("gate", "状态待确认", MUTED)
                    self.set_pill(False, "连接检查异常" if client_error else "连接待恢复")
                    self.set_gate_banner({"unavailable": True}, self.registered)
                if not self.setup_running:
                    self.status.set(error)
                if mutation:
                    messagebox.showerror("操作结果待确认" if connection_failed else "操作未完成",
                        error + ("\n请先等待列表刷新核对结果，避免重复提交。" if connection_failed else ""), parent=self.root)
                if pending:
                    messagebox.showerror("请求未提交", "状态刷新失败，本次操作尚未发送。\n" + error, parent=self.root)
                    if len(pending) > 2 and pending[2]:
                        pending[2](error)
                if failure:
                    failure(error)
            else:
                self.connected=True
                self.first_response = True
                if body.get("action") == "list":
                    self.awaiting_readback = False
                self.set_pill(True, "本机服务已连接")
                success(result)
            if pending and not error:
                # The read completed before the user's one explicit submission.
                # Never retry a mutation after it has been sent.
                self.request(pending[0], pending[1], True, pending[2] if len(pending) > 2 else None)
            self.update_action_state()
        def worker():
            connection_failed=False
            repairable = client_error = False
            try:
                # Refresh waits for the service's verified tracking pass. Large
                # running Jobs can take longer than the ordinary five seconds.
                # Mutation deadlines and their no-replay rule stay unchanged.
                options = {"timeout_ms": 30000} if body.get("action") in ("list", "solver_list", "solver_report", "solver_export", "solver_csv") and not mutation else {}
                pipe=self.pipe
                if pipe in (PIPE,live_migration.PIPE):
                    active=live_migration.active_key()
                    if pipe==live_migration.PIPE and not active:
                        raise PermissionError("迁移标记缺失，已禁止回退旧库")
                    if pipe==PIPE and active:
                        if body.get("action")!="list" or mutation:
                            raise ValueError("后台已切换，请先刷新登记列表。")
                        pipe=live_migration.PIPE
                        self.pipe=pipe
                result, error = call(pipe, body, expected_server_root=data_dir()/"runtime" if pipe in (PIPE,live_migration.PIPE) else None, **options), None
            except Exception as exc:
                result = None
                connection_failed=not isinstance(exc,ValueError)
                from portable_console.client_diagnostics import record_request_error
                log = record_request_error(body.get("action"))
                code=getattr(exc,"winerror",None)
                transport_error = isinstance(exc, OSError) or type(code) is int
                repairable = transport_error and not isinstance(exc, (PermissionError, TimeoutError)) and code in (2, 3, 53)
                if isinstance(exc,ValueError):
                    error=str(exc)
                elif isinstance(exc,TimeoutError) or code in (121, 231):
                    error="本机服务响应超时，正在重新读取状态。"
                elif isinstance(exc,PermissionError):
                    error="本机服务权限检查失败："+str(exc)+"。请点击左侧“修复 / 更新服务”。"
                elif not transport_error:
                    client_error = True
                    error=f"客户端通信异常（{type(exc).__name__}）。请使用修正版控制台。"
                else:
                    error=f"本机服务未连接（{type(exc).__name__}，代码 {code if code is not None else '未知'}）。请点击左侧“修复 / 更新服务”，允许 Windows 管理员确认。"
                if log:
                    error += " 详细记录：" + str(log)
            try:
                self.root.after(0, done, result, error, connection_failed, repairable, client_error)
            except (RuntimeError, tk.TclError):
                pass
        threading.Thread(target=worker, daemon=True).start()

    def refresh(self):
        def display(data):
            self.owner = data["owner"]
            self.backend_version = data.get("version")
            mode = backend_mode(self.backend_version, data.get("capabilities", ()))
            self.solver_mode = mode == "solver"
            self.old_backend_readonly = mode == "readonly"
            self.current = set(data["current_ids"])
            self.finishable = set(data.get("finishable_ids", data["current_ids"]))
            self.legacy_handoff_ids = set(data.get("legacy_handoff_ids", ()))
            self.legacy_pending = bool(data.get("legacy_pending_ids", data.get("legacy_current_ids")))
            previously_registered = self.registered
            self.registered = data["registered"]
            if previously_registered and not self.registered:
                for variable in self.fields.values():
                    variable.set("")
            if self.registered and not self.fields["student_id"].get():
                current_row = next((row for row in data["entries"] if row["id"] in self.current), None)
                if current_row:
                    self.fill_person(current_row)
            info = data.get("gate", {})
            self.targets = info.get("targets", [])
            self.identity.set(f"{data['server']['server_name']}    ·    Windows 账号：{self.owner}")
            self.card("mine", "已登记" if self.registered else "旧登记待交接" if self.legacy_pending else "未登记", GREEN if self.registered else AMBER if self.legacy_pending else BLUE)
            people = len({r["student_id"] for r in data["entries"] if r["ended"] is None})
            self.card("active", f"{people} 人 · {data.get('total', data['active_count'])} 条")
            if hasattr(self, "report_basis"):
                self.report_basis.set("仅可靠求解 · 含人工补记" if self.solver_mode else "旧版登记口径")
            self.set_gate_banner(info, self.registered)
            selected = self.tree.selection()
            self.tree.delete(*self.tree.get_children())
            from portable_console import people
            shown = ([row for row in data["entries"] if not row.get("archived")]
                     if self.solver_mode else people.visible(data["entries"], people.cleared_at()))
            hidden = len(data["entries"]) - len(shown)
            self.rows = {row["id"]: row for row in shown}
            self.archiveable = set(data.get("finishable_ids", ())) if self.solver_mode else set()
            self.end_button.configure(text="结束并归档" if self.solver_mode else "结束旧版登记")
            if self.solver_mode:
                counts=data.get("observation")
                if counts:
                    self.list_note.set(f"后台 {self.backend_version}    求解中 {counts['running']}    状态待核实 {counts['unknown']}    未归属 {counts['unassigned']}（未退出 {counts['active_unassigned']}）")
                else:
                    self.list_note.set(f"后台 {self.backend_version} · 使用「修复 / 更新服务」启用观测诊断")
            else:
                self.list_note.set(f"旧口径 · 已隐藏 {hidden} 条已结束记录" if hidden else "旧口径记录 · 纯求解统计需旁路后台")
            if hidden or self.solver_mode:
                self.show_all_link.pack(side="right", padx=(8,0))
            else:
                self.show_all_link.pack_forget()
            for index, row in enumerate(self.rows.values()):
                observed = row.get("last_seen") if row.get("tracked") and row.get("last_seen") is not None else row["started"]
                seconds = (row.get("solver_seconds", 0) if self.solver_mode else
                           row.get("usage_seconds",max(0,(row["ended"] if row["ended"] is not None else observed)-row["started"])))
                pending = row["ended"] is None
                state = self.row_status(row, seconds)
                tags = ("mine",) if row["id"] in self.current else ("pending",) if pending else ()
                basis = ("旧口径历史" if row.get("legacy") else f"{row.get('batch_count', 0)} 个批次") if self.solver_mode else "旧登记口径"
                duration = f"{seconds/3600:.2f} 小时" if self.solver_mode else f"旧 {seconds/3600:.2f} 小时"
                self.tree.insert("", "end", iid=row["id"], values=(row["student"], row["student_id"], basis, stamp(row["started"]), duration, state), tags=tags+(("odd",) if index % 2 else ()))
            if selected and selected[0] in self.rows:
                self.tree.selection_set(selected[0])
            monthly=data.get("monthly",{})
            if not self.setup_running:
                self.status.set(monthly.get("error") or ("结束并归档只释放本次声明并移入历史，不会停止已有批次。待核实时段可在历史与报表中人工确认。" if self.solver_mode else
                                ("当前只读显示旧登记口径；" if self.old_backend_readonly else "兼容旧版：可继续登记与结束旧版登记，按旧口径统计；")+
                                "请使用左侧“修复 / 更新服务”。旧月报保存："+monthly.get("directory",str(data_dir()/"reports"))))
        self.request({"action":"list"}, display)

    def tick(self):
        if not self.polling and not self.setup_running:
            self.refresh()
        self.root.after(30000, self.tick)

    def row_status(self, row, seconds):
        if getattr(self, "solver_mode", False):
            if row.get("archived"):
                return "已归档 · 原任务继续跟踪"
            if row.get("pending_review"):
                return "▲ 待核实 · 可人工确认"
            return "● 本次使用中" if row["id"] in self.current else "已结束声明 / 待归档" if row.get("ended") is not None else "原批次独立统计"
        if row["ended"] is not None:
            return "已结束"
        if not row.get("tracked"):
            return "旧登记待交接" if row["id"] in getattr(self, "legacy_handoff_ids", ()) else "旧登记未结束"
        state = "● 本会话使用中" if row["id"] in self.current else "● 待确认 / 使用中"
        if not row.get("control_active"):
            state = "● 计算中 / 已交接"
        if any(word in row.get("note", "") for word in ("待确认", "待核实", "不可核实", "最后确认观测")):
            state = "▲ 待确认 / 截至观测"
        return state

    def finish(self):
        if getattr(self, "old_backend_readonly", False):
            self.status.set("当前后台只提供旧口径历史。请先在服务设置中“修复 / 更新旁路后台”，再结束并归档。")
            return
        row = self.selected()
        if not row:
            return
        if getattr(self, "solver_mode", False):
            self.archive_row(row)
            return
        if row["id"] not in getattr(self, "finishable", self.current):
            messagebox.showinfo("当前登记", "请选择当前操作登记或本 Windows 账号可交接的旧手工登记；已让出操作的计算会继续按原使用人计时。", parent=self.root)
            return
        self.polling = True
        try:
            text=f"让出 {row['student']}（{row['student_id']}）当前的操作登记？\n\n"
            if not row.get("tracked"):
                text+="确认后按当前时刻结束旧版人工登记，已有累计时间会保留；这不是 Fluent 实际计算时长。\n不会关闭已有 Fluent。旧算例尚未关联，交接后不能继续自动计入这条旧登记。\n下一位重新登记后，新启动的任务才按新使用人跟踪。"
            else:
                text+="已有计算不会停止，仍按原使用人计时；下一位需要重新登记。\n未关联计算时，本次登记按当前实际时间结束。"
            confirmed = messagebox.askyesno("确认让出操作", text, parent=self.root)
        finally:
            self.polling = False
        if confirmed:
            def done(result):
                self.status.set(result["entry"].get("note") or ("已让出操作；原使用人的计算继续运行并计时。" if result.get("continued") else "本次登记已按实际时间结束，下一位请重新登记。"))
                self.refresh()
            action = "legacy_handoff" if row["id"] in getattr(self, "legacy_handoff_ids", ()) else "finish"
            self.request({"action": action, "id": row["id"]}, done, True)

    def archive_row(self, row, completed=None):
        """The same explicit action is available for paged-out historical rows."""
        if not getattr(self, "solver_mode", False):
            self.status.set("新版归档需旁路后台支持；旧后台请使用“结束旧版登记”，并使用左侧入口更新服务。")
            return
        if row.get("archived"):
            messagebox.showinfo("已归档", "该记录已在历史中保留。", parent=self.root)
            return
        if getattr(self, "mutating", False) or getattr(self, "pending_mutation", None) or getattr(self, "awaiting_readback", False):
            self.status.set("请先等待列表核对上次操作结果，避免重复提交。")
            return
        text = f"结束并归档 {row['student']}（{row['student_id']}）的使用声明？\n\n已有 Fluent / Python / Workbench 批次继续运行并归原使用人；不会停止计算。\n未知时段不会补算，可在历史与报表中按批次人工确认。"
        if row.get("legacy") and not row.get("tracked"):
            text += "\n\n旧手工登记保留原起止口径和审计记录。归档时间不能证明求解结束，没有结束证据的时段不自动补算。"
        if messagebox.askyesno("结束并归档", text, parent=self.root):
            def done(_result):
                self.refresh()
                if completed:
                    completed()
            self.request({"action": "archive_registration", "id": row["id"], "request_id": uuid.uuid4().hex},
                         done, True, lambda _error: self.refresh())

    def clear_rows(self):
        from portable_console import people
        self.polling = True
        try:
            confirmed = messagebox.askyesno("清除已结束记录", "从本机列表中隐藏所有已结束的登记记录？\n\n只影响当前 Windows 账号看到的列表；登记数据库、月报和使用时长统计都不会改变，正在使用的记录仍会显示。\n随时可点“显示全部”恢复。", parent=self.root)
        finally:
            self.polling = False
        if confirmed:
            try:
                people.clear_list()
            except OSError as exc:
                messagebox.showerror("未能清除", str(exc), parent=self.root)
                return
            self.refresh()

    def show_all_rows(self):
        if getattr(self, "solver_mode", False):
            from portable_console.solver_usage_dialog import open_solver_usage
            view = open_solver_usage(self)
            view.tabs.select(view.history_tab)
            return
        from portable_console import people
        try:
            people.show_all()
        except OSError:
            return
        self.refresh()

    def _valid_month(self):
        month = self.month.get().strip()
        try:
            date = datetime.strptime(month, "%Y-%m")
            if date.strftime("%Y-%m") != month or not 2000 <= date.year <= 2099:
                raise ValueError()
        except ValueError:
            messagebox.showinfo("月份格式", "请按 YYYY-MM 填写月份，例如 2026-10。")
            return False
        if month > datetime.now(TZ).strftime("%Y-%m"):
            messagebox.showinfo("月份范围", "请选择本月或更早的月份。", parent=self.root)
            return False
        return True

    def preview_report(self):
        if not self._valid_month():
            return
        month = self.month.get().strip()
        window = getattr(self, "report_window", None)
        if window and window.window.winfo_exists():
            window.window.lift()
            window.load(month)
            return
        from portable_console.report_ui import ReportWindow
        self.report_window = ReportWindow(self, month)

    def check_updates(self):
        from portable_console import updates
        if self.setup_running or getattr(self, "checking_update", False):
            return
        self.checking_update = True
        dialog = tk.Toplevel(self.root)
        dialog.title("检查更新")
        dialog.transient(self.root)
        dialog.resizable(False, False)
        body = ttk.Frame(dialog, padding=22)
        body.pack()
        ttk.Label(body, text="研算 · 服务器控制台", font=(FONT, 14, "bold")).pack(anchor="w")
        ttk.Label(body, text=f"当前版本 {VERSION}   ·   GitHub  {updates.REPO}").pack(anchor="w", pady=8)
        note = tk.StringVar(value="正在检查最新正式版…")
        ttk.Label(body, textvariable=note, wraplength=390, width=50).pack(anchor="w", pady=8)
        result = queue.Queue()

        def close():
            self.checking_update = False
            dialog.destroy()

        def install(release):
            try:
                if self.setup_running:
                    raise updates.UpdateError("后台正在更新，请稍后重试。")
                if not live_migration.active_key():
                    updates.require_idle()
                handle = elevated(["--install-update", release["version"], release["sha256"]])
            except Exception as exc:
                note.set(str(exc))
                return
            self.setup_handle = handle
            self.setup_running = True
            self.pending_release = release
            self.setup_auto = False
            self.status.set("正在验证并安装新版控制台，请等待管理员窗口返回结果…")
            close()
            self.root.after(500, self.poll_setup)

        def worker():
            try:
                result.put((updates.latest(), None))
            except updates.UpdateError as exc:
                result.put((None, str(exc)))
            except Exception:
                result.put((None, "检查未完成，请稍后重试。"))

        def poll():
            if not dialog.winfo_exists():
                return
            try:
                release, error = result.get_nowait()
            except queue.Empty:
                dialog.after(150, poll)
                return
            if error:
                note.set(error)
            elif updates.version(release["version"]) <= updates.version(VERSION):
                note.set("当前已是最新正式版。")
            else:
                note.set(f"发现新版 {release['version']}，发布签名已核验。\n安装需要管理员确认。"+(
                    "仅更新旁路后台，计算继续运行。" if self.pipe==live_migration.PIPE else "原位更新将在计算空闲后进行。"))
                ttk.Button(body, text="一键更新", command=lambda: install(release)).pack(side="left")

        dialog.protocol("WM_DELETE_WINDOW", close)
        ttk.Button(body, text="关闭", command=close).pack(side="right")
        threading.Thread(target=worker, daemon=True).start()
        dialog.after(150, poll)

    def disable_legacy_boot(self):
        if self.setup_running or self.mutating or self.pending_mutation is not None:
            self.status.set("请等待当前操作完成。")
            return
        if self.pipe != live_migration.PIPE:
            self.status.set("请先完成运行中迁移。")
            return
        try:
            self.setup_handle = elevated(["--disable-legacy-boot"])
        except Exception as exc:
            messagebox.showwarning("旧版自启未处理", str(exc), parent=self.root)
            return
        self.setup_running = self.boot_cleanup = True
        self.status.set("正在核验旧版开机任务，现有后台继续运行…")
        self.update_action_state()
        self.root.after(500, self.poll_setup)

    def migrate_live(self):
        if self.setup_running or self.mutating or self.pending_mutation is not None:
            self.status.set("请先等待本次登记或后台操作完成。")
            return
        if not messagebox.askyesno("运行中迁移", (
                "请让所有人暂停在旧控制台登记，迁移成功后只使用新版。旧窗口后续改动不会自动合并。\n\n"
                "系统将复制并核对旧账本，旧登记移入归档。已核实的任务继续按原人统计，未知时段待核实。"
                "只清理可确认属于本工具的旧启动拦截。\n\n"
                "迁移成功后将核验并禁用旧版后台的开机任务。\n"
                "不关闭 Fluent、Python、Workbench 或旧后台。是否开始迁移？"),parent=self.root):
            return
        try:
            self.setup_running=True
            self.live_setup=True
            self.setup_auto=False
            self.update_action_state()
            self.status.set("正在核对登记并准备统计后台。后台繁忙时会自动重试，请勿重复迁移，计算可以继续。")
            self.setup_handle=elevated(["--migrate-live"])
            self.root.after(500,self.poll_setup)
        except Exception as exc:
            self.setup_running=self.live_setup=False
            self.update_action_state()
            self.status.set("迁移未启动，原服务保持运行。")
            messagebox.showerror("迁移未启动",str(exc),parent=self.root)

    def setup(self, auto=False):
        if not auto and getattr(self,"pipe",None)==PIPE and str(getattr(self,"backend_version","")).startswith("2.5"):
            return self.migrate_live()
        if self.setup_running:
            messagebox.showinfo("正在修复", "请完成 Windows 管理员确认，并留意新弹出的修复结果窗口。")
            return
        self.setup_auto = auto
        self.setup_attempted = True
        try:
            from portable_console.updates import require_idle
            if not live_migration.active_key():
                require_idle()
            self.setup_running=True
            self.status.set("请在 Windows 管理员确认窗口选择“是”；正在准备服务…")
            self.root.update_idletasks()
            self.setup_handle=elevated(["--setup-host"])
            self.root.after(500,self.poll_setup)
        except Exception as exc:
            self.setup_running=False
            self.status.set(str(exc))
            if auto:
                autostart.record_auto_repair_failure()
                return  # Status line already explains; no dialog on every launch.
            messagebox.showerror("服务修复未启动",str(exc),parent=self.root)

    def poll_setup(self):
        if not self.setup_handle:
            self.setup_running=False
            return
        code=helper_exit_code(self.setup_handle)
        if code is None:
            self.root.after(500,self.poll_setup)
            return
        self.setup_handle.Close()
        self.setup_handle=None
        self.setup_running=False
        if getattr(self, "boot_cleanup", False):
            self.boot_cleanup = False
            self.status.set("旧版自启核验完成，现有后台未重启。" if not code else
                            "旧版自启待核实，请查看管理员窗口的提示。")
            self.update_action_state()
            return
        if getattr(self,"live_setup",False):
            self.live_setup=False
            if live_migration.active_key():
                self.pipe=live_migration.PIPE
                self.connected=False
            self.status.set("迁移已完成，正在连接新后台…" if not code else "请查看管理员窗口的提示，核对后可重试。")
            self.update_action_state()
            self.update_autostart()
            self.refresh()
            return
        release = getattr(self, "pending_release", None)
        self.pending_release = None
        if release:
            if code:
                self.status.set("新版安装未完成，请查看管理员窗口的提示。")
                return
            try:
                from portable_console.updates import start_installed
                start_installed(release)
                self.quit_app()
            except Exception:
                messagebox.showerror("打开新版失败", "请重新登录或从新版本目录启动控制台。", parent=self.root)
            return
        if code and getattr(self, "setup_auto", False):
            # Do not prompt for administrator rights on every launch after a failure.
            autostart.record_auto_repair_failure()
        elif not code:
            autostart.record_auto_repair_failure(clear=True)
        if code:
            text="本机服务修复未完成。请查看管理员窗口中的具体错误；可再次点击“修复 / 更新服务”。"
            self.status.set(text)
            messagebox.showerror("修复失败",text,parent=self.root)
        else:
            self.status.set("修复完成，开机自启动已配置，正在重新连接本机服务…")
        self.update_autostart()
        self.refresh()

    def settings(self):
        if self.busy:
            self.root.after(150, self.settings)
            return
        self.request({"action":"list"}, self._show_gate_status,
                     failure=lambda _error:self._show_gate_status({}))

    def _show_gate_status(self, data):
        info = data.get("gate") or {"unavailable": True}
        registered = bool(data.get("registered"))
        self.set_gate_banner(info, registered)
        if info.get("unavailable"):
            detail = "本机服务未连接，暂时无法确认旧门禁状态。"
        elif any(info.get(k) for k in ("needs_recovery", "enabled", "stale")):
            detail = "发现旧版启动规则或残留。请管理员核对后使用“修复 / 更新服务”。2.5 版可以在计算期间迁移。"
        else:
            detail = "未发现本工具记录的旧拦截规则。"
        state = "状态待核实" if "registered" not in data else "已登记" if registered else "未登记"
        messagebox.showinfo("ANSYS 门禁 · 状态检查",
            f"{detail}\n\n当前登录会话 {state}。新版只在控制台提示登记，Fluent、Python 和 Workbench 启动无需许可。\n\n本次查看不修改系统设置。", parent=self.root)

    def attach_tray(self, tray):
        """Closing the window hides it to the tray; only the tray menu quits."""
        self.tray = tray
        self.tray_hint_shown = False
        self.root.protocol("WM_DELETE_WINDOW", self.hide_to_tray)
        self.poll_tray()

    def poll_tray(self):
        try:
            while True:
                event = self.tray.events.get_nowait()
                if event == "show":
                    self.show_window()
                elif event == "tasks":
                    self.show_window()
                    self.history_reports()
                elif event == "exit":
                    self.quit_app()
                    return
        except queue.Empty:
            pass
        self.root.after(200, self.poll_tray)

    def hide_to_tray(self):
        self.root.withdraw()
        if not self.tray_hint_shown:
            self.tray_hint_shown = True
            self.tray.notify("控制台仍在运行", "已最小化到右下角托盘，登记计时不受影响。双击托盘图标可重新打开，右键可退出。")

    def show_window(self):
        self.root.deiconify()
        self.root.state("normal")
        self.root.lift()
        self.root.attributes("-topmost", True)
        self.root.after(300, lambda: self.root.attributes("-topmost", False))
        self.root.focus_force()

    def quit_app(self):
        # Quitting the window never ends registrations or the background service.
        self.tray.stop()
        self.root.destroy()

    def help(self):
        messagebox.showinfo("使用说明", "1. 填写姓名、学号，点“开始使用”；Python / Workbench 批次照常运行，不逐算例填写名称或用途。\n2. 结束并归档只结束本次使用声明并移入历史，已有任务继续归原使用人；不停止 Fluent、Python 或 Workbench。\n3. 新统计只记录可靠求解区间，首次准备和加载不计。无法核实的时段不推算，可在“历史与报表”中按批次人工确认起止与原因，保留审计。\n4. 历史归档、待核实批次、周报和月报都在“历史与报表”。周报按北京时间周六至周五，CSV 由后台导出。\n5. 旧月报保留原登记口径，与新求解报表分别展示；旧手工登记缺少结束证据时暂计零，原记录保留供核实。\n\n统计连接或上报异常不应限制计算。升级、旧拦截规则迁移须由管理员核对；本窗口没有开启门禁入口。", parent=self.root)


def focus_existing():
    """One window per login session; a second launch brings the first to front."""
    import win32api
    import win32event
    import win32gui
    import winerror
    focus_existing.mutex = win32event.CreateMutex(None, False, "Local\\LabConsole.UI."+VERSION)
    if win32api.GetLastError() != winerror.ERROR_ALREADY_EXISTS:
        return False
    from portable_console.tray import request_show
    if request_show():  # The first window may be hidden in the tray.
        return True
    hwnd = win32gui.FindWindow(None, TITLE)
    if hwnd:
        try:
            win32gui.ShowWindow(hwnd, 9)
            win32gui.SetForegroundWindow(hwnd)
        except Exception:
            pass
    return True


def run(pipe=PIPE, smoke=False, auto_setup=True, capture_path=None):
    if not smoke and pipe==PIPE and live_migration.active_key():
        pipe=live_migration.PIPE
    if not smoke and focus_existing():
        return
    if not smoke:
        try:
            autostart.first_run_default()
        except OSError:
            pass
    root = tk.Tk()
    app = ConsoleApp(root, pipe, auto_setup=auto_setup and not smoke)
    if not smoke:
        try:
            from portable_console.tray import Tray
            app.attach_tray(Tray(asset("logo.ico"), TITLE))
        except Exception:
            # Without a tray, closing should at least not lose the window unexpectedly.
            root.protocol("WM_DELETE_WINDOW", root.iconify)
    if smoke:
        if capture_path:
            def save_capture():
                from tools.window_capture import capture
                from PIL import Image
                bitmap = capture_path.with_suffix(".bmp")
                try:
                    capture(root, bitmap)
                    with Image.open(bitmap) as image:
                        image.save(capture_path)
                finally:
                    if bitmap != capture_path and bitmap.exists():
                        bitmap.unlink()
            root.after(2200, save_capture)
        root.after(3000, root.destroy)
    root.mainloop()
