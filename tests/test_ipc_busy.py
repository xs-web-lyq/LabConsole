"""Retry only pipe acquisition races; never replay a registration or launch request."""
import json
import sys
from types import SimpleNamespace

import pytest

from agent import ipc


class PipeError(Exception):
    def __init__(self, code):
        self.winerror = code
        super().__init__(code)


class Clock:
    def __init__(self):
        self.now = 100.0
        self.sleeps = []

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        assert seconds > 0
        self.sleeps.append(seconds)
        self.now += seconds


@pytest.fixture
def pipe(monkeypatch):
    """All pipe, event and clock operations are fake; no Windows endpoint is used."""
    clock = Clock()
    state = SimpleNamespace(
        wait_errors=[], create_errors=[], wait_costs=[], wait_timeouts=[], create_calls=[],
        writes=[], reads=0, closed=[], closed_events=[], write_error=None,
        read_error=None, clock=clock,
    )

    def wait(path, timeout):
        assert path == r"\\.\pipe\isolated-test"
        state.wait_timeouts.append(timeout)
        if state.wait_costs:
            clock.now += state.wait_costs.pop(0)
        if state.wait_errors:
            error = state.wait_errors.pop(0)
            if error is not None:
                raise PipeError(error)

    def create(*args):
        state.create_calls.append(args)
        if state.create_errors:
            error = state.create_errors.pop(0)
            if error is not None:
                raise PipeError(error)
        return 700

    def write(handle, data, ov):
        assert handle == 700
        state.writes.append(data)
        if state.write_error is not None:
            raise PipeError(state.write_error)
        ov.count = len(data)
        return 0, None

    def read(handle, buffer, ov):
        assert handle == 700
        state.reads += 1
        if state.read_error is not None:
            raise PipeError(state.read_error)
        data = b'{"ok":true,"allowed":true}'
        ov.count = len(data)
        return 0, data

    def unexpected_cancel(*args):
        pytest.fail("No pending I/O should be cancelled in this test")

    monkeypatch.setattr(ipc, "time", clock)
    monkeypatch.setitem(sys.modules, "pywintypes", SimpleNamespace(
        error=PipeError, OVERLAPPED=lambda: SimpleNamespace(hEvent=None),
    ))
    monkeypatch.setitem(sys.modules, "win32api", SimpleNamespace(CloseHandle=state.closed_events.append))
    monkeypatch.setitem(sys.modules, "win32event", SimpleNamespace(
        CreateEvent=lambda *args: 900, WaitForSingleObject=lambda *args: 0,
    ))
    monkeypatch.setitem(sys.modules, "win32file", SimpleNamespace(
        OPEN_EXISTING=3, FILE_FLAG_OVERLAPPED=0x40000000,
        CreateFile=create, CloseHandle=state.closed.append,
        WriteFile=write, ReadFile=read, AllocateReadBuffer=lambda count: None,
        GetOverlappedResult=lambda handle, ov, wait: ov.count,
        CancelIoEx=unexpected_cancel,
    ))
    monkeypatch.setitem(sys.modules, "win32pipe", SimpleNamespace(
        WaitNamedPipe=wait, PIPE_READMODE_MESSAGE=2,
        SetNamedPipeHandleState=lambda *args: None,
    ))
    return state


def test_status_check_uses_remaining_budget_for_io(pipe):
    waits=[]
    sys.modules["win32event"].WaitForSingleObject=lambda event,ms: waits.append(ms) or 0
    pipe.wait_costs.append(2.5)
    assert ipc.call("isolated-test", {"action":"upgrade_status"},timeout_ms=3000)["ok"]
    assert waits==[500,500,500]


@pytest.mark.parametrize("stage", ["wait", "create"])
def test_busy_pipe_retries_before_sending_once(pipe, stage):
    getattr(pipe, stage + "_errors").extend([231, 231, None])
    result = ipc.call("isolated-test", {"action": "gate_started", "grant": "one-use"})
    assert result == {"ok": True, "allowed": True}
    assert len(pipe.wait_timeouts) == 3
    assert pipe.wait_timeouts[0] > pipe.wait_timeouts[1] > pipe.wait_timeouts[2]
    assert pipe.clock.sleeps == [0.01, 0.01]
    assert [json.loads(pipe.writes[0]), pipe.writes[1]] == [
        {"action": "gate_started", "grant": "one-use"}, b"1",
    ]
    assert pipe.reads == 1
    assert pipe.closed == [700]
    assert len(pipe.closed_events) == 3
    # Rights and identification-only, overlapped flags remain unchanged.
    assert pipe.create_calls[-1][1:3] == (0x12019b, 0)
    assert pipe.create_calls[-1][5] == 0x40110000


