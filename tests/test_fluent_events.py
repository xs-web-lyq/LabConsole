"""Official protocol fixtures only: these tests never locate/connect to Fluent."""
from concurrent import futures
import queue
import threading
import time

import pytest

from portable_console.fluent_events import (
    FluentEventObserver, ServerInfoError, decode_event, read_server_info,
)

grpc = pytest.importorskip("grpc", reason="requires packaged grpcio transport")
proto = pytest.importorskip("ansys.api.fluent.v0.events_pb2")
stubs = pytest.importorskip("ansys.api.fluent.v0.events_pb2_grpc")


def test_server_info_local_only_and_no_credential_representations(tmp_path):
    filename = tmp_path / "approved.txt"
    for address, expected in (("127.0.0.1:12001", "127.0.0.1:12001"),
                              ("localhost:12001", "127.0.0.1:12001"),
                              ("[::1]:12001", "[::1]:12001")):
        filename.write_text(address + "\nsecret-only-in-fixture\n", encoding="utf-8")
        result = read_server_info(filename)
        assert result.endpoint == expected
        assert result.port == 12001 and result.host in ("127.0.0.1", "::1")
        assert result.password == "secret-only-in-fixture"
        assert "secret-only-in-fixture" not in repr(result)
    for content in ("192.0.2.4:1234\nSECRET", "evil.invalid:1234\nSECRET",
                    "localhost:0\nSECRET", "localhost:65536\nSECRET",
                    "localhost:1234\n", "localhost:1234\nSECRET\nextra",
                    "localhost:1234\nSECRET\x00", "x" * 4097):
        filename.write_text(content, encoding="utf-8")
        with pytest.raises(ServerInfoError) as caught:
            read_server_info(filename)
        assert "SECRET" not in str(caught.value)


def test_partial_missing_or_invalid_encoding_is_unknown_not_a_secret_error(tmp_path):
    missing = tmp_path / "not-created-yet.txt"
    with pytest.raises(ServerInfoError, match="server_info_unavailable"):
        read_server_info(missing)
    missing.write_bytes(b"\xff\xfe\xfa")
    with pytest.raises(ServerInfoError, match="server_info_unavailable"):
        read_server_info(missing)


@pytest.mark.parametrize("name,state,event", [
    ("calculationsstartedevent", "running", "calculations_started"),
    ("calculationsresumedevent", "running", "calculations_resumed"),
    ("calculationspausedevent", "paused", "calculations_paused"),
    ("calculationsendedevent", "stopped", "calculations_ended"),
    ("iterationstartedevent", "running", "calculation_progress"),
    ("iterationendedevent", "running", "calculation_progress"),
    ("timestepstartedevent", "running", "calculation_progress"),
    ("timestependedevent", "running", "calculation_progress"),
])
def test_exact_solver_events_and_transient_step_is_not_whole_job_end(name, state, event):
    response = proto.BeginStreamingResponse()
    getattr(response, name).SetInParent()
    result = decode_event(response, "grant-A", 1234.5)
    assert result == dict(session_id="grant-A", state=state, event=event, observed_at=1234.5)


def test_zero_error_is_connection_handshake_and_nonzero_error_stops_without_raw_message():
    assert decode_event(proto.BeginStreamingResponse(errorevent=proto.ErrorEvent(
        errorCode=0, message="server running without error")), "A") is None
    response = proto.BeginStreamingResponse(errorevent=proto.ErrorEvent(
        errorCode=9, message="fixture secret-password must not escape"))
    result = decode_event(response, "A", 10)
    assert result == dict(session_id="A", state="stopped", event="fatal_error",
                          observed_at=10, error_code=9)
    assert "secret-password" not in str(result)
    assert decode_event(proto.BeginStreamingResponse(), "A") is None
    assert decode_event(proto.BeginStreamingResponse(
        initializedevent=proto.InitializedEvent()), "A") is None


class FakeFluent:
    """An isolated loopback service exposing precisely the official Events RPC."""

    def __init__(self, tmp_path):
        self.events = queue.Queue()
        self.requests = []
        self.connected = threading.Event()
        self.cancelled = threading.Event()
        self.active = True
        owner = self

        class Events(stubs.EventsServicer):
            def BeginStreaming(self, request, context):
                owner.requests.append((request.SerializeToString(), dict(context.invocation_metadata())))
                if dict(context.invocation_metadata()).get("password") != "isolated-fixture":
                    context.abort(grpc.StatusCode.UNAUTHENTICATED, "fixture bad password")
                owner.connected.set()
                context.add_callback(owner.cancelled.set)
                while context.is_active() and owner.active:
                    try:
                        value = owner.events.get(timeout=0.03)
                    except queue.Empty:
                        continue
                    if value == "disconnect":
                        context.abort(grpc.StatusCode.UNAVAILABLE, "secret in errors not forwarded")
                    yield value

        self.server = grpc.server(futures.ThreadPoolExecutor(max_workers=2))
        stubs.add_EventsServicer_to_server(Events(), self.server)
        port = self.server.add_insecure_port("127.0.0.1:0")
        assert port
        self.server.start()
        self.info = tmp_path / "isolated-server-info.txt"
        self.info.write_text(f"127.0.0.1:{port}\nisolated-fixture\n", encoding="utf-8")

    def send(self, name):
        response = proto.BeginStreamingResponse()
        getattr(response, name).SetInParent()
        self.events.put(response)

    def stop(self):
        self.active = False
        self.server.stop(0).wait(2)


