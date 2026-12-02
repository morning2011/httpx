"""
Regression coverage for HTTP/2 multiplexed stream reset, response
cancellation and connection-level GOAWAY lifecycle.

The tests drive a real ``h2`` server over TCP (see
:mod:`tests.transports.h2_server`) through the public ``httpx`` client API
with ``HTTPTransport(http1=False, http2=True)``, i.e. the same
``httpcore``/``h2`` stack used when ``httpx.Client(http2=True)`` negotiates
HTTP/2.

The headline scenario combines all three failure modes on a single
multiplexed connection:

* one stream is reset by the server with RST_STREAM;
* one streaming response is cancelled by the client mid-body;
* the server then sends a connection-level GOAWAY;

while healthy streams carry full, byte-exact bodies.  Observable outcomes are
asserted (status codes, delivered bytes, HTTP version, the server-observed
connection identity per response, accepted-connection count and recorded
protocol frames) -- never internal call counts -- and the post-GOAWAY
request is asserted to be served by a fresh connection that the pool then
reuses.
"""

from __future__ import annotations

import contextlib
import threading
import time
import typing
from concurrent.futures import ThreadPoolExecutor

import pytest

pytest.importorskip("h2")

import anyio  # noqa: E402
import h2.errors  # noqa: E402

import httpx  # noqa: E402
from tests.transports.h2_server import H2TestServer, StreamContext  # noqa: E402

# Generous but bounded timeouts: the scripted server synchronises streams with
# threading events, and the suite runs under both asyncio and Trio.
CLIENT_TIMEOUT = httpx.Timeout(30.0)


def _make_async_client() -> httpx.AsyncClient:
    transport = httpx.AsyncHTTPTransport(http1=False, http2=True)
    return httpx.AsyncClient(transport=transport, timeout=CLIENT_TIMEOUT)


def _make_sync_client() -> httpx.Client:
    transport = httpx.HTTPTransport(http1=False, http2=True)
    return httpx.Client(transport=transport, timeout=CLIENT_TIMEOUT)


async def _wait_async(
    predicate: typing.Callable[[], bool],
    timeout: float = 10.0,
    message: str | None = None,
) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        await anyio.sleep(0.02)
    raise AssertionError(message or "expected condition was not reached")


async def _capture_get(
    client: httpx.AsyncClient,
    url: str,
    outcomes: dict[str, dict[str, typing.Any]],
    key: str,
) -> None:
    """Run a GET and record its observable result or the raised error."""
    try:
        response = await client.get(url)
    except Exception as exc:  # noqa: BLE001 - recorded for assertion
        outcomes[key] = {"error": exc}
        return
    outcomes[key] = {
        "status": response.status_code,
        "content": response.content,
        "http_version": response.extensions.get("http_version"),
        "stream_id": response.extensions.get("stream_id"),
        "conn_id": response.headers.get("x-test-h2-conn"),
    }


class _ArrivalGate:
    """Counts handler arrivals and releases waiters once ``count`` arrive."""

    def __init__(self, count: int) -> None:
        self._count = count
        self._lock = threading.Lock()
        self._arrived = 0
        self.all_arrived = threading.Event()

    def arrive(self) -> None:
        with self._lock:
            self._arrived += 1
            if self._arrived >= self._count:
                self.all_arrived.set()

    def wait_all(self, timeout: float = 10.0) -> bool:
        return self.all_arrived.wait(timeout)


class _CombinedBarriers:
    """Threading barriers coordinating the scripted combined scenario.

    The RST/GOAWAY injection is released by the test coroutine only after the
    healthy streams have been observed to complete on the client and the
    cancelled stream has been closed.  This makes the regression scenario
    deterministic despite httpcore's conservative GOAWAY handling.
    """

    def __init__(self) -> None:
        self.cancel_chunk_sent = threading.Event()
        self.cancel_release = threading.Event()
        self.rst_release = threading.Event()
        self.rst_sent = threading.Event()
        self.goaway_sent = threading.Event()


