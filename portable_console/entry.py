import argparse
import sys
from pathlib import Path


def _migration_result(disable_only=False):
    from portable_console.live_migration import migrate
    from tkinter import messagebox
    result = migrate(disable_only=disable_only)
    ok, note = result["legacy_boot"]
    title = "旧版后台开机自启" if disable_only else "运行中迁移完成"
    if not disable_only:
        if result.get("source_check") == "protected-legacy-task":
            note = "旧后台持续繁忙，已核验旧版任务和本机账本快照。\n" + note
        note = (f"已核对并归档 {result['rows']} 条旧登记，保留原账本。\n" + note +
                "\n请只在新版登记。交接桌面前，到“批次与归档”核对原脚本归属。")
    if not ok:
        note += "\n请到“开机自启动”重新核验。无需停止计算或重复迁移。"
    (messagebox.showinfo if ok else messagebox.showwarning)(title, note)
    # A committed migration must not be treated as a failed binary install.
    return 1 if disable_only and not ok else 0


def main():
    if sys.argv[1:]==["--migrate-live"]:
        return _migration_result()
    if sys.argv[1:]==["--disable-legacy-boot"]:
        return _migration_result(disable_only=True)
    if len(sys.argv)==3 and sys.argv[1]=="--live-host":
        from portable_console.live_migration import host
        host(sys.argv[2])
        return 0
    if any(flag in sys.argv for flag in ("--migrate-live","--live-host","--disable-legacy-boot")) and "--gate" not in sys.argv:
        raise ValueError("迁移参数不能与其他模式混用")
    if "--legacy-recovery" in sys.argv and any(flag in sys.argv for flag in
            ("--gate", "--gate-target", "--gate-elevated", "--gate-cwd", "--gate-grant", "--usage-group-keeper")):
        raise ValueError("恢复命令不能与内部程序启动参数混用")
    if sys.argv[1:2]==["--usage-group-keeper"]:
        if len(sys.argv)!=4:
            raise ValueError("内部归属句柄参数不正确")
        from portable_console.process_group import keeper_main
        return keeper_main(int(sys.argv[2]),int(sys.argv[3]))
    from portable_console.platform import PIPE, admin, data_dir
    if "--gate" in sys.argv:
        target = sys.argv[sys.argv.index("--gate-target")+1]
        index = sys.argv.index("--gate")
        if sys.argv[1:2] == ["--gate-elevated"]:
            from portable_console.launch import gate_elevated
            cwd = sys.argv[sys.argv.index("--gate-cwd")+1] if "--gate-cwd" in sys.argv[:index] else None
            grant = sys.argv[sys.argv.index("--gate-grant")+1] if "--gate-grant" in sys.argv[:index] else None
            return gate_elevated(target, sys.argv[index+1:], cwd, grant)
        from portable_console.launch import gate_launch
        return gate_launch(target, sys.argv[index+1:], PIPE)
    parser = argparse.ArgumentParser()
    parser.add_argument("--host", action="store_true")
    parser.add_argument("--setup-host", action="store_true")
    parser.add_argument("--install-update", nargs=2, metavar=("VERSION","SHA256"))
    parser.add_argument("--settings", action="store_true")
    parser.add_argument("--ui", action="store_true")
    parser.add_argument("--smoke-gui", action="store_true")
    parser.add_argument("--smoke-settings", action="store_true")
    parser.add_argument("--capture", type=Path)
    parser.add_argument("--test-data", type=Path)
    parser.add_argument("--pipe", default=PIPE)
    parser.add_argument("--legacy-recovery", action="store_true")
    parser.add_argument("--backup", type=Path)
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--entry-id", action="append", default=[])
    parser.add_argument("--report", type=Path)
    args = parser.parse_args()
    if args.install_update:
        if len(sys.argv) != 4 or sys.argv[1] != "--install-update":
            raise ValueError("更新命令不能与其他参数混用")
        from portable_console.updates import install
        install(*args.install_update)
        return 0
    if args.test_data and (not args.pipe.startswith("LabConsole.Test.") or args.pipe == PIPE):
        raise ValueError("测试目录只能搭配随机测试管道使用")
    if args.legacy_recovery:
        if not args.backup or args.host or args.setup_host or args.settings or args.ui or args.smoke_gui or args.smoke_settings or args.test_data or args.pipe != PIPE:
            raise ValueError("恢复命令需要 --backup，不能与启动、安装或测试命令混用")
        from portable_console.recovery_cli import run as recover
        return recover(args)
    if args.backup or args.apply or args.entry_id or args.report:
        raise ValueError("恢复参数只能用于 --legacy-recovery")
    if args.setup_host:
        if not admin():
            raise PermissionError("首次准备本机服务需要管理员权限")
        from portable_console.live_migration import active_key
        if active_key():
            return _migration_result()
        from portable_console.runtime import setup_host
        setup_host()
        from tkinter import messagebox
        messagebox.showinfo("本机监控服务已就绪", "本机连接检查通过，开机自启动已配置。\nFluent 与批量计算可按原方式启动；登记仅用于归属统计。\n登记结束后可归档，并查看纯求解时长的周报和月报。")
    elif args.host:
        if not args.test_data and not admin():
            raise PermissionError("正式本机服务需要管理员或 SYSTEM 权限")
        from portable_console.service import run
        from portable_console.live_migration import active_key, valid_key
        if args.test_data and (args.test_data/"import.json").is_file() and args.test_data.parent.name=="passive":
            # The isolated verifier can exercise the same migration lifecycle
            # with a temporary ledger and its own private test pipe.
            run(args.test_data,args.pipe,migration=valid_key(args.test_data.name),isolated=True)
        elif not args.test_data and active_key():
            raise ValueError("本机已迁移，请使用独立旁路后台，禁止启动旧账本。")
        else:
            run(args.test_data or data_dir(),args.pipe,isolated=bool(args.test_data))
    elif args.settings or args.smoke_settings:
        if not args.smoke_settings and not admin():
            raise PermissionError("查看本机服务设置需要管理员权限")
        if args.smoke_settings:
            from portable_console.settings import run
            run(True, args.capture)
        else:
            from portable_console.gate import status
            from tkinter import messagebox
            state = status(data_dir())
            detail = "检测到旧版启动规则，请通过“修复 / 更新服务”清理。" if state.get("enabled") or state.get("needs_recovery") else "未检测到本程序记录的旧版启动拦截。"
            messagebox.showinfo("旁路监控设置", "新版已退役启动门禁，不再提供开启入口。\n监控和登记故障不会阻止 Fluent 正常计算。\n" + detail)
    else:
        from portable_console.app import run
        run(args.pipe, args.smoke_gui, capture_path=args.capture)
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        if "--host" in sys.argv or "--live-host" in sys.argv or "--usage-group-keeper" in sys.argv:
            import logging
            logging.exception("本机控制台服务异常")
        else:
            from tkinter import messagebox
            if "--setup-host" in sys.argv:
                try:
                    import traceback
                    import uuid
                    from portable_console.platform import data_dir, known_folder, validate_protected_tree, write_protected_file
                    folder=data_dir()
                    validate_protected_tree(folder, known_folder(0x23)/"LabConsole")
                    if folder.is_dir() and (folder/".console-data").read_bytes() == b"LabConsole-v2":
                        temporary = folder/("setup-last-error-"+uuid.uuid4().hex+".tmp")
                        write_protected_file(temporary, traceback.format_exc().encode("utf-8"))
                        temporary.replace(folder/"setup-last-error.txt")
                except Exception:
                    pass
                messagebox.showerror("本机服务准备失败", str(exc)+"\n\n请将此错误截图交给管理员。若已创建数据目录，详细错误保存在 ProgramData\\LabConsole\\setup-last-error.txt。")
            else:
                messagebox.showerror("服务器控制台", str(exc))
        raise SystemExit(1)
