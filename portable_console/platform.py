import ctypes
import os
from pathlib import Path
import subprocess
import sys
import stat
from contextlib import contextmanager

PIPE = "LabConsole.Portable.v2"


def known_folder(csidl):
    buffer = ctypes.create_unicode_buffer(260)
    if ctypes.windll.shell32.SHGetFolderPathW(None, csidl, None, 0, buffer) != 0:
        raise OSError("无法获取 Windows 系统目录")
    return Path(buffer.value)


def data_dir():
    return known_folder(0x23)/"LabConsole"


def command():
    if getattr(sys, "frozen", False):
        return [os.path.abspath(sys.executable)]
    return [sys.executable, "-m", "portable_console.entry"]


def asset(name):
    base = Path(sys._MEIPASS) if getattr(sys, "frozen", False) else Path(__file__).resolve().parent
    return base/"assets"/name


def apply_icon(root):
    try:
        root.iconbitmap(default=str(asset("logo.ico")))
    except Exception:
        pass  # A missing icon must never stop registration.


def admin():
    return bool(ctypes.windll.shell32.IsUserAnAdmin())


def elevated(arguments):
    from win32com.shell import shell, shellcon
    cmd = command()
    previous_reset = os.environ.get("PYINSTALLER_RESET_ENVIRONMENT")
    os.environ["PYINSTALLER_RESET_ENVIRONMENT"] = "1"
    if getattr(sys, "frozen", False):
        ctypes.windll.kernel32.SetDllDirectoryW(None)
    try:
        result = shell.ShellExecuteEx(fMask=shellcon.SEE_MASK_NOCLOSEPROCESS,
            lpVerb="runas",lpFile=cmd[0],lpParameters=subprocess.list2cmdline(cmd[1:]+arguments),
            lpDirectory=str(Path(cmd[0]).parent) if getattr(sys,"frozen",False) else os.getcwd(),nShow=1)
    except Exception as exc:
        if getattr(exc,"winerror",None)==1223:
            raise PermissionError("管理员确认被取消。请点击“修复 / 更新服务”，在 Windows 提示中选择“是”。") from None
        raise RuntimeError("无法打开管理员窗口，请右键 EXE 选择“以管理员身份运行”后重试。") from exc
    finally:
        if previous_reset is None:
            os.environ.pop("PYINSTALLER_RESET_ENVIRONMENT", None)
        else:
            os.environ["PYINSTALLER_RESET_ENVIRONMENT"] = previous_reset
        if getattr(sys, "frozen", False):
            ctypes.windll.kernel32.SetDllDirectoryW(str(sys._MEIPASS))
    return result.get("hProcess")


def helper_exit_code(handle):
    import win32event
    import win32process
    if win32event.WaitForSingleObject(handle,0)==258:
        return None
    return win32process.GetExitCodeProcess(handle)


def execute_system(args):
    frozen = getattr(sys, "frozen", False)
    if frozen:
        ctypes.windll.kernel32.SetDllDirectoryW(None)
    try:
        result = subprocess.run(args, capture_output=True, creationflags=subprocess.CREATE_NO_WINDOW, timeout=60)
    finally:
        if frozen:
            ctypes.windll.kernel32.SetDllDirectoryW(str(sys._MEIPASS))
    if result.returncode:
        raise RuntimeError("Windows 配置命令失败：" + result.stderr.decode("utf-8", errors="replace")[:1200])


def prepare_data():
    root = data_dir()
    expected = known_folder(0x23)/"LabConsole"
    validate_location(root, expected)
    if root.exists():
        items = validate_protected_tree(root, expected)
        marker = root/".console-data"
        if not marker.is_file() or marker.stat().st_size != len("LabConsole-v2") or marker.read_text(encoding="ascii") != "LabConsole-v2":
            raise ValueError("同名数据目录已存在且不属于本程序")
    else:
        create_protected_directory(root)
        items = validate_protected_tree(root, expected)
    # Validate the complete tree before changing any ownership or permissions.
    # Old runtime files must remain readable by already-running user helpers.
    with system_owner_privilege():
        for item in items:
            public = item != root and item.relative_to(root).parts[0].casefold() == "runtime"
            protect_item(item, public_read=public)
    marker = root/".console-data"
    if not marker.exists():
        write_protected_file(marker, b"LabConsole-v2")
    # A consistent backup imports the earlier local ledger without touching its source.
    previous = known_folder(0x23)/"LabUsageLocal"/"usage.db"
    if not (root/"usage.db").exists() and previous.is_file():
        validate_protected_tree(previous.parent, known_folder(0x23)/"LabUsageLocal")
        import sqlite3
        write_protected_file(root/"usage.db", b"")
        with sqlite3.connect(f"{previous.as_uri()}?mode=ro", uri=True) as source:
            with sqlite3.connect(root/"usage.db") as destination:
                source.backup(destination)
        with system_owner_privilege():
            protect_item(root/"usage.db")
    return root


def validate_location(root, expected):
    """Accept only the configured absolute location, without reparse ancestors."""
    root, expected = Path(root), Path(expected)
    if not root.is_absolute() or os.path.normcase(os.path.abspath(root)) != os.path.normcase(os.path.abspath(expected)):
        raise ValueError("支持目录不在本程序的规范位置，未修改")
    for path in [*reversed(root.parents), root]:
        try:
            info = path.lstat()
        except FileNotFoundError:
            continue
        if info.st_file_attributes & 0x400:
            raise ValueError("支持目录包含重解析点，未修改")