# ---------------------------------------------------------------------------
# Success path: multiplexed streams, byte-exact bodies and flow control
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_multiplexed_success_streams_share_one_connection() -> None:
    specs = {"a": 200_000, "b": 131_072, "c": 65_537, "d": 1000}
    bodies = {
        name: bytes((ord(name) * 7 + offset) % 256 for offset in range(size))
        for name, size in specs.items()
    }

    with H2TestServer() as server:

        @server.route("/h2/success")
        def success_handler(ctx: StreamContext) -> None:
            body = bodies[ctx.query.get("name", "a")]
            ctx.send_headers(200, [(b"content-type", b"application/octet-stream")])
            for offset in range(0, len(body), 16_384):
                ctx.send_data(body[offset : offset + 16_384])
            ctx.end_stream()

        outcomes: dict[str, dict[str, typing.Any]] = {}
        async with _make_async_client() as client:
            async with anyio.create_task_group() as task_group:
                for name in bodies:
                    task_group.start_soon(
                        _capture_get,
                        client,
                        server.url(f"/h2/success?name={name}"),
                        outcomes,
                        name,
                    )

        for name, body in bodies.items():
            result = outcomes[name]
            assert "error" not in result, result.get("error")
            assert result["status"] == 200
            assert result["content"] == body
            assert result["http_version"] == b"HTTP/2"
            # Every stream was multiplexed over the single accepted connection.
            assert result["conn_id"] == "1"

            # The client advertises a large receive window per stream; the
            # server records those WINDOW_UPDATE frames as observable state.
            stream_id = result["stream_id"]
            stream_updates = [
                event
                for event in server.snapshot_events("window_update_received")
                if event.stream_id == stream_id
            ]
            assert any(event.details["delta"] == 2**24 for event in stream_updates)

        assert len(server.connections) == 1
        request_events = server.snapshot_events("request_received")
        assert len(request_events) == len(bodies)
        assert len({event.stream_id for event in request_events}) == len(bodies)


# ---------------------------------------------------------------------------
# Boundary path 1: a single-stream RST must isolate the fault
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_single_stream_rst_fails_only_reset_stream() -> None:
    gate = _ArrivalGate(2)
    healthy_body = b"healthy-stream-body-" * 4096

    with H2TestServer() as server:

        @server.route("/h2/rst-isolated/rst")
        def rst_handler(ctx: StreamContext) -> None:
            ctx.send_headers(200, [(b"content-type", b"text/plain")])
            ctx.send_data(b"partial-before-reset")
            assert gate.wait_all(10)
            ctx.reset_stream(h2.errors.ErrorCodes.INTERNAL_ERROR)

        @server.route("/h2/rst-isolated/ok")
        def ok_handler(ctx: StreamContext) -> None:
            gate.arrive()
            ctx.send_response(
                200,
                [(b"content-type", b"application/octet-stream")],
                body=healthy_body,
            )

        outcomes: dict[str, dict[str, typing.Any]] = {}
        async with _make_async_client() as client:
            async with anyio.create_task_group() as task_group:
                task_group.start_soon(
                    _capture_get,
                    client,
                    server.url("/h2/rst-isolated/rst"),
                    outcomes,
                    "rst",
                )
                task_group.start_soon(
                    _capture_get,
                    client,
                    server.url("/h2/rst-isolated/ok"),
                    outcomes,
                    "ok-a",
                )
                task_group.start_soon(
                    _capture_get,
                    client,
                    server.url("/h2/rst-isolated/ok"),
                    outcomes,
                    "ok-b",
                )

            rst_result = outcomes["rst"]
            assert "error" in rst_result
            assert isinstance(rst_result["error"], httpx.RemoteProtocolError)
            assert "StreamReset" in str(rst_result["error"])

            for key in ("ok-a", "ok-b"):
                result = outcomes[key]
                assert "error" not in result, result.get("error")
                assert result["status"] == 200
                assert result["content"] == healthy_body
                assert result["http_version"] == b"HTTP/2"
                assert result["conn_id"] == "1"

            # The RST did not invalidate the connection: a further request is
            # served on the same pooled connection.
            follow_up = await client.get(server.url("/h2/rst-isolated/ok"))
            assert follow_up.status_code == 200
            assert follow_up.content == healthy_body
            assert follow_up.headers["x-test-h2-conn"] == "1"

            # While the client is still open the RST must not have torn down
            # the multiplexed connection.
            assert not server.connection(1).closed_event.is_set()

        rst_events = server.snapshot_events("stream_reset_sent")
        assert len(rst_events) == 1
        assert rst_events[0].conn_id == 1
        assert rst_events[0].details["error_code"] == int(
            h2.errors.ErrorCodes.INTERNAL_ERROR
        )


