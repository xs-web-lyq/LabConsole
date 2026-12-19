"""Local-only named pipe, Windows identity, bounded messages and I/O timeouts.

Authenticated users receive individual rights, excluding CREATE_PIPE_INSTANCE.
No TCP listener, no arbitrary files, commands or process control operations.
"""
import json
import logging
import sys
import threading
import time

MAX_MESSAGE = 1024 * 1024


class ServiceRequestError(ValueError):
    """A received service failure, compatible with existing business errors.

    Native error numbers deliberately use ``native_error``, not ``winerror``:
    clients must not treat a received rejection as a broken transport or start
    an automatic service repair. The request has already been sent once.
    """

    def __init__(self, message, code=None, native_error=None):
        super().__init__(message)
        self.error_code = code
        self.native_error = native_error


def _native_error(error):
    """Copy only a bounded integer error number, never exception detail."""
    seen = set()
    for _ in range(8):
        if error is None or id(error) in seen:
            break
        seen.add(id(error))
        code = getattr(error, "winerror", None)
        if type(code) is int and 0 <= code <= 0xffffffff:
            return code
        error = error.__cause__ or error.__context__
    return None


def _service_failure(error):
    """Return an additive, non-secret failure response after handler failure.

    Looking up the already loaded ownership exception avoids making the generic
    agent pipe import or initialize the portable Windows job implementation.
    Traceback and internal diagnostics remain in the backend's protected log;
    neither exception text, request payload nor diagnostics enter the reply.
    """
    module = sys.modules.get("portable_console.process_group")
    group_error = getattr(module, "ProcessGroupError", None)
    ownership = isinstance(group_error, type) and isinstance(error, group_error)
    code = "launch_ownership_failed" if ownership else "service_error"
    native = _native_error(error)
    logging.error("Local service handler failed; code=%s native_error=%s diagnostics=%r",
                  code, native, getattr(error, "diagnostics", None),
                  exc_info=(type(error), error, error.__traceback__))
    message = ("Windows 未能确认本次启动的进程归属，启动结果待核实。" if ownership
               else "本机服务处理请求失败，操作结果待核实。")
    message += "错误代码：" + code
    if native is not None:
        message += "；Windows 代码：" + str(native)
    message += "。请先核对当前窗口和登记状态，避免重复提交；再联系管理员核查。"
    result = {"ok": False, "error": message, "error_code": code}
    if native is not None:
        result["winerror"] = native
    return result


def _cancel_pending_io(handle, overlapped):
    """Cancel and drain the I/O issued by this same thread before freeing it.

    Client ``io`` and server ``operation`` issue and wait on one private pipe
    handle in the same thread, with only one operation outstanding. CancelIo is
    available in supported pywin32 builds, whereas CancelIoEx is not always
    wrapped. No pointer to the opaque PyOVERLAPPED object is manufactured here.

    A cancellation request does not itself complete I/O. GetOverlappedResult
    waits until completion (normal or aborted) before its event/buffer may die.
    https://learn.microsoft.com/windows/win32/api/ioapiset/nf-ioapiset-cancelio
    """
    import pywintypes
    import win32file

    cancellation_error = None
    try:
        win32file.CancelIo(handle)
    except pywintypes.error as exc:
        if exc.winerror != 1168:  # ERROR_NOT_FOUND: completion won the race.
            cancellation_error = exc
    try:
        win32file.GetOverlappedResult(handle, overlapped, True)
    except pywintypes.error as exc:
        # All are terminal outcomes of a canceled/disconnected named-pipe I/O.
        # GetOverlappedResult(wait=True) has drained the operation before return.
        if exc.winerror not in (995, 109, 232, 233):
            raise
    if cancellation_error is not None:
        raise cancellation_error


def handle_request(collector, owner, body, session_id=None):
    if body.get("action") == "list":
        return {"owner": owner, "mapped_name": collector.student_for(owner), "processes": collector.own_processes(owner), "cases": [c for c in collector.store.cases() if c["owner"].casefold() == owner.casefold()], "current_session": collector.current_session(owner, session_id)}
    if body.get("action") == "register":
        return {"case": collector.register(owner, body)}
    if body.get("action") == "identify_session":
        if session_id is None:
            raise ValueError("无法确定调用者的 Windows 会话")
        return {"session": collector.identify_session(owner, session_id, body.get("student", ""))}
    raise ValueError("不支持的操作")


