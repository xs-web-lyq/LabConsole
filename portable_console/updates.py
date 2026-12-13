"""Manual, public GitHub release checks. No periodic traffic or telemetry."""
import hashlib
import json
import os
import re
import subprocess
import sys
import uuid
from urllib import request, parse, error

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from cryptography.exceptions import InvalidSignature

from portable_console.version import VERSION

REPO = "xs-web-lyq/LabConsole"
PUBLIC_KEY = "3064a7f20a41a7743a18589ed4ef9304f7701ce607495ef5b4742d1fa8049619"
MAX_SIZE = 160 * 1024**2
_PROTECTED = re.compile(
    r"(?:fluent\d*|fl\d*|fl_mpi\d*|cx\d*|runwb2|ansyswbu|ansyswbuhelper|"
    r"hydra_pmi_proxy|mpiexec|mpirun|mpiexec\.hydra|python(?:w|\d+(?:\.\d+)*)?|py|ipython)\.exe", re.I)


class UpdateError(Exception):
    pass


def process_names():
    """Fresh Windows process image names without opening protected processes."""
    import ctypes as c
    from ctypes import wintypes as w
    class Entry(c.Structure):
        _fields_ = [("size",w.DWORD), ("usage",w.DWORD), ("pid",w.DWORD),
                    ("heap",c.c_size_t), ("module",w.DWORD), ("threads",w.DWORD),
                    ("parent",w.DWORD), ("priority",w.LONG), ("flags",w.DWORD),
                    ("name",w.WCHAR * 260)]
    kernel=c.WinDLL("kernel32",use_last_error=True)
    snapshot=kernel.CreateToolhelp32Snapshot
    snapshot.argtypes=[w.DWORD,w.DWORD]
    snapshot.restype=w.HANDLE
    first,advance=kernel.Process32FirstW,kernel.Process32NextW
    for function in (first,advance):
        function.argtypes=[w.HANDLE,c.POINTER(Entry)]
        function.restype=w.BOOL
    kernel.CloseHandle.argtypes=[w.HANDLE]
    handle=snapshot(2,0)  # TH32CS_SNAPPROCESS
    if handle==w.HANDLE(-1).value:
        raise c.WinError(c.get_last_error())
    try:
        entry=Entry()
        entry.size=c.sizeof(entry)
        found=first(handle,c.byref(entry))
        result=[]
        while found:
            if entry.pid not in (0,4,os.getpid()):
                result.append(entry.name)
            found=advance(handle,c.byref(entry))
        if c.get_last_error()!=18:  # ERROR_NO_MORE_FILES
            raise c.WinError(c.get_last_error())
        return result
    finally:
        kernel.CloseHandle(handle)


def require_idle():
    """Only refuse this installation. Never signal another process."""
    try:
        names=process_names()
        for name in names:
            if name and _PROTECTED.fullmatch(name):
                raise UpdateError("检测到 Fluent、MPI、Workbench 或 Python 进程。为保护计算，已暂缓更新。请在任务自然结束后重试。")
        if not names or not all(names):
            raise ValueError()
    except UpdateError:
        raise
    except Exception:
        raise UpdateError("无法核实计算进程状态，已暂缓更新。") from None


def version(value):
    if not isinstance(value, str) or not re.fullmatch(r"(?:0|[1-9][0-9]{0,5})(?:\.(?:0|[1-9][0-9]{0,5})){2}", value):
        raise UpdateError("版本格式无效。")
    return tuple(map(int, value.split(".")))


def signed_bytes(manifest):
    return json.dumps({k:v for k,v in manifest.items() if k != "signature"},
                      sort_keys=True, separators=(",", ":")).encode("ascii")


def verify_manifest(manifest, expected):
    version(expected)
    try:
        if (not isinstance(manifest, dict) or set(manifest) != {"repo","version","asset","sha256","size","signature"}
                or manifest["repo"] != REPO or manifest["version"] != expected
                or manifest["asset"] != "LabConsole.exe" or type(manifest["size"]) is not int
                or not 0 < manifest["size"] <= MAX_SIZE or not re.fullmatch("[0-9a-f]{64}", manifest["sha256"])):
            raise ValueError()
        key = Ed25519PublicKey.from_public_bytes(bytes.fromhex(PUBLIC_KEY))
        key.verify(bytes.fromhex(manifest["signature"]), signed_bytes(manifest))
    except (ValueError, TypeError, InvalidSignature):
        raise UpdateError("发布签名或文件清单校验失败，已拒绝安装。") from None
    return manifest


