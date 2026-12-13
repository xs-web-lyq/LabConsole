"""Prepare protected support files on first run; no installer or Python dependency."""
import hashlib
from pathlib import Path
import sys
import uuid

from portable_console.platform import (known_folder, execute_system, prepare_data,
    create_protected_directory, write_protected_file)


def secure_runtime(runtime):
    """Verify provenance, then set SYSTEM owner and an exact DACL on every file."""
    from portable_console.platform import data_dir, protect_item, system_owner_privilege, validate_protected_tree
    runtime = Path(runtime)
    items = validate_protected_tree(runtime, data_dir()/"runtime")
    with system_owner_privilege():
        for item in items:
            protect_item(item, public_read=True)


def ensure_runtime():
    if not getattr(sys, "frozen", False):
        raise ValueError("正式监控服务和开机支持需要使用打包后的 EXE")
    root = prepare_data()
    source = Path(sys.executable).resolve()
    runtime = root/"runtime"
    if not runtime.exists():
        create_protected_directory(runtime)
    secure_runtime(runtime)  # Repair existing versions before trying to read a running copy.
    content = source.read_bytes()
    digest = hashlib.sha256(content).hexdigest()
    version = runtime/digest[:16]
    if not version.exists():
        create_protected_directory(version)
    target = version/"LabConsole.exe"
    if not target.exists():
        temporary = version/("LabConsole-"+uuid.uuid4().hex+".tmp")
        write_protected_file(temporary, content, public_read=True)
        if hashlib.sha256(temporary.read_bytes()).hexdigest() != digest:
            raise ValueError("本机支持文件校验失败")
        temporary.replace(target)
    elif hashlib.sha256(target.read_bytes()).hexdigest() != digest:
        raise ValueError("现有支持文件校验失败，请管理员检查")
    # Only executable support files are readable by students. Ledger remains private.
    secure_runtime(runtime)
    for name in ("console-task.ps1", "recover-gate.ps1"):
        content = (Path(sys._MEIPASS)/name).read_bytes()
        temporary = root/(name+"."+uuid.uuid4().hex+".tmp")
        write_protected_file(temporary, content)
        temporary.replace(root/name)
    return root, target


def setup_host():
    from portable_console.updates import require_idle
    from portable_console.live_migration import active_key, migrate
    if getattr(sys,"frozen",False) and active_key():
        migrate()
        digest=hashlib.sha256(Path(sys.executable).read_bytes()).hexdigest()
        return known_folder(0x23)/"LabConsole"/"runtime"/digest[:16]/"LabConsole.exe"
    require_idle()
    try:
        root, target = ensure_runtime()
    except Exception as exc:
        from portable_console.gate import retire_registry_owned_only
        try:
            cleanup = retire_registry_owned_only()
            detail = f"仅凭注册表归属证据清理了 {cleanup['removed']} 条本程序旧启动规则。"
            if cleanup["conflicts"]:
                detail += "另有规则无法确认归属，已保留：" + "; ".join(cleanup["conflicts"])
        except Exception as cleanup_error:
            detail = "本程序旧启动规则未能完成安全清理：" + str(cleanup_error)
        raise RuntimeError("本机监控服务未升级：" + str(exc) + "\n" + detail
                           + "\n未启动或停止任何 Fluent 进程；请管理员核查后重试。") from exc
    # Online SQLite backup keeps the deployed ledger intact before schema migration.
    import sqlite3
    from datetime import datetime
    from portable_console.version import VERSION
    ledger = root/"usage.db"
    if ledger.is_file():
        backup = root/"backups"/datetime.now().strftime("before-"+VERSION+"-%Y%m%d-%H%M%S")
        if not backup.parent.exists():
            create_protected_directory(backup.parent)
        create_protected_directory(backup)
        write_protected_file(backup/"usage.db", b"")
        with sqlite3.connect(ledger.as_uri()+"?mode=ro", uri=True) as source:
            with sqlite3.connect(backup/"usage.db") as destination:
                source.backup(destination)
        password_db = root/"gate-password.db"
        if password_db.is_file():
            write_protected_file(backup/"gate-password.db", b"")
            with sqlite3.connect(password_db.as_uri()+"?mode=ro", uri=True) as source:
                with sqlite3.connect(backup/"gate-password.db") as destination:
                    source.backup(destination)
        for name in ("gate-state.json",):
            existing = root/name
            if existing.is_file():
                write_protected_file(backup/name, existing.read_bytes())
    from portable_console.gate import retire
    require_idle()
    retirement = retire(root)  # Remove our old startup interception; never install a new rule.
    if (root/"gate-state.json").is_file():
        from portable_console.platform import protect_item, system_owner_privilege
        with system_owner_privilege():
            protect_item(root/"gate-state.json")
    if retirement["conflicts"]:
        import logging
        logging.warning("旧启动规则清理需人工核查：%s", "; ".join(retirement["conflicts"]))
    execute_system([str(known_folder(0x25)/"WindowsPowerShell/v1.0/powershell.exe"), "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(root/"console-task.ps1"), "-Executable", str(target)])
    import time
    from agent.ipc import call
    from portable_console.platform import PIPE
    from portable_console.version import VERSION
    last_error=""
    deadline=time.monotonic()+40
    while time.monotonic()<deadline:
        try:
            info=call(PIPE,{"action":"list"},expected_server_root=root/"runtime")
            if info.get("version")==VERSION:
                return target
            last_error="仍连接到旧版服务"
        except Exception as exc:
            last_error=str(exc)
        time.sleep(1)
    raise RuntimeError("已配置开机任务，但服务未通过连接检查。\n"+last_error+"\n请查看 "+str(root/"console.log"))
