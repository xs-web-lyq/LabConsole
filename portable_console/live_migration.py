"""Side-by-side upgrade. The old service, its task and ledger stay intact."""
from contextlib import closing, contextmanager
import hashlib
import json
import ntpath
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import time
import uuid

from portable_console.platform import (data_dir, known_folder, create_protected_directory,
    validate_protected_tree, write_protected_file, system_owner_privilege, protect_item)
from portable_console.version import VERSION

TASK = "LabConsolePassive"
PIPE = "LabConsole.Passive.v3"
MARKER = "passive-ledger.id"


def valid_key(key):
    if not isinstance(key, str) or not re.fullmatch("[0-9a-f]{32}", key):
        raise ValueError("迁移标记无效，请管理员核对。")
    return key


def active_key(root=None):
    root = root or data_dir()
    try:
        value = (root/"runtime"/MARKER).read_bytes()
    except FileNotFoundError:
        return None
    return valid_key(value.decode("ascii"))


def ledger_dir(root, key):
    return root/"passive"/valid_key(key)


def _source(db):
    tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if not {"entries","meta"}.issubset(tables):
        raise ValueError("找不到兼容的旧版登记表，原账库保持不变。")
    columns = {r[1] for r in db.execute("PRAGMA table_info(entries)")}
    required = "id student_id student owner started ended purpose note".split()
    if not set(required).issubset(columns):
        raise ValueError("旧登记表结构无法核实。")
    device = db.execute("SELECT value FROM meta WHERE key='device_id'").fetchone()
    if not device or not device[0]:
        raise ValueError("缺少原设备编号。")
    # Observations may advance during installation. A declaration change,
    # including an operator handoff, invalidates the candidate snapshot.
    selected = required + [k for k in ("tracked","control_active","session_token") if k in columns]
    digest = hashlib.sha256()
    count = 0
    for row in db.execute("SELECT "+",".join(selected)+" FROM entries ORDER BY id"):
        digest.update(json.dumps(tuple(row),ensure_ascii=False,separators=(",",":")).encode())
        count += 1
    for name in ("solver_registrations", "solver_confirmations"):
        if name in tables:
            for row in db.execute("SELECT * FROM "+name+" ORDER BY 1"):
                digest.update(json.dumps(tuple(row),ensure_ascii=False,separators=(",",":")).encode())
    return dict(device_id=device[0],rows=count,declarations=digest.hexdigest(),
                old_schema="solver_meta" not in tables)


@contextmanager
def _reader(path):
    with closing(sqlite3.connect(path.resolve().as_uri()+"?mode=ro",uri=True,timeout=3)) as db:
        db.execute("PRAGMA query_only=ON")
        db.execute("BEGIN")
        yield db


def snapshot(source, folder, expected_device=None, *, clock=time.time, protected=False):
    """SQLite online backup includes committed WAL pages. Never copy an open db file."""
    target = folder/"usage.db"
    if target.exists():
        raise ValueError("迁移目标已有账本，禁止覆盖。")
    if not source.is_file():
        raise ValueError("本机没有找到原登记库。首次安装请使用修复服务。")
    start = time.monotonic()
    def progress(status, remaining, total):
        if time.monotonic()-start > 60:
            raise TimeoutError("读取旧库超时，未切换。")
    with _reader(source) as db:
        info = _source(db)
        if not info["old_schema"]:
            raise ValueError("本机已有新版求解账本，无需复制旧登记。请继续使用当前后台。")
        info["captured_at"] = clock()
        if expected_device and info["device_id"] != expected_device:
            raise ValueError("旧服务与登记库的设备编号不同，未切换。")
        if protected:
            write_protected_file(target,b"")
        with closing(sqlite3.connect(target,timeout=3)) as dest:
            db.backup(dest,pages=256,progress=progress,sleep=.05)
            if dest.execute("PRAGMA quick_check").fetchall()!=[("ok",)]:
                raise ValueError("登记库完整性校验失败。")
            if _source(dest)!={k:v for k,v in info.items() if k!="captured_at"}:
                raise ValueError("登记数据复制校验失败。")
    return info


