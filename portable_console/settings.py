from pathlib import Path
import sys
import threading
import tkinter as tk
from tkinter import ttk, filedialog, messagebox

from portable_console import gate
from portable_console.platform import data_dir


def selected_programs(values):
    """Validate the launchers before any administrator or registry action."""
    targets = []
    for name in ("fluent.exe", "runwb2.exe"):
        value = values.get(name, "").strip()
        if not value and name == "runwb2.exe":
            continue
        path = Path(value)
        if not value or not path.is_file() or path.name.lower() != name:
            label = "Fluent" if name == "fluent.exe" else "Workbench"
            raise ValueError(f"请先自动检测或选择实际的 {label} 启动程序（{name}）。")
        targets.append(str(path.resolve()))
    return targets


def discovery_message(result):
    programs = result["programs"]
    if programs.get("fluent.exe"):
        text = "已识别 Fluent，核对版本后即可开启；Workbench 为可选项。"
    else:
        text = "暂未识别 Fluent，请重新检测或选择实际的 fluent.exe。"
    if result.get("truncated"):
        text += " 其他安装目录未完全搜索。"
    return text


def run(smoke=False, capture_path=None):
    root = tk.Tk()
    from portable_console.platform import apply_icon
    apply_icon(root)
    root.withdraw()
    credentials = None
    if not smoke:
        from portable_console.platform import prepare_data
        from portable_console.password import GatePassword, unlock
        folder = prepare_data()
        credentials = GatePassword(folder)
        if not unlock(root, credentials):
            root.destroy()
            return
        # Repair the existing copied EXEs before any settings action reads them.
        from portable_console.runtime import ensure_runtime
        runtime_folder, runtime_exe = ensure_runtime()
        gate.retarget(runtime_folder, runtime_exe)
    root.title("旧版演示 / 历史兼容 · ANSYS 登记门禁" if smoke else "管理员设置 · ANSYS 登记门禁")
    root.geometry("860x670")
    root.minsize(800, 650)
    style = ttk.Style(root)
    style.theme_use("clam")
    style.configure("TFrame", background="#f3f6fb")
    style.configure("TLabel", background="#f3f6fb", font=("Microsoft YaHei UI", 10))
    style.configure("TButton", font=("Microsoft YaHei UI", 10), padding=9)
    style.configure("Primary.TButton", background="#2563eb", foreground="white")
    style.map("Primary.TButton", background=[("active", "#1d4ed8"), ("disabled", "#94addb")])
    frame = ttk.Frame(root, padding=26)
    frame.pack(fill="both", expand=True)
    ttk.Label(frame, text="旧版演示 / 历史兼容" if smoke else "先登记，再启动 ANSYS", font=("Microsoft YaHei UI", 21, "bold")).pack(anchor="w")
    ttk.Label(frame, text="此页仅演示旧门禁界面；2.6.0 使用旁路观察，不开启门禁。" if smoke else "首次确认软件入口，之后登记并照常打开即可自动关联；Workbench 可选。", foreground="#475569").pack(anchor="w", pady=(8,12))
    scan_status=tk.StringVar(value="准备检测本机 ANSYS 安装位置…")
    scan_bar=ttk.Frame(frame)
    scan_bar.pack(fill="x")
    ttk.Label(scan_bar,textvariable=scan_status,wraplength=630).pack(side="left")
    fields = {}
    combos={}
    for name, title in [("fluent.exe", "Fluent · fluent.exe"), ("runwb2.exe", "Workbench · RunWB2.exe（可选，可留空）")]:
        ttk.Label(frame, text=title).pack(anchor="w", pady=(10,4))
        row = ttk.Frame(frame)
        row.pack(fill="x")
        var = tk.StringVar()
        fields[name] = var
        combo=ttk.Combobox(row,textvariable=var)
        combo.pack(side="left",fill="x",expand=True,ipady=5)
        combos[name]=combo
        def choose(variable=var):
            path = filedialog.askopenfilename(title="选择实际启动 EXE", filetypes=[("Windows 程序", "*.exe")], parent=root)
            if path:
                variable.set(path)
        ttk.Button(row, text="选择程序", command=choose).pack(side="left", padx=(8,0))
    scanning=False
    def scan():
        nonlocal scanning
        if scanning:
            return
        scanning=True
        scan_button.configure(state="disabled")
        scan_status.set("正在读取安装信息并查找启动程序…")
        def done(result,error):
            nonlocal scanning
            scanning=False
            scan_button.configure(state="normal")
            if error:
                scan_status.set("自动检测未完成，可手动选择程序。")
                if smoke:
                    root.after(150, finish_preview)
                return
            for name,paths in result["programs"].items():
                combos[name].configure(values=paths)
                if paths and not fields[name].get():
                    fields[name].set(paths[0])
            scan_status.set(discovery_message(result))
            if smoke and capture_path:
                import json
                from portable_console.version import VERSION
                capture_path.with_suffix(".discovery.json").write_text(
                    json.dumps({"version": VERSION, "read_only": True, **result}, ensure_ascii=False, indent=2), encoding="utf-8")
            if smoke:
                root.after(150, finish_preview)
        def worker():
            try:
                from portable_console.discovery import discover
                result=discover()
                root.after(0,done,result,None)
            except Exception as exc:
                try:
                    root.after(0,done,None,str(exc))
                except RuntimeError:
                    pass
        threading.Thread(target=worker,daemon=True).start()
    scan_button=ttk.Button(scan_bar,text="重新检测",command=scan)
    scan_button.pack(side="right")
    ttk.Label(frame, text="开启后，照常双击所选程序，先检查登记并自动关联使用人。\n“结束选中使用”只让出操作，不停止计算；原算例停算后结算，续算仍归原使用人。", wraplength=750, foreground="#475569").pack(anchor="w", pady=20)
    state = tk.StringVar(value="尚未读取配置")
    ttk.Label(frame, textvariable=state, foreground="#155e75", wraplength=750).pack(anchor="w")
    busy = False
    def refresh():
        if smoke:
            state.set("界面预览：不会配置任何启动限制")
            return
        info = gate.status(data_dir())
        state.set("已启用登记门禁" if info["enabled"] else "配置待恢复，请先解除门禁" if info["needs_recovery"] else "门禁未启用")
        for path in info["targets"]:
            name = Path(path).name.lower()
            if name in fields:
                fields[name].set(path)
    def change(enabling):
        nonlocal busy
        targets = []
        if enabling:
            try:
                targets = selected_programs({name: var.get() for name, var in fields.items()})
            except ValueError as exc:
                messagebox.showerror("请选择实际程序", str(exc))
                return
        if not messagebox.askyesno("确认设置", "为所选程序开启登记检查与自动关联？未登记的新启动会提示先登记。已有计算不会停止。" if enabling else "解除 ANSYS 登记门禁？之后可直接启动计算软件，但新启动不再自动关联登记。"):
            return
        if smoke:
            return
        from portable_console.password import prompt
        try:
            if prompt(root, credentials) is None:
                return
        except ValueError as exc:
            messagebox.showerror("验证失败",str(exc),parent=root)
            return
        busy = True
        state.set("正在保存 Windows 启动规则…")
        for button in buttons:
            button.configure(state="disabled")
        def finish(error):
            nonlocal busy
            busy = False
            for button in buttons:
                button.configure(state="normal")
            refresh()
            if error:
                messagebox.showerror("设置未完成", error)
            else:
                messagebox.showinfo("设置完成", "启动规则已更新。请先用一台服务器验证原图标的拦截与放行。")
        def worker():
            try:
                if enabling:
                    from portable_console.runtime import ensure_runtime
                    folder, exe = ensure_runtime()
                    gate.enable(folder, targets, exe)
                else:
                    gate.disable(data_dir())
                root.after(0, finish, None)
            except Exception as exc:
                root.after(0, finish, str(exc))
        threading.Thread(target=worker, daemon=True).start()
    bar = ttk.Frame(frame)
    bar.pack(fill="x", pady=(18,0))
    buttons = [ttk.Button(bar, text="开启登记检查", style="Primary.TButton", command=lambda: change(True)), ttk.Button(bar, text="解除门禁", command=lambda: change(False))]
    for button in buttons:
        button.pack(side="left", padx=(0,10))
    def change_password():
        if smoke:
            return
        from portable_console.password import prompt
        try:
            old = prompt(root,credentials)
            if old is None:
                return
            new = prompt(root,credentials,new=True)
            if new is None:
                return
            credentials.change(old,new)
            messagebox.showinfo("密码已修改","以后进入或更改门禁设置，请使用新密码。",parent=root)
        except ValueError as exc:
            messagebox.showerror("密码未修改",str(exc),parent=root)
    password_button = ttk.Button(bar,text="修改门禁密码",command=change_password)
    password_button.pack(side="left")
    buttons.append(password_button)
    ttk.Label(frame,text="进入和更改门禁均需密码。忘记密码时，Windows 管理员可用应急脚本解除门禁。",foreground="#64748b",wraplength=750).pack(anchor="w",pady=(12,0))
    ttk.Label(frame, text="不同安装版本或其他启动路径需要重新选择。管理员、改名副本和调试器启动不属于防绕过保证。", foreground="#64748b", wraplength=750).pack(anchor="w", pady=16)
    root.protocol("WM_DELETE_WINDOW", lambda: None if busy else root.destroy())
    refresh()
    root.deiconify()
    root.after(200,scan)
    if smoke:
        if capture_path:
            capture_path = Path(capture_path)
            capture_path.parent.mkdir(parents=True, exist_ok=True)
        def finish_preview():
            if capture_path:
                from PIL import Image
                from tools.window_capture import capture
                temporary = capture_path.with_suffix(".bmp")
                try:
                    capture(root, temporary)
                    with Image.open(temporary) as image:
                        image.save(capture_path)
                finally:
                    temporary.unlink(missing_ok=True)
            root.destroy()
        # Wait for the actual asynchronous detection rather than capturing
        # empty fields on machines whose initial process query is slower.
        root.after(20000, root.destroy)
    root.mainloop()
