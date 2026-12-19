"""Retire only the legacy boot trigger after a verified passive handover.

Runs under the migration mutex and protected-tree checks. Never starts or
stops a task, changes a login Run value, or opens a ledger for writing.
"""
import hashlib
from pathlib import Path
import re

from portable_console import live_migration as live
from portable_console.autostart import MACHINE_NAME
from portable_console.updates import version
from portable_console.version import VERSION

# SHA-256 of the original supported Windows packages, including client-only
# releases. Do not infer ownership from the display name or path alone.
LEGACY_IMAGES = frozenset({
    "56190ad4b0ad3510a94f2072d778c94cd8d9717e52e7e8288259629d7f0925ac",  # 2.5
    "a6ba4200fa3f9972cc34bd1b62699717ced6392bc6f5c447b3eca965c453841c",  # 2.5.1
    "ae5f80d450a3ab99a76d6e124ae8405236f9b6ca2a11e4a488e4212bbbb915b8",  # 2.5.2
    "d462022dbd7d8621fe05c0673def287afb5f3da6d4886a1d8d4a863a937fd51d",  # 2.5.3
    "0f73131e15890c48b71b2dd1824e996e5e830bdbb89a5498535c4c9c89de8de8",  # 2.5.4
    "94979f5c1778f295cd11dee80fb18ed226efc06c27818e1719c7c8d92f007f05",  # 2.5.5
    "721b0a21b9ce61d685d07bb76cb74a61c05e68b17e5f521186180fb36b7a4091",  # 2.5.6
    "b753060c6405de2e03ebc57151dc26a05b93efca1d0990d173fb8d6b36072d28",  # 2.5.7
    "5e78c8befe140190d5ff14108961406c1412f8866431ee4a65484b0b7a83e3e3",  # 2.5.8
    "cc97efe91626ab36a33ca742e35140367efd066cc6f901e5614426fa2fe9b9cd",  # 2.5.9
    "1dfc60659ca745ae74198df4cfc02a83d76c4144222dbe74c304296d7fabd9dd",  # 2.5.10
    "4ac3bb79a4ce83b415d9f8fb223e21475248ad68a9514ef102eb61d0e4cb3f36",  # 2.5.11
})


class Unverified(Exception):
    pass


def _require(ok, message):
    if not ok:
        raise Unverified(message)


def _get(tasks, name):
    try:
        return tasks.GetTask(name)
    except Exception as exc:
        # An access denial must not be reported as an absent task.
        hr = getattr(exc, "hresult", None)
        # Late-bound Schedule.Service returns DISP_E_EXCEPTION with the
        # actual HRESULT in EXCEPINFO.scode on some Windows installations.
        detail = getattr(exc, "excepinfo", None)
        if hr == -2147352567 and detail and len(detail) >= 6:
            hr = detail[5]
        if hr == -2147024894 or getattr(exc, "winerror", None) == 2:
            return None
        raise


def _definition(task, name, root, arguments):
    message = f"{name} 的任务归属或启动配置不符，请管理员核实。"
    _require(task is not None and task.Path.casefold() == ("\\" + name).casefold(), message)
    definition = task.Definition
    principal = definition.Principal
    _require(principal.LogonType == 5 and principal.UserId.casefold() in
             ("system", "nt authority\\system", "s-1-5-18"), message)
    _require(definition.Actions.Count == 1 and definition.Triggers.Count == 1, message)
    trigger = definition.Triggers.Item(1)
    _require(trigger.Type == 8 and trigger.Enabled, message)
    action = definition.Actions.Item(1)
    _require(action.Type == 0 and action.Arguments.strip() == arguments, message)
    image = Path(action.Path)
    _require(image.is_absolute() and image.parent.parent == root / "runtime"
             and image.name.casefold() == "labconsole.exe"
             and re.fullmatch("[0-9a-f]{16}", image.parent.name)
             and Path(action.WorkingDirectory) == image.parent, message)
    return image


def _digest(image):
    with image.open("rb") as stream:
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
    _require(digest[:16] == image.parent.name, "计划任务的程序与安装目录摘要不一致。")
    return digest


def _passive(tasks, root, key):
    task = _get(tasks, live.TASK)
    image = _definition(task, live.TASK, root, "--live-host " + key)
    _require(task.Enabled and task.State == 4, "新版开机任务未启用或未运行，请先检查新版服务。")
    return image


def _check_active(root, key, info):
    status = live._probe(root)
    _require(status and status.get("migration") == key and status.get("monitor_only") is True
             and info["device_id"] and status.get("device_id") == info["device_id"]
             and type(info["rows"]) is int and info["rows"] >= 0
             and status.get("imported_rows") == info["rows"]
             and (2, 6, 0) <= version(status["version"]) <= version(VERSION)
             and live.active_key(root) == key, "新版服务、迁移标记或导入条数尚未核对通过。")


def verified_running_legacy(tasks, root):
    """Return the trusted 2.5 image only for the original running boot task."""
    try:
        task = _get(tasks, MACHINE_NAME)
        image = _definition(task, MACHINE_NAME, root, "--host")
        if task.State == 4 and _digest(image) in LEGACY_IMAGES:
            return image
    except Exception:
        # Any uncertainty leaves the migration in its original busy state.
        pass
    return None


def _disable(root, tasks):
    key = live.active_key(root)
    _require(key, "请先完成运行中迁移。")
    folder = live.ledger_dir(root, key)
    info = live.validate_import(folder, key)
    with live._reader(folder / "usage.db") as db:
        rows = db.execute("SELECT value FROM solver_meta WHERE key='live_import_rows'").fetchone()
        _require(rows == (str(info["rows"]),), "迁移账本尚未完成导入。")
    current = _passive(tasks, root, key)
    _digest(current)
    _check_active(root, key, info)
    task = _get(tasks, MACHINE_NAME)
    if task is None:
        return "未找到旧版开机任务，无需处理。"
    old = _definition(task, MACHINE_NAME, root, "--host")
    _require(old != current and _digest(old) in LEGACY_IMAGES,
             "旧任务没有指向可核验的 2.5 系列正式程序，已保留。")
    if not task.Enabled:
        return "旧版后台开机自启已禁用，无需重复处理。"
    # Re-read both tasks after hashing. Never update a cached task definition
    # or re-register an action, which could start it or replace a third party.
    _check_active(root, key, info)
    _require(_passive(tasks, root, key) == current, "新版开机任务已变化，请重新核验。")
    task = _get(tasks, MACHINE_NAME)
    _require(_definition(task, MACHINE_NAME, root, "--host") == old and task.Enabled
             and live.active_key(root) == key, "迁移标记或旧版任务已变化，请重新核验。")
    task.Enabled = False
    check = _get(tasks, MACHINE_NAME)
    _require(_definition(check, MACHINE_NAME, root, "--host") == old and not check.Enabled,
             "无法确认旧任务已禁用，请重新核验。")
    return "已禁用旧版后台开机自启。当前进程继续运行，下次开机旧任务不再启动。"


def retire(root):
    # Task Scheduler failures are recoverable after activation. Do not roll
    # back the ledger, repeat the import, or signal either running host.
    try:
        scheduler, tasks = live._task_folder()
        return True, _disable(root, tasks)
    except Unverified as exc:
        return False, str(exc)
    except Exception:
        return False, "无法确认旧版自启状态，请检查管理员权限、计划任务和新版服务后重试。"