def check_source(path, info):
    with _reader(path) as db:
        latest = _source(db)
    if any(latest[k]!=info[k] for k in latest):
        raise ValueError("复制期间旧版登记有变化，未切换。请停止在旧窗口编辑登记后重新迁移，计算可以继续。")


def validate_import(folder,key):
    if folder!=ledger_dir(folder.parents[1],key) or not (folder/"usage.db").is_file():
        raise ValueError("迁移账本路径或编号不匹配。")
    info=json.loads((folder/"import.json").read_text(encoding="utf-8"))
    with _reader(folder/"usage.db") as db:
        if db.execute("SELECT value FROM meta WHERE key='device_id'").fetchone()!=(info["device_id"],):
            raise ValueError("设备编号不一致。")
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='solver_meta'").fetchone():
            check_source(folder/"usage.db",info)
        elif not db.execute("SELECT 1 FROM solver_meta WHERE key='live_import_rows'").fetchone():
            raise ValueError("旧迁移未完成，请重新迁移。")
    return info


def finish_import(service,info):
    with service.store.connect() as db:
        saved=db.execute("SELECT value FROM solver_meta WHERE key='live_import_rows'").fetchone()
        if saved:
            if int(saved[0])!=info["rows"]:
                raise ValueError("导入记录数与原快照不符。")
            return int(saved[0])
        rows=db.execute("SELECT COUNT(*) FROM entries e JOIN solver_registrations r ON e.id=r.registration_id WHERE r.legacy=1").fetchone()[0]
        if rows!=info["rows"] or db.execute("PRAGMA quick_check").fetchone()[0]!="ok":
            raise ValueError("迁移后的账本未通过校验。")
        db.execute("""UPDATE solver_registrations SET archived_at=(
            SELECT MAX(e.started,?) FROM entries e WHERE e.id=registration_id)
            WHERE legacy=1 AND archived_at IS NULL""",(service.ledger.effective_from,))
        db.execute("INSERT INTO solver_meta VALUES('live_import_rows',?)",(str(rows),))
        service.ledger._bump(db)
        return rows


def verified_binding(scanner,reg,prefix,pid,created):
    from portable_console.passive_monitor import PassiveMonitor, _FLUENT
    try:
        if not reg["tracked"] or not reg["session_token"].startswith(prefix+":"):
            return False
        fact=scanner.current(pid)
        if (fact["pid"]!=pid or fact["created"]!=created or
                not _FLUENT.fullmatch(ntpath.basename(fact["name"]))):
            return False
        owner,session,auth=scanner.identity(fact)
        return [owner.casefold(),int(session),str(auth)]==PassiveMonitor._registration_identity(reg)
    except Exception:
        # A disappearing process or an unreadable token cannot establish ownership.
        return False