def _connect_named_pipe(pipe):
    """Wait only when ConnectNamedPipe actually issued pending overlapped I/O.

    pywin32 returns 0, ERROR_IO_PENDING (997), or ERROR_PIPE_CONNECTED (535).
    A client may connect before this call; 535 then means a good connection but
    no pending operation and no event to wait on or GetOverlappedResult to drain.
    https://github.com/mhammond/pywin32/blob/b311/win32/src/win32pipe.i#L178-L211
    """
    import pywintypes
    import win32api
    import win32event
    import win32file
    import win32pipe

    ov = pywintypes.OVERLAPPED()
    ov.hEvent = win32event.CreateEvent(None, True, False, None)
    try:
        try:
            status = win32pipe.ConnectNamedPipe(pipe, ov)
        except pywintypes.error as exc:
            if exc.winerror not in (535, 997):
                raise
            status = exc.winerror
        if status in (0, 535):
            return  # Completed synchronously, or the client was already connected.
        if status != 997:
            raise RuntimeError("Unexpected ConnectNamedPipe status: " + repr(status))
        try:
            win32event.WaitForSingleObject(ov.hEvent, win32event.INFINITE)
        except BaseException:
            _cancel_pending_io(pipe, ov)
            raise
        win32file.GetOverlappedResult(pipe, ov, True)
    finally:
        win32api.CloseHandle(ov.hEvent)


def serve(collector, name, ready=None, handler=None, with_identity=False, with_pid=False):
    import pywintypes
    import win32api
    import win32con
    import win32event
    import win32file
    import win32pipe
    import win32security
    import win32timezone  # TokenStatistics converts FILETIME using this module.

    sa = pywintypes.SECURITY_ATTRIBUTES()
    # 0x12019b = read/write data/attributes/EA + read-control/synchronize; excludes 0x4.
    sa.SECURITY_DESCRIPTOR = win32security.ConvertStringSecurityDescriptorToSecurityDescriptor(
        "D:P(D;;GA;;;NU)(A;;GA;;;SY)(A;;GA;;;BA)(A;;0x12019b;;;AU)", 1)
    pipe = win32pipe.CreateNamedPipe(
        rf"\\.\pipe\{name}",
        win32pipe.PIPE_ACCESS_DUPLEX | win32file.FILE_FLAG_OVERLAPPED | 0x00080000,
        win32pipe.PIPE_TYPE_MESSAGE | win32pipe.PIPE_READMODE_MESSAGE | win32pipe.PIPE_WAIT | 0x8,
        1, MAX_MESSAGE, MAX_MESSAGE, 5000, sa)
    if ready:
        ready.set()

    def operation(start, timeout=5000):
        ov = pywintypes.OVERLAPPED()
        ov.hEvent = win32event.CreateEvent(None, True, False, None)
        try:
            result = start(ov)
            if win32event.WaitForSingleObject(ov.hEvent, timeout) == win32con.WAIT_TIMEOUT:
                _cancel_pending_io(pipe, ov)
                raise TimeoutError("本机登记请求超时")
            count = win32file.GetOverlappedResult(pipe, ov, True)
            return result, count
        finally:
            win32api.CloseHandle(ov.hEvent)

    while True:
        try:
            # No timeout while waiting for a client; this runs in its own daemon thread.
            _connect_named_pipe(pipe)
            (code, data), count = operation(lambda ov: win32file.ReadFile(pipe, win32file.AllocateReadBuffer(16384), ov))
            body = json.loads(bytes(data[:count]).decode("utf-8"))
            win32security.ImpersonateNamedPipeClient(pipe)
            token = None
            try:
                token = win32security.OpenThreadToken(win32api.GetCurrentThread(), win32con.TOKEN_QUERY, True)
            finally:
                win32security.RevertToSelf()
            try:
                sid = win32security.GetTokenInformation(token, win32security.TokenUser)[0]
                session_id = win32security.GetTokenInformation(token, win32security.TokenSessionId)
                auth_id = str(win32security.GetTokenInformation(token, win32security.TokenStatistics)["AuthenticationId"]) if with_identity else None
            finally:
                if token:
                    token.Close()
            # Resolve the copied SID after reverting; identification-level tokens cannot
            # perform the RPC used by LookupAccountSid on every Windows configuration.
            account, domain, _ = win32security.LookupAccountSid(None, sid)
            owner = f"{domain}\\{account}" if domain else account
            try:
                args = (collector, owner, body, session_id, auth_id) if with_identity else (collector, owner, body, session_id)
                if with_pid:
                    import ctypes
                    from ctypes import wintypes
                    client_pid = wintypes.ULONG()
                    get_pid = ctypes.WinDLL("kernel32", use_last_error=True).GetNamedPipeClientProcessId
                    get_pid.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.ULONG)]
                    if not get_pid(int(pipe), ctypes.byref(client_pid)):
                        raise ValueError("无法核实启动程序的进程身份")
                    args += (client_pid.value,)
                result = {"ok": True, **(handler or handle_request)(*args)}
            except (ValueError, TypeError) as exc:
                result = {"ok": False, "error": str(exc)}
            except Exception as exc:
                result = _service_failure(exc)
            try:
                encoded = json.dumps(result, ensure_ascii=False).encode("utf-8")
            except Exception as exc:
                # A malformed handler response is also a service failure, not
                # a transport disconnect and not permission to retry a launch.
                encoded = json.dumps(_service_failure(exc), ensure_ascii=False).encode("utf-8")
            if len(encoded) > MAX_MESSAGE:
                encoded = b'{"ok":false,"error":"Too many processes"}'
            operation(lambda ov: win32file.WriteFile(pipe, encoded, ov))
            # Wait for receipt before disconnecting, which would discard unread pipe data.
            operation(lambda ov: win32file.ReadFile(pipe, win32file.AllocateReadBuffer(1), ov))
        except Exception:
            logging.warning("本机登记请求失败", exc_info=True)
        finally:
            try:
                win32pipe.DisconnectNamedPipe(pipe)
            except pywintypes.error:
                pass


