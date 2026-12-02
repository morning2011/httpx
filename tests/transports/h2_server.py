"""
A scriptable, in-process HTTP/2 test server.

The harness runs a real ``h2`` state machine over plain TCP (h2c with prior
knowledge) inside background threads.  Because the server is threaded and
speaks raw sockets, it is independent of the client async runtime: the same
server works with ``httpx.AsyncClient`` under both asyncio and Trio (via the
``anyio`` pytest plugin) and with the synchronous ``httpx.Client``.

Test code registers route handlers keyed by URL path prefix.  Each request
stream is handled on its own thread and receives a :class:`StreamContext`
that can send response headers/data/END_STREAM, emit a single-stream
``RST_STREAM``, or emit a connection-level ``GOAWAY``.

All protocol and lifecycle events are recorded as observable records/counters
so that tests assert on behaviour (connection identity, delivered bytes,
frame-level events) rather than on internal call counts.

This is test-only infrastructure: it never touches the ``httpx`` production
implementation.
"""

from __future__ import annotations

import contextlib
import queue
import socket
import threading
import time
import typing
from dataclasses import dataclass, field

import h2.config
import h2.connection
import h2.errors
import h2.events
import h2.exceptions
import h2.settings

RouteHandler = typing.Callable[["StreamContext"], None]


def _header_value(
    headers: typing.Iterable[tuple[bytes, bytes]], name: bytes
) -> bytes | None:
    for key, value in headers:
        if key.lower() == name:
            return value
    return None


# HTTP/2 frame type 0x8 is WINDOW_UPDATE; its 4-byte payload is the
# increment with the reserved high bit cleared.
_WINDOW_UPDATE_FRAME_TYPE = 0x8


def _window_updates_in(payload: bytes) -> list[tuple[int, int]]:
    """Decode ``(stream_id, increment)`` pairs from serialized h2 frames."""
    updates: list[tuple[int, int]] = []
    view = memoryview(payload)
    offset = 0
    while offset + 9 <= len(view):
        length = (view[offset] << 16) | (view[offset + 1] << 8) | view[offset + 2]
        frame_type = view[offset + 3]
        stream_id = int.from_bytes(view[offset + 5 : offset + 9], "big") & (0x7FFFFFFF)
        body_start = offset + 9
        if (
            frame_type == _WINDOW_UPDATE_FRAME_TYPE
            and length == 4
            and body_start + 4 <= len(view)
        ):
            increment = (
                int.from_bytes(view[body_start : body_start + 4], "big") & 0x7FFFFFFF
            )
            updates.append((stream_id, increment))
        offset = body_start + length
    return updates


@dataclass
class ServerEvent:
    """A single observable server-side protocol/lifecycle event."""

    seq: int
    kind: str
    conn_id: int
    stream_id: int | None = None
    details: dict[str, typing.Any] = field(default_factory=dict)
    at: float = field(default_factory=time.monotonic)