def controller_bindings(db, scanner, prefix, boot, seeds):
    """Verify a live launcher, not a reused PID, desktop, or common process name."""
    from portable_console.passive_monitor import PassiveMonitor, _batch_kind, _identifier, _FLUENT
    from collections import defaultdict
    candidates=defaultdict(dict)
    by_instance={}
    def exact(pid,created=None):
        try:
            fact=scanner.current(pid)
            if fact["pid"]==pid and (created is None or fact["created"]==created):
                return fact
        except Exception:
            pass
        return None
    def record(fact,reg):
        if not fact or not _batch_kind(fact) or not reg["tracked"] or not (reg["session_token"] or "").startswith(prefix+":"):
            return
        if fact["created"]<reg["started"]:
            return
        try:
            owner,session,auth=scanner.identity(fact)
            identity=[owner.casefold(),int(session),str(auth)]
        except Exception:
            return
        if identity!=PassiveMonitor._registration_identity(reg):
            return
        key=(fact["pid"],fact["created"])
        bid=_identifier("batch",boot,*key)
        candidates[key][reg["id"]]=dict(batch_id=bid,boot=boot,pid=key[0],created=key[1],
            registration_id=reg["id"],owner=reg["owner"],identity=identity,batch_kind=_batch_kind(fact))
        return key
    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='entry_processes'").fetchone():
        for row in db.execute("""SELECT p.pid,p.created,e.id,e.owner,e.started,e.tracked,e.session_token
                FROM entry_processes p JOIN entries e ON e.id=p.entry_id WHERE p.ended IS NULL"""):
            record(exact(row["pid"],row["created"]),dict(row))
    for item in seeds:
        # A direct, live parent of a verified launch may be inherited. Never
        # traverse an arbitrary broker/IDE to infer ownership of its siblings.
        reg=dict(db.execute("SELECT * FROM entries WHERE id=?",(item["registration_id"],)).fetchone())
        root=item["members"][0]
        fact=exact(root["pid"],root["created"])
        if not fact:
            continue
        if _batch_kind(fact):
            item["members"]=item["members"][1:]
            continue
        if not _FLUENT.fullmatch(ntpath.basename(fact.get("name",""))) or not verified_binding(
                scanner,reg,prefix,root["pid"],root["created"]):
            continue
        controller=exact(fact.get("ppid")) if fact.get("ppid") else None
        if controller and controller["created"]<=fact["created"]:
            by_instance[id(item)]=record(controller,reg)
    verified={k:next(iter(v.values())) for k,v in candidates.items() if len(v)==1}
    for item in seeds:
        mapped=verified.get(by_instance.get(id(item)))
        if mapped:
            item["batch_id"]=mapped["batch_id"]
    return list(verified.values())


def _protected_json(path, data):
    write_protected_file(path,json.dumps(data,ensure_ascii=False).encode("utf-8"))


def _install_image(root):
    """Install a new immutable image without changing permissions on a live tree."""
    content = Path(sys.executable).read_bytes()
    digest = hashlib.sha256(content).hexdigest()
    folder = root/"runtime"/digest[:16]
    if not folder.exists():
        create_protected_directory(folder)
        with system_owner_privilege():
            protect_item(folder,public_read=True)
    target = folder/"LabConsole.exe"
    if not target.exists():
        temp = folder/(uuid.uuid4().hex+".tmp")
        write_protected_file(temp,content,public_read=True)
        temp.rename(target)
    if hashlib.sha256(target.read_bytes()).hexdigest()!=digest:
        raise ValueError("受保护的程序副本校验失败。")
    return target


def _task_folder():
    from win32com.client import Dispatch
    scheduler=Dispatch("Schedule.Service")
    scheduler.Connect()
    return scheduler,scheduler.GetFolder("\\")


def _existing(tasks, root):
    # Enumerate hidden tasks too. Never replace a foreign identically named task.
    for task in tasks.GetTasks(1):
        if task.Name.casefold()!=TASK.casefold():
            continue
        actions=task.Definition.Actions
        if actions.Count==1:
            action=actions.Item(1)
            path=Path(action.Path)
            if (path.name.lower()=="labconsole.exe" and path.parent.parent==root/"runtime"
                    and re.fullmatch("[0-9a-f]{16}",path.parent.name)
                    and re.fullmatch("--live-host [0-9a-f]{32}",action.Arguments)):
                return task
        raise ValueError("同名计划任务归属无法核实，未修改。")
    return None


def _register_system_task(tasks, definition, flags):
    # TASK_LOGON_SERVICE_ACCOUNT requires an empty VARIANT. An empty string
    # becomes a BSTR and Windows can reject the task with 0x8007052E.
    return tasks.RegisterTaskDefinition(TASK, definition, flags, "SYSTEM", None, 5)