# ---------------------------------------------------------------------------
# Boundary path 2: cancelling a streaming response leaves the connection sane
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_response_cancellation_mid_body_keeps_connection_usable() -> None:
    first_chunk = b"cancel-first-chunk-0123456789"
    release = threading.Event()

    with H2TestServer() as server:

        @server.route("/h2/cancel/slow")
        def slow_handler(ctx: StreamContext) -> None:
            ctx.send_headers(200, [(b"content-type", b"application/octet-stream")])
            ctx.send_data(first_chunk)
            # Keep the stream open until the client has cancelled/closed it.
            release.wait(10)

        @server.route("/h2/cancel/ok")
        def ok_handler(ctx: StreamContext) -> None:
            ctx.send_response(200, [(b"content-type", b"text/plain")], b"still-here")

        async with _make_async_client() as client:
            async with client.stream("GET", server.url("/h2/cancel/slow")) as response:
                assert response.status_code == 200
                conn_id = response.headers["x-test-h2-conn"]
                chunks: list[bytes] = []
                async for chunk in response.aiter_bytes():
                    chunks.append(chunk)
                    break  # cancel after the first body chunk
            # Exiting the stream context closes the response (cancellation).
            assert chunks == [first_chunk]
            release.set()

            for _ in range(2):
                ok = await client.get(server.url("/h2/cancel/ok"))
                assert ok.status_code == 200
                assert ok.content == b"still-here"
                assert ok.headers["x-test-h2-conn"] == conn_id == "1"

            # The cancelled stream did not tear down or retire the connection.
            assert not server.connection(1).closed_event.is_set()
            assert server.connection(1).goaway_sent is None


@pytest.mark.anyio
async def test_task_cancellation_during_stream_closes_response_cleanly() -> None:
    first_chunk = anyio.Event()
    release = threading.Event()

    with H2TestServer() as server:

        @server.route("/h2/cancel-task/slow")
        def slow_handler(ctx: StreamContext) -> None:
            ctx.send_headers(200)
            ctx.send_data(b"chunk-zero")
            for index in range(20):
                if release.wait(0.2):
                    break
                with contextlib.suppress(OSError):
                    ctx.send_data(f"chunk-{index:02d}".encode())

        @server.route("/h2/cancel-task/ok")
        def ok_handler(ctx: StreamContext) -> None:
            ctx.send_response(200, body=b"after-task-cancel")

        async with _make_async_client() as client:
            received: list[bytes] = []

            async def reader() -> None:
                async with client.stream(
                    "GET", server.url("/h2/cancel-task/slow")
                ) as response:
                    async for chunk in response.aiter_bytes():
                        received.append(chunk)
                        first_chunk.set()
                        await anyio.sleep_forever()

            with anyio.CancelScope() as cancel_scope:
                async with anyio.create_task_group() as task_group:
                    task_group.start_soon(reader)
                    await first_chunk.wait()
                    await anyio.sleep(0.05)
                    cancel_scope.cancel()

            release.set()
            assert received == [b"chunk-zero"]

            # The cancelled stream did not poison the multiplexed connection.
            ok = await client.get(server.url("/h2/cancel-task/ok"))
            assert ok.status_code == 200
            assert ok.content == b"after-task-cancel"
            assert ok.headers["x-test-h2-conn"] == "1"