def test_time_spent_waiting_is_deducted_from_retry_budget(pipe):
    pipe.wait_costs.append(0.75)
    pipe.create_errors.extend([231, None])
    assert ipc.call("isolated-test", {"action": "list"}, timeout_ms=1000)["ok"]
    assert pipe.wait_timeouts[0] == 1000
    assert 230 <= pipe.wait_timeouts[1] <= 240
    assert pipe.clock.now == pytest.approx(100.76)
    assert pipe.clock.sleeps == [0.01]
    assert pipe.closed == [700]


@pytest.mark.parametrize("stage", ["wait", "create"])
def test_continuous_busy_exhausts_one_connection_deadline(pipe, stage):
    getattr(pipe, stage + "_errors").extend([231] * 1000)
    with pytest.raises(TimeoutError, match="连接繁忙"):
        ipc.call("isolated-test", {"action": "register"}, timeout_ms=1000)
    assert pipe.clock.now == pytest.approx(101.0)
    assert sum(pipe.clock.sleeps) == pytest.approx(1.0)
    assert 1 <= len(pipe.wait_timeouts) <= 102
    assert max(pipe.wait_timeouts) <= 1000
    assert all(1 <= timeout <= 1000 for timeout in pipe.wait_timeouts)
    assert pipe.wait_timeouts[-1] < pipe.wait_timeouts[0]
    assert pipe.writes == [] and pipe.reads == 0 and pipe.closed == []


@pytest.mark.parametrize("stage", ["wait", "create"])
@pytest.mark.parametrize("code", [5, 2, 121])
def test_non_busy_connection_errors_are_not_retried(pipe, stage, code):
    getattr(pipe, stage + "_errors").append(code)
    with pytest.raises(PipeError) as error:
        ipc.call("isolated-test", {"action": "register"})
    assert error.value.winerror == code
    assert len(pipe.wait_timeouts) == 1
    assert len(pipe.create_calls) == (stage == "create")
    assert pipe.clock.sleeps == []
    assert pipe.writes == [] and pipe.closed == []


@pytest.mark.parametrize("stage", ["write", "read"])
def test_request_is_not_replayed_after_io_starts(pipe, stage):
    setattr(pipe, stage + "_error", 231)
    with pytest.raises(PipeError) as error:
        ipc.call("isolated-test", {"action": "start", "student_id": "once"})
    assert error.value.winerror == 231
    assert len(pipe.wait_timeouts) == len(pipe.create_calls) == len(pipe.writes) == 1
    assert json.loads(pipe.writes[0]) == {"action": "start", "student_id": "once"}
    assert pipe.reads == (stage == "read")
    assert pipe.clock.sleeps == []
    assert pipe.closed == [700]
    assert len(pipe.closed_events) == (1 if stage == "write" else 2)


def test_identity_failure_after_busy_closes_handle_without_sending(pipe, monkeypatch):
    import ctypes

    pipe.create_errors.extend([231, None])

    def get_pid(handle, output):
        assert handle == 700
        output._obj.value = 42
        return 1

    def query_image(handle, flags, output, size):
        output.value = r"C:\untrusted\LabConsole.exe"
        return 1

    closed_processes = []
    kernel = SimpleNamespace(
        GetNamedPipeServerProcessId=get_pid,
        OpenProcess=lambda *args: 800,
        QueryFullProcessImageNameW=query_image,
        CloseHandle=lambda handle: closed_processes.append(handle),
    )
    monkeypatch.setattr(ctypes, "WinDLL", lambda *args, **kwargs: kernel)
    with pytest.raises(PermissionError, match="受保护"):
        ipc.call("isolated-test", {"action": "gate_authorize"},
                 expected_server_root=r"C:\ProgramData\LabConsole\runtime")
    assert len(pipe.create_calls) == 2 and pipe.clock.sleeps == [0.01]
    assert closed_processes == [800] and pipe.closed == [700]
    assert pipe.writes == [] and pipe.reads == 0