def validate_protected_tree(root, expected):
    """Read-only trust check before taking ownership of any existing content.

    A marker alone is not provenance. Every existing object must already be
    owned by SYSTEM/Administrators and deny writes to all other principals.
    Reparse points and multiply-linked files are rejected before traversal.
    """
    import win32security as security
    validate_location(root, expected)
    trusted = {"S-1-5-18", "S-1-5-32-544"}
    # Write data/append/EA/attributes, delete child/delete, WRITE_DAC/OWNER,
    # GENERIC_WRITE and GENERIC_ALL. Read/execute permissions may be retained.
    writable = 0x2 | 0x4 | 0x10 | 0x40 | 0x100 | 0x10000 | 0x40000 | 0x80000 | 0x40000000 | 0x10000000
    result = []
    def visit(path):
        info = path.lstat()
        if info.st_file_attributes & 0x400 or not (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode)):
            raise ValueError("支持目录含重解析点或非普通文件，未修改")
        if stat.S_ISREG(info.st_mode) and info.st_nlink != 1:
            raise ValueError("支持文件存在硬链接，未修改")
        descriptor = security.GetNamedSecurityInfo(str(path), security.SE_FILE_OBJECT,
            security.OWNER_SECURITY_INFORMATION | security.DACL_SECURITY_INFORMATION)
        if security.ConvertSidToStringSid(descriptor.GetSecurityDescriptorOwner()) not in trusted:
            raise ValueError("支持目录或文件的所有者不可信，未接管；请管理员检查")
        dacl = descriptor.GetSecurityDescriptorDacl()
        if dacl is None:
            raise ValueError("支持目录或文件缺少受保护的访问权限，未修改")
        for index in range(dacl.GetAceCount()):
            ace = dacl.GetAce(index)
            kind, flags = ace[0]
            if kind not in (0, 1, 5, 6):
                raise ValueError("支持目录含无法核验的访问权限，未修改")
            if kind in (0, 5) and ace[1] & writable and security.ConvertSidToStringSid(ace[-1]) not in trusted:
                raise ValueError("支持目录或文件可被非管理员写入，未接管；请管理员检查")
        result.append(path)
        if stat.S_ISDIR(info.st_mode):
            for child in path.iterdir():
                visit(child)
    visit(Path(root))
    return result


@contextmanager
def system_owner_privilege():
    """Temporarily permit assigning SYSTEM ownership, then restore the token."""
    import win32api
    import win32security as security
    token = security.OpenProcessToken(win32api.GetCurrentProcess(), security.TOKEN_ADJUST_PRIVILEGES | security.TOKEN_QUERY)
    previous = None
    try:
        privilege = security.LookupPrivilegeValue(None, security.SE_RESTORE_NAME)
        previous = security.AdjustTokenPrivileges(token, False, [(privilege, security.SE_PRIVILEGE_ENABLED)])
        if win32api.GetLastError() == 1300:
            raise PermissionError("当前管理员令牌不能设置 SYSTEM 所有者，未继续修复")
        yield
    finally:
        try:
            if previous is not None:
                security.AdjustTokenPrivileges(token, False, previous)
        finally:
            token.Close()


def protect_item(item, public_read=False):
    """Apply an exact DACL and SYSTEM owner to an already-validated object."""
    import win32security as security
    flags = "OICI" if Path(item).is_dir() else ""
    readable = f"(A;{flags};FRFX;;;AU)" if public_read else ""
    descriptor = security.ConvertStringSecurityDescriptorToSecurityDescriptor(
        f"O:SYD:P(A;{flags};FA;;;SY)(A;{flags};FA;;;BA){readable}", 1)
    security.SetNamedSecurityInfo(str(item), security.SE_FILE_OBJECT,
        security.OWNER_SECURITY_INFORMATION | security.DACL_SECURITY_INFORMATION | security.PROTECTED_DACL_SECURITY_INFORMATION,
        descriptor.GetSecurityDescriptorOwner(), None, descriptor.GetSecurityDescriptorDacl(), None)


def create_protected_directory(path):
    """Create the data root with its private ACL and owner in the same operation."""
    import win32file
    import win32security as security
    attributes = security.SECURITY_ATTRIBUTES()
    attributes.SECURITY_DESCRIPTOR = security.ConvertStringSecurityDescriptorToSecurityDescriptor(
        "O:SYD:P(A;OICI;FA;;;SY)(A;OICI;FA;;;BA)", 1)
    with system_owner_privilege():
        win32file.CreateDirectory(str(path), attributes)


def write_protected_file(path, content, public_read=False):
    """Create a new file with SYSTEM ownership before writing trusted content."""
    import win32con
    import win32file
    import win32security as security
    attributes = security.SECURITY_ATTRIBUTES()
    readable = "(A;;FRFX;;;AU)" if public_read else ""
    attributes.SECURITY_DESCRIPTOR = security.ConvertStringSecurityDescriptorToSecurityDescriptor(
        f"O:SYD:P(A;;FA;;;SY)(A;;FA;;;BA){readable}", 1)
    handle = None
    try:
        with system_owner_privilege():
            handle = win32file.CreateFile(str(path), win32con.GENERIC_WRITE, 0, attributes,
                                         win32con.CREATE_NEW, win32con.FILE_ATTRIBUTE_NORMAL, None)
        if content:
            result, written = win32file.WriteFile(handle, content)
            if result or written != len(content):
                raise OSError("支持文件未完整写入")
    finally:
        if handle is not None:
            handle.Close()