# ---------------------------------------------------------------------------
# Boundary path 3: connection-level GOAWAY retires the connection from the pool
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_goaway_retires_connection_and_pool_opens_fresh_one() -> None:
    with H2TestServer() as server:

        @server.route("/h2/goaway/bye")
        def bye_handler(ctx: StreamContext) -> None:
            ctx.send_response(200, [(b"content-type", b"text/plain")], b"going-away")
            ctx.send_goaway()

        @server.route("/h2/goaway/ok")
        def ok_handler(ctx: StreamContext) -> None:
            ctx.send_response(
                200, [(b"content-type", b"text/plain")], b"fresh-connection"
            )

        async with _make_async_client() as client:
            goodbye = await client.get(server.url("/h2/goaway/bye"))
            assert goodbye.status_code == 200
            assert goodbye.content == b"going-away"
            old_conn_id = goodbye.headers["x-test-h2-conn"]
            assert old_conn_id == "1"

            follow_up = await client.get(server.url("/h2/goaway/ok"))
            assert follow_up.status_code == 200
            assert follow_up.content == b"fresh-connection"
            assert follow_up.extensions["http_version"] == b"HTTP/2"
            new_conn_id = follow_up.headers["x-test-h2-conn"]
            # The dead GOAWAY connection is never reused for the new request.
            assert new_conn_id != old_conn_id
            assert new_conn_id == "2"

            # The replacement connection is pooled and reused.
            again = await client.get(server.url("/h2/goaway/ok"))
            assert again.headers["x-test-h2-conn"] == new_conn_id

        await _wait_async(
            lambda: server.connection(1).closed_event.is_set(),
            message="GOAWAY connection was not closed server-side",
        )
        assert len(server.connections) == 2
        assert server.connection(1).goaway_sent == {
            "last_stream_id": 1,
            "error_code": 0,
        }