def call(name, body, expected_server_root=None, timeout_ms=5000):
    import pywintypes
    import win32api
    import win32event
    import win32file
    import win32pipe
    if type(timeout_ms) is not int or not 1000<=timeout_ms<=60000:
        raise ValueError("本机请求超时时间不正确")
    data = json.dumps(body, ensure_ascii=False).encode("utf-8")
    path = rf"\\.\pipe\{name}"
    deadline = time.monotonic() + timeout_ms / 1000
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("本机服务连接繁忙，请稍后重试")
        try:
            win32pipe.WaitNamedPipe(path, max(1, int(remaining * 1000)))
            # Another client can take the available instance between WaitNamedPipe
            # and CreateFile. Retry only before acquiring a handle or sending data.
            # Specific rights exclude GENERIC_WRITE's pipe-instance creation right.
            handle = win32file.CreateFile(path, 0x12019b, 0, None, win32file.OPEN_EXISTING,
                                         win32file.FILE_FLAG_OVERLAPPED | 0x00100000 | 0x00010000, None)
            break
        except pywintypes.error as exc:
            if exc.winerror != 231:  # ERROR_PIPE_BUSY; other failures are not transient contention.
                raise
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("本机服务连接繁忙，请稍后重试") from exc
            time.sleep(min(0.01, remaining))
    try:
        if expected_server_root is not None:
            # Prevent an unprivileged fake pipe from granting launch permission.
            import ctypes
            from ctypes import wintypes
            import os
            kernel = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel.GetNamedPipeServerProcessId.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.ULONG)]
            kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
            kernel.OpenProcess.restype = wintypes.HANDLE
            kernel.QueryFullProcessImageNameW.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD)]
            kernel.CloseHandle.argtypes = [wintypes.HANDLE]
            pid = wintypes.ULONG()
            if not kernel.GetNamedPipeServerProcessId(int(handle), ctypes.byref(pid)):
                raise PermissionError("无法核实本机服务身份")
            process = kernel.OpenProcess(0x1000, False, pid.value)
            if process:
                try:
                    path_buffer = ctypes.create_unicode_buffer(32768)
                    size = wintypes.DWORD(len(path_buffer))
                    if not kernel.QueryFullProcessImageNameW(process, 0, path_buffer, ctypes.byref(size)):
                        raise PermissionError("无法核实本机服务程序路径")
                    image = path_buffer.value
                finally:
                    kernel.CloseHandle(process)
            else:
                # Some SYSTEM processes refuse even limited-query handles; the kernel's
                # process list still reports the image path without opening the process.
                try:
                    import psutil
                    image = psutil.Process(pid.value).exe()
                except Exception:
                    raise PermissionError("无法读取本机服务程序路径") from None
            root = os.path.normcase(os.path.abspath(expected_server_root))
            server = os.path.normcase(os.path.abspath(image))
            if os.path.commonpath([root, server]) != root or os.path.basename(server) != "labconsole.exe":
                raise PermissionError("当前本机管道不属于受保护的控制台服务")
        win32pipe.SetNamedPipeHandleState(handle, win32pipe.PIPE_READMODE_MESSAGE, None, None)
        def io(start):
            ov = pywintypes.OVERLAPPED()
            ov.hEvent = win32event.CreateEvent(None, True, False, None)
            try:
                result = start(ov)
                # Migration status checks may retry. Share their time limit
                # across pipe acquisition, sending, receiving and the ACK.
                wait_ms = timeout_ms
                if body == {"action": "upgrade_status"}:
                    wait_ms = max(0, int((deadline - time.monotonic()) * 1000))
                if win32event.WaitForSingleObject(ov.hEvent, wait_ms) == 258:
                    _cancel_pending_io(handle, ov)
                    raise TimeoutError("本机客户端响应超时")
                count = win32file.GetOverlappedResult(handle, ov, True)
                return result, count
            finally:
                win32api.CloseHandle(ov.hEvent)
        io(lambda ov: win32file.WriteFile(handle, data, ov))
        (_, result), count = io(lambda ov: win32file.ReadFile(handle, win32file.AllocateReadBuffer(MAX_MESSAGE), ov))
        parsed = json.loads(bytes(result[:count]).decode("utf-8"))
        io(lambda ov: win32file.WriteFile(handle, b"1", ov))
    finally:
        win32file.CloseHandle(handle)
    if not parsed.get("ok"):
        raise ServiceRequestError(parsed.get("error", "登记失败"),
                                  parsed.get("error_code"), parsed.get("winerror"))
    return parsed