class StreamContext:
    """Controls one HTTP/2 request stream handled by a route handler."""

    def __init__(
        self,
        connection: "H2ConnectionHandler",
        event: h2.events.RequestReceived,
    ) -> None:
        self._connection = connection
        self.server = connection.server
        self.stream_id = event.stream_id
        self.headers: list[tuple[bytes, bytes]] = list(event.headers)
        self.method: bytes = _header_value(event.headers, b":method") or b"GET"
        self.target: bytes = _header_value(event.headers, b":path") or b"/"
        self.path: str = self.target.split(b"?", 1)[0].decode("ascii", "replace")

        self._chunks: queue.Queue[bytes | None] = queue.Queue()
        self.request_bytes = 0
        self.request_ended = threading.Event()
        self.reset_by_peer = threading.Event()
        self.peer_reset_error: int | None = None
        self.response_started = False
        self.response_ended = False

    @property
    def conn_id(self) -> int:
        return self._connection.id

    @property
    def query(self) -> dict[str, str]:
        raw = self.target.split(b"?", 1)[1] if b"?" in self.target else b""
        result: dict[str, str] = {}
        for pair in raw.split(b"&"):
            if not pair:
                continue
            key, _, value = pair.partition(b"=")
            result[key.decode("ascii", "replace")] = value.decode("ascii", "replace")
        return result

    # -- receiving the request body -------------------------------------

    def _feed_data(self, data: bytes) -> None:
        self.request_bytes += len(data)
        self._chunks.put(data)

    def _feed_end(self) -> None:
        self.request_ended.set()
        self._chunks.put(None)

    def read_request_body(self, timeout: float = 10.0) -> bytes:
        """Read the full request body delivered on this stream."""
        chunks: list[bytes] = []
        while True:
            try:
                item = self._chunks.get(timeout=timeout)
            except queue.Empty as exc:  # pragma: no cover - defensive timeout
                raise TimeoutError(
                    f"timed out waiting for request body on stream {self.stream_id}"
                ) from exc
            if item is None:
                return b"".join(chunks)
            chunks.append(item)

    # -- sending the response --------------------------------------------

    def _response_headers(
        self,
        status: int,
        headers: typing.Iterable[tuple[str | bytes, str | bytes]],
    ) -> list[tuple[bytes, bytes]]:
        raw: list[tuple[bytes, bytes]] = [(b":status", str(status).encode("ascii"))]
        for key, value in headers:
            raw.append(
                (
                    key if isinstance(key, bytes) else key.encode("ascii"),
                    value if isinstance(value, bytes) else value.encode("utf-8"),
                )
            )
        # Observable connection/stream identity so tests can prove which
        # multiplexed connection served a response without inspecting pools.
        raw.append((b"x-test-h2-conn", str(self.conn_id).encode("ascii")))
        raw.append((b"x-test-h2-stream", str(self.stream_id).encode("ascii")))
        return raw

    def send_headers(
        self,
        status: int = 200,
        headers: typing.Iterable[tuple[str | bytes, str | bytes]] = (),
        end_stream: bool = False,
    ) -> None:
        raw_headers = self._response_headers(status, headers)
        with self._connection.lock:
            self._connection.h2.send_headers(
                self.stream_id, raw_headers, end_stream=end_stream
            )
            self._connection.flush_locked()
        self.response_started = True
        self.server.record(
            "response_headers_sent",
            self.conn_id,
            self.stream_id,
            status=status,
            end_stream=end_stream,
        )

    def send_data(self, data: bytes, end_stream: bool = False) -> None:
        # h2 does not split oversized payloads for us; frames must not exceed
        # the peer-advertised maximum frame size (default 16384).
        frame_max = self._connection.h2.max_outbound_frame_size or 16_384
        if not data:
            with self._connection.lock:
                self._connection.h2.send_data(
                    self.stream_id, b"", end_stream=end_stream
                )
                self._connection.flush_locked()
            if end_stream:
                self.response_ended = True
                self.server.record(
                    "response_end_sent",
                    self.conn_id,
                    self.stream_id,
                    bytes=0,
                )
            return

        total = len(data)
        offset = 0
        while offset < total:
            chunk = data[offset : offset + frame_max]
            offset += len(chunk)
            is_last_chunk = offset >= total
            with self._connection.lock:
                self._connection.h2.send_data(
                    self.stream_id,
                    chunk,
                    end_stream=end_stream and is_last_chunk,
                )
                self._connection.flush_locked()
        if end_stream:
            self.response_ended = True
            self.server.record(
                "response_end_sent",
                self.conn_id,
                self.stream_id,
                bytes=total,
            )

    def end_stream(self) -> None:
        with self._connection.lock:
            self._connection.h2.end_stream(self.stream_id)
            self._connection.flush_locked()
        self.response_ended = True
        self.server.record("response_end_sent", self.conn_id, self.stream_id, bytes=0)

    def send_response(
        self,
        status: int = 200,
        headers: typing.Iterable[tuple[str | bytes, str | bytes]] = (),
        body: bytes = b"",
    ) -> None:
        """Convenience helper for a complete response."""
        if body:
            self.send_headers(status, headers, end_stream=False)
            self.send_data(body, end_stream=True)
        else:
            self.send_headers(status, headers, end_stream=True)

    # -- transport-level failure injection ------------------------------

    def reset_stream(
        self, error_code: int | h2.errors.ErrorCodes = h2.errors.ErrorCodes.CANCEL
    ) -> None:
        """Send a RST_STREAM frame for this stream (single-stream reset)."""
        code = int(error_code)
        with self._connection.lock:
            self._connection.h2.reset_stream(self.stream_id, code)
            self._connection.flush_locked()
        self._connection.rsts_sent.append(
            {"stream_id": self.stream_id, "error_code": code}
        )
        self.server.record(
            "stream_reset_sent",
            self.conn_id,
            self.stream_id,
            error_code=code,
        )

    def send_goaway(
        self,
        last_stream_id: int | None = None,
        error_code: int | h2.errors.ErrorCodes = h2.errors.ErrorCodes.NO_ERROR,
    ) -> None:
        """Send a connection-level GOAWAY frame."""
        code = int(error_code)
        with self._connection.lock:
            self._connection.h2.close_connection(
                error_code=code, last_stream_id=last_stream_id
            )
            self._connection.flush_locked()
        effective_last = (
            self._connection.h2.highest_inbound_stream_id
            if last_stream_id is None
            else last_stream_id
        )
        self._connection.goaway_sent = {
            "last_stream_id": effective_last,
            "error_code": code,
        }
        self.server.record(
            "goaway_sent",
            self.conn_id,
            0,
            last_stream_id=effective_last,
            error_code=code,
        )