def _register(scheduler,tasks,target,key,existing):
    definition=scheduler.NewTask(0)
    definition.RegistrationInfo.Description="研算旁路统计，独立于旧版控制台"
    definition.Principal.UserId="SYSTEM"
    definition.Principal.LogonType=5
    definition.Principal.RunLevel=1
    options=definition.Settings
    options.StartWhenAvailable=True
    options.DisallowStartIfOnBatteries=False
    options.StopIfGoingOnBatteries=False
    options.ExecutionTimeLimit="PT0S"
    options.MultipleInstances=2
    options.RestartInterval="PT1M"
    options.RestartCount=10
    trigger=definition.Triggers.Create(8)
    trigger.Enabled=True
    trigger.Delay="PT15S"
    action=definition.Actions.Create(0)
    action.Path=str(target)
    action.WorkingDirectory=str(target.parent)
    action.Arguments="--live-host "+valid_key(key)
    return _register_system_task(tasks, definition, 4 if existing else 2)


def _verify_login(root):
    import winreg
    from portable_console.autostart import RUN, MACHINE_NAME
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE,RUN) as handle:
            command,kind=winreg.QueryValueEx(handle,MACHINE_NAME)
    except FileNotFoundError:
        return
    if kind!=winreg.REG_SZ or not re.fullmatch(
            r'"?'+re.escape(str(root/"runtime"))+r'\\[0-9a-f]{16}\\LabConsole\.exe"?\s+--ui',command,re.I):
        raise ValueError("同名开机启动项不属于已知控制台，已保留。")


def _login(target):
    import winreg
    from portable_console.autostart import RUN, MACHINE_NAME
    with winreg.CreateKeyEx(winreg.HKEY_LOCAL_MACHINE,RUN,0,winreg.KEY_SET_VALUE) as handle:
        winreg.SetValueEx(handle,MACHINE_NAME,0,winreg.REG_SZ,subprocess.list2cmdline([str(target),"--ui"]))


class ProbeTimeout(TimeoutError):
    """Busy is distinct from an absent pipe. Never infer a passive host has exited."""

    def __init__(self, pipe, before_connect):
        self.before_connect = before_connect
        label = "新版统计后台" if pipe == PIPE else "旧版登记后台"
        super().__init__(label + "持续繁忙，暂时无法核验。请关闭多余的控制台窗口，稍后重试。无需停止计算。")


def _probe(root, pipe=PIPE):
    from agent.ipc import call
    # A 2.5 host serves only one client at a time. An expensive list refresh
    # can hold it for several seconds. Only this read-only RPC may be retried.
    before_connect = True
    for delay, timeout in ((0, 3000), (.15, 9000), (.35, 17000)):
        if delay:
            time.sleep(delay)
        try:
            return call(pipe, {"action":"upgrade_status"}, expected_server_root=root/"runtime",
                        timeout_ms=timeout)
        except Exception as exc:
            code = getattr(exc, "winerror", None)
            if code in (2, 3, 53) or isinstance(exc, FileNotFoundError):
                return None
            if not isinstance(exc, TimeoutError) and code not in (121, 231):
                raise
            before_connect = before_connect and code == 121 and getattr(exc, "funcname", "") == "WaitNamedPipe"
    raise ProbeTimeout(pipe, before_connect)


def _wait_ready(root, key, info, timeout=120):
    until=time.monotonic()+timeout
    while time.monotonic()<until:
        try:
            status=_probe(root)
        except TimeoutError:
            status=None
        if status:
            if (status.get("version")!=VERSION or status.get("migration")!=key
                    or status.get("device_id")!=info["device_id"] or not status.get("monitor_only")
                    or status.get("imported_rows")!=info["rows"]):
                raise ValueError("新版服务身份或登记数量校验失败。")
            return
        time.sleep(.35)
    raise TimeoutError("新版旁路服务未能按时就绪，旧服务继续运行。")


def _check_gate(root, folder):
    from portable_console.gate import status, retire
    state=status(root)
    if state.get("needs_recovery"):
        raise ValueError("旧启动规则不完整，未自动修改。请先核对旧门禁配置。")
    original=root/"gate-state.json"
    if original.is_file() and not (folder/"gate-before.json").exists():
        write_protected_file(folder/"gate-before.json",original.read_bytes())
    outcome=retire(root)
    if original.is_file():
        with system_owner_privilege():
            protect_item(original)
    if outcome["conflicts"] or status(root).get("enabled"):
        raise ValueError("旧启动规则存在冲突，未切换。请管理员核实。")