# ---------------------------------------------------------------------------
# Headline combination: RST + GOAWAY + client cancellation together
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_combined_rst_goaway_cancel_others_complete_and_pool_reconnects() -> None:
    body_a = b"A" * (128 * 1024)
    body_b = bytes((index * 3 + 1) % 256 for index in range(64 * 1024 + 17))
    barriers = _CombinedBarriers()

    with H2TestServer() as server:

        @server.route("/h2/combined/healthy")
        def healthy_handler(ctx: StreamContext) -> None:
            name = ctx.query.get("name", "a")
            body = body_a if name == "a" else body_b
            ctx.send_headers(200, [(b"content-type", b"application/octet-stream")])
            for offset in range(0, len(body), 16_384):
                ctx.send_data(body[offset : offset + 16_384])
            ctx.end_stream()

        @server.route("/h2/combined/rst")
        def rst_handler(ctx: StreamContext) -> None:
            ctx.send_headers(200, [(b"content-type", b"text/plain")])
            ctx.send_data(b"partial-reset-body")
            # Wait for the test to confirm the healthy/cancelled streams have
            # settled client-side before injecting the connection faults.
            assert barriers.rst_release.wait(10)

            ctx.reset_stream(h2.errors.ErrorCodes.INTERNAL_ERROR)
            barriers.rst_sent.set()
            ctx.send_goaway()
            barriers.goaway_sent.set()

        @server.route("/h2/combined/cancel")
        def cancel_handler(ctx: StreamContext) -> None:
            ctx.send_headers(200, [(b"content-type", b"application/octet-stream")])
            ctx.send_data(b"cancel-first-chunk")
            barriers.cancel_chunk_sent.set()
            barriers.cancel_release.wait(10)

        @server.route("/h2/combined/after")
        def after_handler(ctx: StreamContext) -> None:
            ctx.send_response(
                200, [(b"content-type", b"text/plain")], b"replacement-ok"
            )

        async def cancel_reader() -> None:
            try:
                async with client.stream(
                    "GET", server.url("/h2/combined/cancel")
                ) as response:
                    outcomes["cancel"] = {
                        "status": response.status_code,
                        "conn_id": response.headers.get("x-test-h2-conn"),
                    }
                    async for chunk in response.aiter_bytes():
                        outcomes["cancel"]["chunk"] = chunk
                        break
            except Exception as exc:  # noqa: BLE001 - recorded for assertion
                outcomes["cancel"] = {"error": exc}
            finally:
                barriers.cancel_release.set()

        outcomes: dict[str, dict[str, typing.Any]] = {}
        async with _make_async_client() as client:
            async with anyio.create_task_group() as task_group:
                task_group.start_soon(
                    _capture_get,
                    client,
                    server.url("/h2/combined/rst"),
                    outcomes,
                    "rst",
                )
                task_group.start_soon(cancel_reader)
                task_group.start_soon(
                    _capture_get,
                    client,
                    server.url("/h2/combined/healthy?name=a"),
                    outcomes,
                    "healthy_a",
                )
                task_group.start_soon(
                    _capture_get,
                    client,
                    server.url("/h2/combined/healthy?name=b"),
                    outcomes,
                    "healthy_b",
                )

                # All four streams are multiplexed on connection 1.  Wait for
                # the unaffected healthy streams to finish byte-exact on the
                # client and for the cancelled stream to be fully closed.
                await _wait_async(
                    lambda: (
                        outcomes.get("healthy_a", {}).get("status") == 200
                        and outcomes.get("healthy_b", {}).get("status") == 200
                    ),
                    message="healthy streams did not complete before fault injection",
                )
                await _wait_async(barriers.cancel_release.is_set)

                # Now inject the combined faults: a single-stream RST followed
                # by a connection-level GOAWAY on the same connection.
                barriers.rst_release.set()
                await _wait_async(
                    lambda: "error" in outcomes.get("rst", {}),
                    message="reset stream did not surface the RST error",
                )

            # The task group has drained; the server emitted both fault frames.
            await _wait_async(barriers.goaway_sent.is_set)
            assert barriers.rst_sent.is_set()

            # -- Observable outcome 1: the reset stream fails loudly --------
            rst_result = outcomes["rst"]
            assert "error" in rst_result
            assert isinstance(rst_result["error"], httpx.RemoteProtocolError)
            assert "StreamReset" in str(rst_result["error"])

            # -- Observable outcome 2: the cancelled stream read one chunk --
            cancel_result = outcomes["cancel"]
            assert "error" not in cancel_result, cancel_result.get("error")
            assert cancel_result["status"] == 200
            assert cancel_result["chunk"] == b"cancel-first-chunk"
            assert cancel_result["conn_id"] == "1"

            # -- Observable outcome 3: unrelated streams complete byte-exact
            for key, expected in (("healthy_a", body_a), ("healthy_b", body_b)):
                result = outcomes[key]
                assert "error" not in result, result.get("error")
                assert result["status"] == 200
                assert result["content"] == expected
                assert result["http_version"] == b"HTTP/2"
                assert result["conn_id"] == "1"

            # All four requests were multiplexed over the single connection.
            request_events = server.snapshot_events("request_received")
            assert len(request_events) == 4
            assert {event.stream_id for event in request_events} == {1, 3, 5, 7}
            assert all(event.conn_id == 1 for event in request_events)

            # -- Observable outcome 4: the pool never reuses the dead conn --
            after = await client.get(server.url("/h2/combined/after"))
            assert after.status_code == 200
            assert after.content == b"replacement-ok"
            assert after.extensions["http_version"] == b"HTTP/2"
            replacement_conn = after.headers["x-test-h2-conn"]
            assert replacement_conn == "2"

            # The fresh connection is itself pooled for a later request.
            after_again = await client.get(server.url("/h2/combined/after"))
            assert after_again.headers["x-test-h2-conn"] == replacement_conn

        # The original multiplexed connection carried the RST and GOAWAY and
        # was torn down; exactly one replacement connection was accepted.
        await _wait_async(
            lambda: server.connection(1).closed_event.is_set(),
            message="the GOAWAY connection was not closed",
        )
        assert len(server.connections) == 2
        rst_events = server.snapshot_events("stream_reset_sent")
        assert any(
            event.conn_id == 1
            and event.details["error_code"] == int(h2.errors.ErrorCodes.INTERNAL_ERROR)
            for event in rst_events
        )
        goaway_sent = server.connection(1).goaway_sent
        assert goaway_sent is not None
        assert goaway_sent["error_code"] == 0


