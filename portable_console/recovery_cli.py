"""Explicit administrator recovery of the 2.3 migration defect, never Fluent."""
from datetime import datetime
import json
from pathlib import Path
import sqlite3


def checked_path(path, directory):
    path = Path(path)
    if not path.is_absolute() or not path.resolve().is_relative_to(directory.resolve()):
        raise ValueError("只能读取本机控制台备份目录中的 usage.db")
    for part in (path, *path.parents):
        if part.is_symlink() or part.is_junction():
            raise ValueError("恢复路径不能包含目录链接")
    if path.name != "usage.db" or not path.is_file():
        raise ValueError("请选择升级备份中的 usage.db 文件")
    return path


def run(args):
    from agent.ipc import call
    from portable_console.platform import PIPE, admin, data_dir, known_folder
    from portable_console.version import VERSION
    from portable_console.legacy_recovery import plan_recovery, apply_recovery
    if not admin():
        raise PermissionError("恢复预览及恢复操作需要 Windows 管理员权限")
    if args.apply and not args.entry_id:
        raise ValueError("应用恢复必须用 --entry-id 明确选择已核对的登记编号")
    if not args.apply and args.entry_id:
        raise ValueError("--entry-id 仅用于 --apply；请先不带 --apply 运行预览")
    directory = data_dir()
    if not (directory / ".console-data").is_file():
        raise ValueError("未找到现有控制台数据标记；不会创建或初始化数据库")
    database = checked_path(directory / "usage.db", directory)
    backup = checked_path(args.backup, directory / "backups")
    if database.resolve() == backup.resolve():
        raise ValueError("备份不能指向当前数据库")
    report = args.report or known_folder(0x1c) / "LabConsole" / "recovery" / ("legacy23-" + datetime.now().strftime("%Y%m%d-%H%M%S-%f") + ".json")
    report = Path(report)
    if not report.is_absolute() or report.suffix.casefold() != ".json" or report.exists():
        raise ValueError("报告需要新的绝对 .json 路径，不允许覆盖已有文件")
    for part in (report, *report.parents):
        if part.is_symlink() or part.is_junction():
            raise ValueError("报告路径不能包含目录链接")
    # Reserve a writable report before any possible data change. Never replace
    # an existing file or use an arbitrary database/config as the output.
    report.parent.mkdir(parents=True, exist_ok=True)
    with report.open("x", encoding="utf-8") as output:
        result = {"version": VERSION, "apply": args.apply, "fluent_control_operations": False,
                  "service_restarted": False, "whole_database_rollback": False}
        try:
            with sqlite3.connect(backup.as_uri() + "?mode=ro", uri=True, timeout=3) as old:
                old.execute("PRAGMA query_only=ON")
                if args.apply:
                    # A report from another machine, a matching-looking user
                    # process, or a 2.5.5 service cannot pass this check.
                    status = call(PIPE, {"action": "upgrade_status"}, expected_server_root=directory / "runtime")
                    if status.get("version") != VERSION:
                        raise ValueError("请先更新本机后台为 " + VERSION + "，再恢复旧登记")
                    with sqlite3.connect(database.as_uri() + "?mode=rw", uri=True, timeout=5) as db:
                        device = db.execute("SELECT value FROM meta WHERE key='device_id'").fetchone()
                        if not device or status.get("device_id") != device[0]:
                            raise ValueError("后台与数据库设备身份不一致")
                        result["backend_version_verified"] = True
                        result.update(apply_recovery(db, old, args.entry_id, datetime.now().timestamp()))
                else:
                    with sqlite3.connect(database.as_uri() + "?mode=ro", uri=True, timeout=3) as db:
                        db.execute("PRAGMA query_only=ON")
                        result["entries"] = plan_recovery(db, old)
                result["ok"] = True
                if args.apply:
                    result["applied_count"] = len(result["applied"])
                    result["skipped_count"] = len(result["skipped"])
                    result["all_selected_restored"] = bool(result["applied"]) and not result["skipped"]
        except Exception as error:
            result.update(ok=False, error_type=type(error).__name__, error=str(error))
        result["exit_code"] = 1 if not result.get("ok") else 2 if args.apply and not result["all_selected_restored"] else 0
        json.dump(result, output, ensure_ascii=False, indent=2)
        output.write("\n")
    from tkinter import messagebox
    label = "只读预览已完成" if result.get("ok") else "恢复未完成"
    if result.get("ok") and args.apply:
        label = ("未恢复任何登记" if not result["applied_count"] else "已恢复 " + str(result["applied_count"]) + " 条登记") + "；跳过 " + str(result["skipped_count"]) + " 条，请核对报告"
    if result.get("ok"):
        messagebox.showinfo(label, label + "。\n报告：" + str(report) + "\n已有 Fluent 未被操作。")
    else:
        messagebox.showerror(label, result["error"] + "\n报告：" + str(report))
    return result["exit_code"]