def _handover(root):
    from portable_console.platform import PIPE as old_pipe
    from portable_console.updates import version
    key=active_key(root)
    _verify_login(root)
    scheduler,tasks=_task_folder()
    existing=_existing(tasks,root)
    live=_probe(root)
    busy_image = None
    expected_device = None
    if key:
        folder=ledger_dir(root,key)
        info=json.loads((folder/"import.json").read_text(encoding="utf-8"))
        if not (folder/"usage.db").is_file():
            raise ValueError("已迁移账本缺失，禁止回退旧库或初始化空账本。")
        if live and (live.get("migration")!=key or live.get("device_id")!=info["device_id"]):
            raise ValueError("旁路服务与账本标记不匹配。")
        if live and version(live["version"])>version(VERSION):
            raise ValueError("正在使用更新的后台，禁止降级。")
    else:
        if live:
            raise ValueError("上次迁移尚在退出，请稍后重试。")
        from agent.ipc import ServiceRequestError
        try:
            old=_probe(root,old_pipe)
        except ProbeTimeout as exc:
            # Only the *legacy* pre-connect timeout can use independent,
            # protected evidence. Never skip an explicit rejection, a device
            # mismatch, a response timeout or an uncertain passive host.
            if not exc.before_connect:
                raise
            from portable_console.legacy_boot import verified_running_legacy
            busy_image = verified_running_legacy(tasks, root)
            if not busy_image:
                raise
            with _reader(root/"usage.db") as db:
                original = _source(db)
            if not original["old_schema"] or not original["device_id"]:
                raise
            expected_device = original["device_id"]
            old = None
        except ServiceRequestError as exc:
            # Early 2.5 services did not support this read-only request.
            if not any(text in str(exc) for text in ("不支持的操作","未知操作","未知请求")):
                raise
            old=None
        if old and version(old["version"])>version(VERSION):
            raise ValueError("本机后台版本更高，禁止降级。")
        key=uuid.uuid4().hex
        parent=root/"passive"
        if not parent.exists():
            create_protected_directory(parent)
        folder=ledger_dir(root,key)
        create_protected_directory(folder)
        if old:
            expected_device = old["device_id"]
        info=snapshot(root/"usage.db",folder,expected_device,protected=True)
        info["source_version"]=(old or {}).get("version","unknown")
        if busy_image:
            if info["declarations"] != original["declarations"] or info["rows"] != original["rows"]:
                raise ValueError("旧后台繁忙期间登记发生变化，未切换。请暂停在旧窗口登记后重试。")
            info["source_check"]="protected-legacy-task"
        _protected_json(folder/"import.json",info)
        _protected_json(folder/"pending.json",dict(until=time.time()+240))
    target=_install_image(root)
    if live and live.get("version")==VERSION and existing and existing.Enabled and (
            existing.Definition.Actions.Item(1).Arguments=="--live-host "+key and
            Path(existing.Definition.Actions.Item(1).Path)==target):
        _check_gate(root,folder)
        _login(target)
        return info
    if existing and existing.State in (2,4):
        if not live:
            raise ValueError("上次旁路服务仍在启动或退出，请稍后重试。")
        if existing.Definition.Actions.Item(1).Arguments!="--live-host "+key:
            raise ValueError("活动任务与迁移标记不一致。")
        # Only this passive service supports a cooperative, ledger-preserving exit.
        # No process signal, task stop or operation on a legacy host is used.
        restart=folder/"restart.json"
        restart.unlink(missing_ok=True)
        _protected_json(restart,dict(version=live["version"],expires=time.time()+25))
        try:
            for _ in range(100):
                if tasks.GetTask(TASK).State not in (2,4) and _probe(root) is None:
                    break
                time.sleep(.3)
            else:
                raise TimeoutError("旁路后台未退出，未强制终止任何进程。")
        finally:
            restart.unlink(missing_ok=True)
    if not active_key(root):
        check_source(root/"usage.db",info)
    try:
        task=_register(scheduler,tasks,target,key,existing)
        task.Run("")
        _wait_ready(root,key,info)
        if busy_image and (active_key(root) or verified_running_legacy(tasks, root) != busy_image):
            raise ValueError("迁移期间旧版任务或账本标记发生变化，未禁用旧任务。请核实后再试。")
        if not active_key(root):
            check_source(root/"usage.db",info)
            _check_gate(root,folder)
            temp=root/"runtime"/("activation-"+key+".tmp")
            write_protected_file(temp,key.encode("ascii"),public_read=True)
            check_source(root/"usage.db",info)
            temp.rename(root/"runtime"/MARKER)
            (folder/"pending.json").unlink(missing_ok=True)
        try:
            _login(target)
        except Exception as exc:
            raise RuntimeError("已切换至新版账本，登录启动项设置失败。请只使用新版，重试修复启动项。") from exc
        return info
    except Exception:
        if not active_key(root):
            (folder/"pending.json").unlink(missing_ok=True)
        elif live and existing and _probe(root) is None:
            # Restore the prior passive task on startup failure. Never operate
            # on the legacy task, and never restore the old registration db.
            previous=_register_system_task(tasks, existing.Definition, 4)
            previous.Run("")
        raise