def await_event(events, *, state=None, event=None, reason=None):
    until = time.monotonic() + 5
    while time.monotonic() < until:
        try:
            value = events.get(timeout=0.05)
        except queue.Empty:
            continue
        if ((state is None or value["state"] == state)
                and (event is None or value["event"] == event)
                and (reason is None or value.get("reason") == reason)):
            return value
    raise AssertionError(f"No event arrived: {state}, {event}, {reason}")


def test_real_grpc_stream_pause_end_resume_disconnect_and_close_only_subscription(tmp_path):
    fake = FakeFluent(tmp_path)
    received = queue.Queue()
    observer = FluentEventObserver("immutable-grant-A", fake.info, received.put,
                                   retry_interval=0.05, connect_timeout=0.3).start()
    try:
        assert fake.connected.wait(3)
        connected = await_event(received, reason="connected_state_unconfirmed")
        assert connected["state"] == "unknown"
        fake.send("calculationsstartedevent")
        assert await_event(received, state="running")["session_id"] == "immutable-grant-A"
        fake.send("calculationspausedevent")
        await_event(received, state="paused")
        fake.send("calculationsresumedevent")
        await_event(received, state="running")
        fake.send("calculationsendedevent")
        await_event(received, state="stopped")
        # The fake server deliberately keeps running after the calculation ends.
        assert fake.active and observer.alive
        fake.send("calculationsstartedevent")
        await_event(received, state="running")
        fake.events.put("disconnect")
        unknown = await_event(received, state="unknown", reason="grpc_unavailable")
        assert "secret" not in str(unknown)
        await_event(received, reason="connected_state_unconfirmed")
        # No guessed running state is emitted after reconnect. An actual progress
        # event can recover when Started was missed while this client was offline.
        fake.send("timestependedevent")
        await_event(received, state="running", event="calculation_progress")
        observer.stop()
        assert not observer.alive and fake.active
        assert fake.cancelled.wait(2)
        assert all(body == b"" and md["password"] == "isolated-fixture"
                   for body, md in fake.requests)
        # A second observer can still subscribe: closing the first did not invoke
        # Exit or alter the solver. No other RPC is exposed by this fake service.
        observer2 = FluentEventObserver("B", fake.info, received.put).start()
        try:
            await_event(received, reason="connected_state_unconfirmed")
            fake.send("calculationsendedevent")
            assert await_event(received, state="stopped")["session_id"] == "B"
        finally:
            observer2.stop()
    finally:
        observer.stop()
        fake.stop()


def test_missing_launch_info_retries_then_subscribes_without_adopting_other_session(tmp_path):
    fake = FakeFluent(tmp_path)
    approved = tmp_path / "new-grant-only.txt"
    received = queue.Queue()
    observer = FluentEventObserver("new-grant", approved, received.put,
                                   retry_interval=0.05).start()
    try:
        await_event(received, reason="server_info_unavailable")
        assert not fake.connected.is_set()
        approved.write_bytes(fake.info.read_bytes())
        assert fake.connected.wait(3)
        await_event(received, reason="connected_state_unconfirmed")
        fake.send("calculationsstartedevent")
        assert await_event(received, state="running")["session_id"] == "new-grant"
    finally:
        observer.stop()
        fake.stop()


def test_endpoint_must_match_bound_session_before_any_rpc_and_validator_errors_stay_unknown(tmp_path):
    fake = FakeFluent(tmp_path)
    received = queue.Queue()
    checked = []
    permitted = [False]

    def validate(session_id, host, port):
        checked.append((session_id, host, port))
        if len(checked) == 1:
            raise OSError("access denied plus fixture secret")
        return permitted[0]

    observer = FluentEventObserver("session-owned-by-A", fake.info, received.put,
                                   retry_interval=0.03, endpoint_validator=validate).start()
    try:
        unknown = await_event(received, reason="endpoint_identity_unconfirmed")
        assert "secret" not in str(unknown) and not fake.connected.is_set()
        time.sleep(0.12)
        assert len(checked) >= 2 and not fake.requests
        assert all(sid == "session-owned-by-A" and host == "127.0.0.1"
                   and isinstance(port, int) for sid, host, port in checked)
        permitted[0] = True
        assert fake.connected.wait(3)
        fake.send("calculationsstartedevent")
        assert await_event(received, state="running")["session_id"] == "session-owned-by-A"
    finally:
        observer.stop()
        fake.stop()