# ---------------------------------------------------------------------------
# Flow-control boundary: a small advertised window forces WINDOW_UPDATE waits
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_request_body_flow_control_window_blocks_and_reopens() -> None:
    body = bytes((index * 11) % 256 for index in range(200_000))

    # The server advertises a 4096-byte stream receive window, so the client
    # can only send a few frames before httpcore waits for WINDOW_UPDATE.
    with H2TestServer(initial_window_size=4096) as server:

        @server.route("/h2/flow/warmup")
        def warmup_handler(ctx: StreamContext) -> None:
            # A tiny request whose exchange makes the client read and apply
            # the server's SETTINGS (including the small initial window) on
            # the pooled connection before the large upload.
            ctx.send_response(200, body=b"warmup-ok")

        @server.route("/h2/flow/echo")
        def echo_handler(ctx: StreamContext) -> None:
            received = ctx.read_request_body(timeout=15.0)
            server.record(
                "echo_body_complete",
                ctx.conn_id,
                ctx.stream_id,
                bytes=len(received),
                exact=received == body,
            )
            ctx.send_response(
                200,
                [(b"content-type", b"application/octet-stream")],
                body=received,
            )

        async with _make_async_client() as client:
            warmup = await client.get(server.url("/h2/flow/warmup"))
            assert warmup.status_code == 200
            assert warmup.content == b"warmup-ok"

            response = await client.post(server.url("/h2/flow/echo"), content=body)

        assert response.status_code == 200
        assert response.content == body
        assert response.extensions["http_version"] == b"HTTP/2"

        data_events = server.snapshot_events("data_received")
        assert sum(event.details["bytes"] for event in data_events) == len(body)
        completed = server.snapshot_events("echo_body_complete")
        assert len(completed) == 1
        assert completed[0].details["bytes"] == len(body)
        assert completed[0].details["exact"] is True

        # The server emitted multiple stream WINDOW_UPDATE frames reopening
        # the 4096-byte window; without them the request could not complete.
        sent_updates = [
            event
            for event in server.snapshot_events("window_update_sent")
            if event.stream_id != 0 and event.details["delta"] > 0
        ]
        assert len(sent_updates) >= 10


# ---------------------------------------------------------------------------
# Sync client coverage: threaded multiplexing with RST + GOAWAY reconnect
# ---------------------------------------------------------------------------


def test_sync_rst_and_goaway_multiplex_lifecycle() -> None:
    gate = _ArrivalGate(3)
    healthy_body = b"sync-healthy-body-" * 1024

    with H2TestServer() as server:

        @server.route("/h2/sync/ok")
        def ok_handler(ctx: StreamContext) -> None:
            gate.arrive()
            assert gate.wait_all(10)
            ctx.send_response(
                200,
                [(b"content-type", b"application/octet-stream")],
                body=healthy_body,
            )

        @server.route("/h2/sync/rst")
        def rst_handler(ctx: StreamContext) -> None:
            assert gate.wait_all(10)
            ctx.reset_stream(h2.errors.ErrorCodes.CANCEL)

        @server.route("/h2/sync/goaway")
        def goaway_handler(ctx: StreamContext) -> None:
            ctx.send_response(200, [(b"content-type", b"text/plain")], b"sync-goaway")
            ctx.send_goaway()

        @server.route("/h2/sync/after")
        def after_handler(ctx: StreamContext) -> None:
            ctx.send_response(200, [(b"content-type", b"text/plain")], b"sync-after")

        with _make_sync_client() as client:
            with ThreadPoolExecutor(max_workers=4) as executor:
                rst_future = executor.submit(client.get, server.url("/h2/sync/rst"))
                ok_futures = [
                    executor.submit(client.get, server.url("/h2/sync/ok"))
                    for _ in range(3)
                ]

                with pytest.raises(httpx.RemoteProtocolError) as exc_info:
                    rst_future.result(timeout=20)
                assert "StreamReset" in str(exc_info.value)

                ok_responses = [future.result(timeout=20) for future in ok_futures]

            for response in ok_responses:
                assert response.status_code == 200
                assert response.content == healthy_body
                assert response.extensions["http_version"] == b"HTTP/2"
                assert response.headers["x-test-h2-conn"] == "1"

            goodbye = client.get(server.url("/h2/sync/goaway"))
            assert goodbye.content == b"sync-goaway"

            after = client.get(server.url("/h2/sync/after"))
            assert after.status_code == 200
            assert after.content == b"sync-after"
            assert after.extensions["http_version"] == b"HTTP/2"
            assert after.headers["x-test-h2-conn"] == "2"

            after_again = client.get(server.url("/h2/sync/after"))
            assert after_again.headers["x-test-h2-conn"] == "2"

        server.wait_for(
            lambda: server.connection(1).closed_event.is_set(),
            timeout=10,
            message="sync GOAWAY connection was not closed",
        )
        assert len(server.connections) == 2
        assert any(
            event.conn_id == 1
            and event.kind == "stream_reset_sent"
            and event.details["error_code"] == int(h2.errors.ErrorCodes.CANCEL)
            for event in server.snapshot_events()
        )
        assert server.connection(1).goaway_sent is not None