def migrate(*, disable_only=False):
    from portable_console.platform import admin
    if not admin() or not getattr(sys,"frozen",False):
        raise PermissionError("在线迁移需要以管理员权限运行正式程序。")
    import win32api
    import win32event
    root=data_dir()
    handle=win32event.CreateMutex(None,True,"Global\\LabConsole.Passive.Migration")
    try:
        if win32api.GetLastError()==183:
            raise RuntimeError("已有在线迁移正在进行。")
        for attempt in range(4):
            try:
                validate_protected_tree(root,known_folder(0x23)/"LabConsole")
                break
            except Exception as exc:
                if attempt==3 or getattr(exc,"winerror",None) not in (2,3):
                    raise
                time.sleep(.2)
        if (root/".console-data").read_bytes()!=b"LabConsole-v2" or not (root/"runtime").is_dir():
            raise ValueError("无法核实旧版控制台目录。")
        from portable_console.legacy_boot import retire
        if disable_only:
            # Already migrated: never take another snapshot, change the login
            # entry or restart either host merely to update a boot flag.
            return {"legacy_boot": retire(root)}
        info = _handover(root)
        return dict(info, legacy_boot=retire(root))
    finally:
        handle.Close()


def host(key):
    from portable_console.platform import admin
    from portable_console.service import run
    if not admin() or not getattr(sys,"frozen",False):
        raise PermissionError("旁路后台需要受保护的正式程序。")
    root=data_dir()
    folder=ledger_dir(root,key)
    validate_protected_tree(folder,known_folder(0x23)/"LabConsole"/"passive"/key)
    if (root/".console-data").read_bytes()!=b"LabConsole-v2":
        raise ValueError("控制台数据标记错误。")
    if Path(sys.executable).resolve().parent.parent!=root/"runtime":
        raise PermissionError("旁路服务只能从受保护目录启动。")
    if not (folder/"usage.db").is_file():
        raise ValueError("迁移账本不存在，禁止重新创建。")
    if active_key(root)!=key and not pending(folder):
        return
    run(folder,PIPE,migration=key)


def pending(folder):
    try:
        return time.time()<json.loads((folder/"pending.json").read_text(encoding="utf8"))["until"]
    except (OSError, ValueError, TypeError, KeyError):
        return False


def restart_requested(folder):
    try:
        obj=json.loads((folder/"restart.json").read_text(encoding="utf8"))
        return obj["version"]==VERSION and time.time()<obj["expires"]
    except (OSError, ValueError, TypeError, KeyError):
        return False
