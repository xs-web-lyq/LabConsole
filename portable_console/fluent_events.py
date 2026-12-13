"""Read-only Fluent 2024 R2 event observation, using Ansys' v0 protocol.

The caller owns the launch grant, the server-info pathname and process identity.
This module never discovers existing sessions or launches/closes a Fluent session.
Only ``grpcRemoting.Events/BeginStreaming`` is invoked.  In particular there is
no Scheme/TUI evaluation, pause registration, transcript, watchdog or exit RPC.

Reference protocol: ansys-api-fluent 0.3.43, v0/events.proto.  PyFluent 0.26.1
uses the same service for Fluent 2024 R2; its ErrorEvent(code=0) is a connection
notification, *not* a calculation error.  No initial-running-state query exists
in that event protocol.  A connection is therefore unknown until a calculation
or iteration/timestep event positively establishes the state.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import ipaddress
import logging
import os
from pathlib import Path
import stat
import threading
import time
from typing import Callable


MAX_SERVER_INFO_BYTES = 4096
_LOG = logging.getLogger(__name__)
_TRANSITIONS = {
    "calculationsstartedevent": ("running", "calculations_started"),
    "calculationsresumedevent": ("running", "calculations_resumed"),
    "calculationspausedevent": ("paused", "calculations_paused"),
    "calculationsendedevent": ("stopped", "calculations_ended"),
}
_PROGRESS = {
    "iterationstartedevent", "iterationendedevent",
    "timestepstartedevent", "timestependedevent",
}


class ServerInfoError(ValueError):
    """Invalid, incomplete or non-local server-info file; never includes its text."""


@dataclass(frozen=True)
class ServerInfo:
    endpoint: str
    password: str = field(repr=False)

    @property
    def host(self) -> str:
        return self.endpoint[1:].partition("]:")[0] if self.endpoint.startswith("[") else self.endpoint.rpartition(":")[0]

    @property
    def port(self) -> int:
        return int(self.endpoint.rpartition(":")[2])


def read_server_info(path: str | os.PathLike, *, verify_local=None) -> ServerInfo:
    """Read a caller-approved server-info file, without logging credentials.

    By default only loopback is accepted. Passive monitoring can additionally
    prove an exact numeric NIC address and listener via verify_local.
    localhost is converted to 127.0.0.1 without a DNS lookup.  The launch helper
    must set REMOTING_SERVER_ADDRESS=127.0.0.1 in its *child* environment.  The
    caller must separately validate the grant, pathname and process ownership.
    """
    try:
        filename = Path(path)
        properties = filename.lstat()
        if not stat.S_ISREG(properties.st_mode) or properties.st_size > MAX_SERVER_INFO_BYTES:
            raise ServerInfoError("server_info_invalid_file")
        if stat.S_ISLNK(properties.st_mode) or getattr(properties, "st_file_attributes", 0) & 0x400:
            raise ServerInfoError("server_info_reparse_point")
        with filename.open("rb") as stream:
            opened = os.fstat(stream.fileno())
            if (not stat.S_ISREG(opened.st_mode)
                    or (properties.st_dev, properties.st_ino) != (opened.st_dev, opened.st_ino)):
                raise ServerInfoError("server_info_file_changed")
            raw = stream.read(MAX_SERVER_INFO_BYTES + 1)
        if len(raw) > MAX_SERVER_INFO_BYTES:
            raise ServerInfoError("server_info_too_large")
        lines = raw.decode("utf-8-sig").splitlines()
        if len(lines) != 2:
            raise ServerInfoError("server_info_incomplete")
        address, password = (line.strip() for line in lines)
        if not password or len(password) > 1024 or any(ord(c) < 33 or ord(c) > 126 for c in password):
            raise ServerInfoError("server_info_invalid_password")
        if address.startswith("["):
            host, separator, port_text = address[1:].partition("]:")
        else:
            host, separator, port_text = address.rpartition(":")
        if not separator or not port_text.isascii() or not port_text.isdigit():
            raise ServerInfoError("server_info_invalid_endpoint")
        port = int(port_text)
        if not 1 <= port <= 65535:
            raise ServerInfoError("server_info_invalid_port")
        if host.casefold() == "localhost":
            host = "127.0.0.1"
        try:
            numeric = ipaddress.ip_address(host)
        except ValueError:
            raise ServerInfoError("server_info_nonlocal_endpoint") from None
        if not numeric.is_loopback and (verify_local is None or "%" in host
                or numeric.is_unspecified or numeric.is_multicast
                or not verify_local(str(numeric), port)):
            raise ServerInfoError("server_info_nonlocal_endpoint")
        endpoint = f"[{numeric}]:{port}" if numeric.version == 6 else f"{numeric}:{port}"
        return ServerInfo(endpoint, password)
    except ServerInfoError:
        raise
    except (OSError, UnicodeError, ValueError):
        raise ServerInfoError("server_info_unavailable") from None


def decode_event(response, session_id: str, observed_at: float | None = None) -> dict | None:
    """Translate an official event message, excluding arbitrary server strings.

    A timestep ending is positive evidence of calculation activity, never proof
    that the whole transient calculation has finished.  ErrorEvent(code=0) is
    ignored.  Keeping raw server messages out of notifications also avoids
    accidentally persisting a pathname, transcript or server password.
    """
    name = response.WhichOneof("as")
    transition = _TRANSITIONS.get(name)
    error_code = None
    if transition:
        state, event = transition
    elif name in _PROGRESS:
        state, event = "running", "calculation_progress"
    elif name == "errorevent":
        error_code = int(response.errorevent.errorCode)
        if error_code == 0:
            return None
        state, event = "stopped", "fatal_error"
    else:
        return None
    result = {"session_id": session_id, "state": state, "event": event,
              "observed_at": time.time() if observed_at is None else float(observed_at)}
    if error_code is not None:
        result["error_code"] = error_code
    return result


def _load_protocol():
    # Explicit lazy imports keep ordinary console startup possible when a source
    # environment lacks the optional native transport. Frozen delivery includes
    # these two packages; no full PyFluent object with cleanup_on_exit is created.
    import grpc
    from ansys.api.fluent.v0 import events_pb2, events_pb2_grpc
    return grpc, events_pb2, events_pb2_grpc


class FluentEventObserver:
    """A reconnecting, daemon-thread subscriber for one immutable launch session.

    ``callback`` receives dictionaries produced by :func:`decode_event`, plus
    ``unknown`` notifications for connecting/transport failure.  It must be fast
    and must not call back into this observer while holding a solver lock.
    ``stop`` cancels this subscription and closes this client's channel only.
    A channel loss never becomes ``stopped``: unobserved time must stay frozen.
    """

    def __init__(self, session_id: str, server_info_file: str | os.PathLike,
                 callback: Callable[[dict], None], *, clock=time.time,
                 connect_timeout: float = 2.0, retry_interval: float = 1.0,
                 endpoint_validator: Callable[[str, str, int], bool] | None = None):
        if not session_id:
            raise ValueError("session_id_required")
        self.session_id = str(session_id)
        self.server_info_file = Path(server_info_file)
        self.callback = callback
        self.clock = clock
        self.connect_timeout = float(connect_timeout)
        self.retry_interval = float(retry_interval)
        self.endpoint_validator = endpoint_validator
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._thread = None
        self._channel = None
        self._call = None
        self._last_state = None
        self._last_unknown = None

    @property
    def alive(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def start(self):
        with self._lock:
            if self._thread is not None:
                return self
            self._thread = threading.Thread(target=self._run,
                                            name="FluentEventObserver", daemon=True)
            self._thread.start()
        return self

    def stop(self, timeout: float = 3.0):
        self._stop.set()
        with self._lock:
            call, channel, thread = self._call, self._channel, self._thread
        if call is not None:
            call.cancel()
        if channel is not None:
            channel.close()
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout)

    close = stop

    def _emit(self, notification: dict):
        if self._stop.is_set():
            return
        state = notification["state"]
        if notification["event"] == "calculation_progress" and self._last_state == "running":
            return  # Progress can be very frequent; the parent already knows it is running.
        reason = notification.get("reason")
        if state == "unknown":
            if self._last_state == state and reason == self._last_unknown:
                return
        try:
            self.callback(notification)
            self._last_state = state
            if state == "unknown":
                self._last_unknown = reason
        except Exception:
            # Do not expose exception text, which may include a credential or RPC
            # metadata. A failed consumer must not stop an unrelated solver.
            _LOG.error("Fluent event callback failed")

    def _unknown(self, reason: str):
        self._emit({"session_id": self.session_id, "state": "unknown",
                    "event": "observation_unknown", "reason": reason,
                    "observed_at": float(self.clock())})

    def _read_info(self):
        return read_server_info(self.server_info_file)

    def _run(self):
        try:
            grpc, events_pb2, events_pb2_grpc = _load_protocol()
        except Exception:
            self._unknown("observer_dependency_unavailable")
            return
        self._unknown("connecting")
        while not self._stop.is_set():
            channel = None
            try:
                info = self._read_info()
                if self.endpoint_validator is not None:
                    try:
                        approved = bool(self.endpoint_validator(
                            self.session_id, info.host, info.port))
                    except Exception:
                        approved = False
                    if not approved:
                        self._unknown("endpoint_identity_unconfirmed")
                        self._stop.wait(self.retry_interval)
                        continue
                channel = grpc.insecure_channel(info.endpoint, options=[
                    ("grpc.enable_http_proxy", 0),
                    ("grpc.max_receive_message_length", 1024 * 1024),
                    ("grpc.keepalive_time_ms", 20000),
                    ("grpc.keepalive_timeout_ms", 10000),
                    ("grpc.keepalive_permit_without_calls", 1),
                    ("grpc.http2.max_pings_without_data", 0),
                ])
                with self._lock:
                    if self._stop.is_set():
                        return
                    self._channel = channel
                grpc.channel_ready_future(channel).result(timeout=self.connect_timeout)
                if self._stop.is_set():
                    return
                if self.endpoint_validator is not None and not self.endpoint_validator(
                        self.session_id, info.host, info.port):
                    self._unknown("endpoint_identity_unconfirmed")
                    self._stop.wait(self.retry_interval)
                    continue
                # Channel-ready is not a solver state. Start *only* the events
                # stream: there is no initial state-changing/query RPC here.
                self._unknown("connected_state_unconfirmed")
                call = events_pb2_grpc.EventsStub(channel).BeginStreaming(
                    events_pb2.BeginStreamingRequest(),
                    metadata=(("password", info.password),))
                with self._lock:
                    self._call = call
                    if self._stop.is_set():
                        call.cancel()
                for response in call:
                    if self._stop.is_set():
                        break
                    notification = decode_event(response, self.session_id, self.clock())
                    if notification is not None:
                        self._emit(notification)
                if not self._stop.is_set():
                    self._unknown("event_stream_closed")
            except ServerInfoError as exc:
                self._unknown(str(exc))  # Only our fixed, non-secret error codes.
            except grpc.RpcError as exc:
                self._unknown("grpc_" + exc.code().name.lower())
            except grpc.FutureTimeoutError:
                self._unknown("connect_timeout")
            except Exception:
                self._unknown("observer_transport_failure")
            finally:
                with self._lock:
                    self._call = None
                    self._channel = None
                if channel is not None:
                    channel.close()
            self._stop.wait(self.retry_interval)