class H2ConnectionHandler:
    """Owns one accepted TCP connection and its h2 state machine."""

    def __init__(
        self, server: "H2TestServer", conn_id: int, sock: socket.socket
    ) -> None:
        self.server = server
        self.id = conn_id
        self.sock = sock
        self.lock = threading.RLock()
        self.h2 = h2.connection.H2Connection(
            config=h2.config.H2Configuration(
                client_side=False, validate_inbound_headers=False
            )
        )
        initial_values: dict[h2.settings.SettingCodes, int] = {
            # Advertise a realistic multiplexing limit so httpcore opens its
            # full stream concurrency semaphore instead of serialising streams
            # behind the initial "1 until remote settings arrive" default.
            h2.settings.SettingCodes.MAX_CONCURRENT_STREAMS: (
                server.max_concurrent_streams
            ),
        }
        if server.initial_window_size is not None:
            # Advertise a small stream-level receive window so tests can
            # deterministically exercise flow-control blocking / WINDOW_UPDATE.
            initial_values[h2.settings.SettingCodes.INITIAL_WINDOW_SIZE] = (
                server.initial_window_size
            )
        self.h2.local_settings = h2.settings.Settings(
            client=False, initial_values=initial_values
        )

        self.streams: dict[int, StreamContext] = {}
        self.stream_ids: list[int] = []
        self.thread: threading.Thread | None = None
        self.closed_event = threading.Event()
        self.close_reason: str | None = None
        self.rsts_sent: list[dict[str, int]] = []
        self.goaway_sent: dict[str, int] | None = None
        self.goaway_received: dict[str, int] | None = None
        self.window_updates_received: list[dict[str, int]] = []
        self.window_updates_sent: list[dict[str, int]] = []

    def flush_locked(self) -> None:
        """Write all pending h2 frames. Caller must hold ``self.lock``."""
        payload = self.h2.data_to_send()
        if payload:
            self.sock.sendall(payload)
            for stream_id, increment in _window_updates_in(payload):
                self.window_updates_sent.append(
                    {"stream_id": stream_id, "delta": increment}
                )
                self.server.record(
                    "window_update_sent",
                    self.id,
                    stream_id,
                    delta=increment,
                )

    def run(self) -> None:
        peer: typing.Any = None
        with contextlib.suppress(OSError):
            peer = self.sock.getpeername()
        self.server.record("connection_accepted", self.id, 0, peer=peer)
        try:
            self.sock.settimeout(0.2)
            with self.lock:
                self.h2.initiate_connection()
                self.flush_locked()

            while not self.server._stopping.is_set():
                try:
                    data = self.sock.recv(64 * 1024)
                except socket.timeout:
                    continue
                except OSError as exc:
                    self.close_reason = f"recv-os-error: {exc!r}"
                    break

                if data == b"":
                    self.close_reason = "peer closed connection (EOF)"
                    break

                try:
                    with self.lock:
                        events = self.h2.receive_data(data)
                        self._process_events_locked(events)
                        self.flush_locked()
                except h2.exceptions.H2Error as exc:
                    # The peer (or our own scripted GOAWAY state transition)
                    # left the h2 state machine unable to accept more input.
                    self.close_reason = f"h2-protocol-error: {exc!r}"
                    self.server.record(
                        "connection_protocol_error",
                        self.id,
                        0,
                        error=repr(exc),
                    )
                    break
                except OSError as exc:
                    self.close_reason = f"write-os-error: {exc!r}"
                    break
        except Exception as exc:  # pragma: no cover - defensive harness guard
            self.close_reason = f"handler-error: {exc!r}"
            self.server.record("connection_handler_error", self.id, 0, error=repr(exc))
        finally:
            self.closed_event.set()
            with contextlib.suppress(OSError):
                self.sock.close()
            self.server.record(
                "connection_closed",
                self.id,
                0,
                reason=self.close_reason,
            )

    def _process_events_locked(self, events: list[h2.events.Event]) -> None:
        for event in events:
            if isinstance(event, h2.events.RequestReceived):
                ctx = StreamContext(self, event)
                self.streams[event.stream_id] = ctx
                self.stream_ids.append(event.stream_id)
                self.server.record(
                    "request_received",
                    self.id,
                    event.stream_id,
                    method=ctx.method.decode("ascii", "replace"),
                    path=ctx.path,
                    target=ctx.target.decode("ascii", "replace"),
                )
                handler = self.server.match_route(ctx.path)
                if handler is None:
                    thread = threading.Thread(
                        target=self._run_default_404,
                        args=(ctx,),
                        name=f"h2-404-{self.id}-{event.stream_id}",
                        daemon=True,
                    )
                else:
                    thread = threading.Thread(
                        target=self._run_route,
                        args=(handler, ctx),
                        name=f"h2-stream-{self.id}-{event.stream_id}",
                        daemon=True,
                    )
                thread.start()

            elif isinstance(event, h2.events.DataReceived):
                stream_ctx = self.streams.get(event.stream_id)
                data = event.data or b""
                if stream_ctx is not None:
                    stream_ctx._feed_data(data)
                flow_length = event.flow_controlled_length or len(data)
                # Hand receive-window space back to the client so request
                # bodies larger than the initial window can flow.
                with contextlib.suppress(h2.exceptions.H2Error):
                    self.h2.acknowledge_received_data(flow_length, event.stream_id)
                self.server.record(
                    "data_received",
                    self.id,
                    event.stream_id,
                    bytes=len(data),
                    flow_controlled_length=flow_length,
                )

            elif isinstance(event, h2.events.StreamEnded):
                stream_ctx = self.streams.get(event.stream_id)
                if stream_ctx is not None:
                    stream_ctx._feed_end()
                self.server.record("stream_ended_received", self.id, event.stream_id)

            elif isinstance(event, h2.events.StreamReset):
                code = int(event.error_code or 0)
                stream_ctx = self.streams.get(event.stream_id)
                if stream_ctx is not None:
                    stream_ctx.reset_by_peer.set()
                    stream_ctx.peer_reset_error = code
                self.server.record(
                    "stream_reset_received",
                    self.id,
                    event.stream_id,
                    error_code=code,
                )

            elif isinstance(event, h2.events.WindowUpdated):
                self.window_updates_received.append(
                    {"stream_id": event.stream_id, "delta": event.delta}
                )
                self.server.record(
                    "window_update_received",
                    self.id,
                    event.stream_id,
                    delta=event.delta,
                )

            elif isinstance(event, h2.events.ConnectionTerminated):
                info: dict[str, int] = {
                    "last_stream_id": event.last_stream_id or 0,
                    "error_code": int(event.error_code or 0),
                }
                self.goaway_received = info
                self.server.record(
                    "goaway_received",
                    self.id,
                    0,
                    **info,
                )

    def _run_route(self, handler: RouteHandler, ctx: StreamContext) -> None:
        try:
            handler(ctx)
        except Exception as exc:  # pragma: no cover - reported as event
            self.server.record(
                "route_handler_error",
                self.id,
                ctx.stream_id,
                error=repr(exc),
            )

    def _run_default_404(self, ctx: StreamContext) -> None:
        ctx.send_response(
            404,
            [(b"content-type", b"text/plain")],
            body=f"no route for {ctx.path}".encode(),
        )