def _trusted(url):
    u = parse.urlsplit(url)
    if (u.scheme != "https" or u.netloc not in {
            "api.github.com", "github.com", "release-assets.githubusercontent.com",
            "objects.githubusercontent.com", "github-releases.githubusercontent.com"} or u.fragment):
        raise UpdateError("下载地址不在 GitHub 允许范围内。")


class _GitHubOnly(request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        _trusted(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def fetch(url, limit):
    _trusted(url)
    req = request.Request(url, headers={"User-Agent":"LabConsole/"+VERSION, "Accept":"application/octet-stream"
                          if "/download/" in url else "application/vnd.github+json"})
    try:
        with request.build_opener(_GitHubOnly()).open(req, timeout=20) as response:
            _trusted(response.geturl())
            data = response.read(limit+1)
            if len(data) > limit or response.status != 200:
                raise UpdateError("下载文件大小或状态异常。")
            return data
    except error.HTTPError as exc:
        if exc.code == 404:
            raise UpdateError("GitHub 上暂无可用的正式版或版本文件。") from None
        raise UpdateError(f"GitHub 请求失败（HTTP {exc.code}），请稍后重试。") from None
    except (OSError, ValueError):
        raise UpdateError("无法连接 GitHub，请检查网络后重试。") from None


def _asset(ver, name):
    version(ver)
    return f"https://github.com/{REPO}/releases/download/v{ver}/{name}"


def latest():
    try:
        result = json.loads(fetch(f"https://api.github.com/repos/{REPO}/releases/latest", 512*1024))
        tag = result["tag_name"]
        if result["draft"] is not False or result["prerelease"] is not False or not tag.startswith("v"):
            raise ValueError()
        ver = tag[1:]
        version(ver)
        manifest = json.loads(fetch(_asset(ver, "LabConsole.update.json"), 4096))
    except (ValueError, TypeError, KeyError, AttributeError):
        raise UpdateError("GitHub 正式版信息不完整。") from None
    return verify_manifest(manifest, ver)


def download(manifest):
    verify_manifest(manifest, manifest["version"])
    data = fetch(_asset(manifest["version"], "LabConsole.exe"), manifest["size"])
    if len(data) != manifest["size"] or hashlib.sha256(data).hexdigest() != manifest["sha256"]:
        raise UpdateError("安装包与签名清单不一致，已拒绝运行。")
    return data


def installed_path(manifest):
    from portable_console.platform import data_dir
    return data_dir()/"runtime"/manifest["sha256"][:16]/"LabConsole.exe"


def install(expected, digest):
    """UAC helper independently authenticates release. Accept no user-supplied paths."""
    from portable_console.platform import admin, prepare_data, write_protected_file
    if not admin() or not getattr(sys, "frozen", False) or version(expected) <= version(VERSION):
        raise UpdateError("仅能从正式版以管理员权限安装更高版本。")
    from portable_console.live_migration import active_key
    from portable_console.platform import data_dir, known_folder, validate_protected_tree
    key=active_key(data_dir())
    if not key:
        require_idle()
    manifest = latest()
    if manifest["version"] != expected or manifest["sha256"] != digest:
        raise UpdateError("发布版本发生变化，请重新检查。")
    data = download(manifest)
    if key:
        root=data_dir()
        validate_protected_tree(root,known_folder(0x23)/"LabConsole")
    else:
        require_idle()
        root=prepare_data()
    if key!=active_key(root):
        raise UpdateError("本机账本已切换，请重新检查更新。")
    target = root/("signed-update-"+uuid.uuid4().hex+".exe")
    write_protected_file(target, data)
    try:
        if hashlib.sha256(target.read_bytes()).hexdigest() != digest:
            raise UpdateError("安装文件复核失败。")
        if not key:
            require_idle()
        elif active_key(root)!=key:
            raise UpdateError("迁移标记改变，已取消更新。")
        env = dict(os.environ, PYINSTALLER_RESET_ENVIRONMENT="1")
        subprocess.run([str(target), "--migrate-live" if key else "--setup-host"], cwd=root, env=env, check=True)
        if hashlib.sha256(installed_path(manifest).read_bytes()).hexdigest() != digest:
            raise UpdateError("安装后版本复核失败。")
    finally:
        target.unlink(missing_ok=True)


def start_installed(manifest):
    verify_manifest(manifest, manifest["version"])
    exe = installed_path(manifest)
    if hashlib.sha256(exe.read_bytes()).hexdigest() != manifest["sha256"]:
        raise UpdateError("新版本文件验证失败。")
    subprocess.Popen([str(exe), "--ui"], cwd=exe.parent,
                     env=dict(os.environ, PYINSTALLER_RESET_ENVIRONMENT="1"))