class H2TestServer:
    """Threaded HTTP/2 test server with observable event recording."""

    def __init__(
        self,
        host: str = "127.0.0.1",
        initial_window_size: int | None = None,
        max_concurrent_streams: int = 100,
    ) -> None:
        self.host = host
        self.initial_window_size = initial_window_size
        self.max_concurrent_streams = max_concurrent_streams
        self.port = 0
        self._listen_sock: socket.socket | None = None
        self._accept_thread: threading.Thread | None = None
        self._stopping = threading.Event()
        self._state_lock = threading.Lock()
        self._seq = 0
        self.events: list[ServerEvent] = []
        self.connections: list[H2ConnectionHandler] = []
        self.routes: list[tuple[str, RouteHandler]] = []

    # -- lifecycle --------------------------------------------------------

    @property
    def base_url(self) -> str:
        return f"http://{self.host}:{self.port}"

    def url(self, path: str = "/") -> str:
        if not path.startswith("/"):
            path = "/" + path
        return f"{self.base_url}{path}"

    def route(self, path_prefix: str) -> typing.Callable[[RouteHandler], RouteHandler]:
        """Decorator registering ``handler`` for ``path_prefix`` and below."""

        def register(handler: RouteHandler) -> RouteHandler:
            self.routes.append((path_prefix, handler))
            return handler

        return register

    def match_route(self, path: str) -> RouteHandler | None:
        for prefix, handler in self.routes:
            if path == prefix or path.startswith(prefix.rstrip("/") + "/"):
                return handler
        return None

    def start(self) -> "H2TestServer":
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind((self.host, 0))
        sock.listen(16)
        # Bounded accept so the background thread observes stop() promptly
        # instead of blocking indefinitely in accept().
        sock.settimeout(0.2)
        self._listen_sock = sock
        self.port = sock.getsockname()[1]
        self._stopping.clear()
        self._accept_thread = threading.Thread(
            target=self._accept_loop, name="h2-test-accept", daemon=True
        )
        self._accept_thread.start()
        # Wait for the accept loop to be running.
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            if self._accept_thread.is_alive():
                break
            time.sleep(0.005)
        return self

    def stop(self) -> None:
        self._stopping.set()
        if self._listen_sock is not None:
            with contextlib.suppress(OSError):
                self._listen_sock.close()
        if self._accept_thread is not None:
            self._accept_thread.join(timeout=1.0)
        for conn in list(self.connections):
            with contextlib.suppress(OSError):
                conn.sock.close()
        for conn in list(self.connections):
            if conn.thread is not None:
                conn.thread.join(timeout=1.0)

    def __enter__(self) -> "H2TestServer":
        return self.start()

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        self.stop()

    # -- observability ----------------------------------------------------

    def record(
        self,
        kind: str,
        conn_id: int,
        stream_id: int | None = None,
        **details: typing.Any,
    ) -> ServerEvent:
        with self._state_lock:
            self._seq += 1
            event = ServerEvent(
                seq=self._seq,
                kind=kind,
                conn_id=conn_id,
                stream_id=stream_id,
                details=details,
            )
            self.events.append(event)
            return event

    def snapshot_events(self, kind: str | None = None) -> list[ServerEvent]:
        with self._state_lock:
            if kind is None:
                return list(self.events)
            return [event for event in self.events if event.kind == kind]

    def wait_for(
        self,
        predicate: typing.Callable[[], bool],
        timeout: float = 5.0,
        message: str | None = None,
    ) -> None:
        """Blocking poll intended for synchronous tests/setup code."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if predicate():
                return
            time.sleep(0.01)
        raise AssertionError(
            message or f"condition {predicate.__name__!r} not met within {timeout}s"
        )

    def connection(self, conn_id: int) -> H2ConnectionHandler:
        for conn in self.connections:
            if conn.id == conn_id:
                return conn
        raise KeyError(f"no connection with id {conn_id}")

    # -- accept loop ------------------------------------------------------

    def _accept_loop(self) -> None:
        assert self._listen_sock is not None
        while not self._stopping.is_set():
            try:
                sock, _peer = self._listen_sock.accept()
            except socket.timeout:
                continue
            except OSError:
                return
            with contextlib.suppress(OSError):
                sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            with self._state_lock:
                conn_id = len(self.connections) + 1
                handler = H2ConnectionHandler(self, conn_id, sock)
                self.connections.append(handler)
            thread = threading.Thread(
                target=handler.run, name=f"h2-test-conn-{conn_id}", daemon=True
            )
            handler.thread = thread
            thread.start()
