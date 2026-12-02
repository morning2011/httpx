#!/usr/bin/env python3
"""
Boundary observation probe for:
  - httpx.ASGITransport  (httpx/_transports/asgi.py)
  - httpx.WSGITransport  (httpx/_transports/wsgi.py)
  - real network transport (httpx/_transports/default.py -> httpcore -> TCP),
    with a real uvicorn ASGI server and a real wsgiref WSGI server.

It prints an observable transcript for every boundary experiment and exits
non-zero if any CHECK fails.  Designed for the technical analysis in
analysis.md ("本地 ASGI/WSGI 传输的断开与后台任务").

Run with the project virtualenv:
    venv-analysis/bin/python analysis/probe_lifecycle.py
"""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import sys
import threading
import time
import traceback
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import httpx  # noqa: E402
from httpx._types import AsyncByteStream  # noqa: E402

RESULTS: list[tuple[bool, str, str]] = []


def check(label: str, ok: bool, detail: str = "") -> bool:
    RESULTS.append((bool(ok), label, detail))
    print(
        f"[CHECK {'PASS' if ok else 'FAIL'}] {label}"
        + (f" | {detail}" if detail else "")
    )
    return bool(ok)


def stream_chain(response: httpx.Response) -> list[str]:
    """Walk the private stream wrappers from Response.stream down to httpcore."""
    chain: list[str] = []
    cur: Any = response.stream
    seen: set[int] = set()
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        chain.append(type(cur).__name__)
        cur = getattr(cur, "_stream", None) or getattr(cur, "_httpcore_stream", None)
    return chain


class Timeline:
    def __init__(self, name: str) -> None:
        self.name = name
        self.t0 = time.monotonic()

    def mark(self, msg: str) -> None:
        dt = time.monotonic() - self.t0
        print(f"[{self.name}] +{dt:7.3f}s | {msg}")


def versions() -> None:
    from importlib.metadata import version

    print("=" * 78)
    print("ENVIRONMENT")
    print("=" * 78)
    print(f"python      : {sys.version.split()[0]} ({sys.executable})")
    print(f"httpx       : {httpx.__version__} @ {httpx.__file__}")
    for pkg in ("httpcore", "anyio", "sniffio", "h11", "uvicorn", "starlette", "trio"):
        try:
            print(f"{pkg:<12}: {version(pkg)}")
        except Exception:
            print(f"{pkg:<12}: not installed")
    print(
        f"wsgiref     : stdlib @ {inspect.getfile(__import__('wsgiref.handlers', fromlist=['x']))}"
    )
    print()


# ---------------------------------------------------------------------------
# Real network harnesses (servers run in daemon threads, own event loops)
# ---------------------------------------------------------------------------


class UvicornHarness:
    def __init__(self, app: Any) -> None:
        from uvicorn import Config, Server

        config = Config(
            app=app,
            lifespan="off",
            loop="asyncio",
            port=0,
            log_level="error",
            access_log=False,
        )
        self.server = Server(config=config)
        self.server.install_signal_handlers = lambda: None  # type: ignore[method-assign]
        self.thread = threading.Thread(
            target=self.server.run, name="uvicorn-probe", daemon=True
        )
        self.base = ""

    def start(self) -> None:
        self.thread.start()
        for _ in range(500):
            if self.server.started:
                break
            time.sleep(0.02)
        else:  # pragma: no cover
            raise RuntimeError("uvicorn failed to start")
        sock = self.server.servers[0].sockets[0]
        self.base = f"http://127.0.0.1:{sock.getsockname()[1]}"
        print(f"[harness] uvicorn listening on {self.base}")

    def stop(self) -> None:
        self.server.should_exit = True
        self.thread.join(timeout=5)


class WsgiServerHarness:
    def __init__(self, app: Any) -> None:
        import socket
        from socketserver import ThreadingMixIn
        from wsgiref.simple_server import WSGIRequestHandler, WSGIServer, make_server

        class QuietHandler(WSGIRequestHandler):
            def log_message(self, fmt: str, *args: Any) -> None:  # silence access logs
                pass

        class ThreadingWSGIServer(ThreadingMixIn, WSGIServer):
            daemon_threads = True

        self.httpd = make_server(
            "127.0.0.1",
            0,
            app,
            server_class=ThreadingWSGIServer,
            handler_class=QuietHandler,
        )
        # Tiny send buffer inherited by accepted sockets so a post-close large
        # write deterministically surfaces EPIPE/BrokenPipe on the server side.
        self.httpd.socket.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 4096)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(
            target=self.httpd.serve_forever,
            kwargs={"poll_interval": 0.02},
            name="wsgiref-probe",
            daemon=True,
        )
        self.base = f"http://127.0.0.1:{self.port}"

    def start(self) -> None:
        self.thread.start()
        print(f"[harness] wsgiref listening on {self.base}")

    def stop(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=5)


class NetState:
    """Thread-safe observation state shared with the uvicorn worker loop."""

    def __init__(self, tag: str) -> None:
        self.tag = tag
        self.t0 = time.monotonic()
        self.lock = threading.Lock()
        self.events: list[tuple[float, str]] = []
        self.first_chunk = threading.Event()
        self.disconnect_seen = threading.Event()
        self.cleanup_done = threading.Event()
        self.bg_done = threading.Event()
        self.proceed = threading.Event()
        self.last_recv: str | None = None
        self.normal_exhausted = False

    def mark(self, msg: str) -> None:
        with self.lock:
            self.events.append((time.monotonic() - self.t0, msg))
        print(f"[NET-SRV/{self.tag}] +{time.monotonic() - self.t0:7.3f}s | {msg}")

    def dump(self) -> None:
        print(f"[NET-SRV/{self.tag}] server-side timeline ({len(self.events)} events):")
        with self.lock:
            for dt, msg in self.events:
                print(f"    +{dt:7.3f}s | {msg}")


NS: NetState | None = None
WST: NetState | None = None


async def net_asgi_app(scope: dict, receive: Any, send: Any) -> None:
    """Real ASGI app served by uvicorn over a real TCP socket."""
    st = NS
    assert st is not None
    path = scope["path"]

    if path == "/disconnect-watch":
        await send(
            {
                "type": "http.response.start",
                "status": 200,
                "headers": [
                    (b"content-type", b"text/plain"),
                    (b"transfer-encoding", b"chunked"),
                ],
            }
        )
        await send(
            {"type": "http.response.body", "body": b"chunk0\n", "more_body": True}
        )
        st.first_chunk.set()
        st.mark("sent first body chunk with more_body=True (response still open)")
        while True:
            msg = await receive()
            st.last_recv = msg["type"]
            st.mark(f"receive() -> {msg['type']}")
            if msg["type"] == "http.disconnect":
                st.disconnect_seen.set()
                try:
                    await asyncio.sleep(0.10)  # simulated graceful cleanup
                    st.mark("disconnect cleanup work finished")
                finally:
                    st.cleanup_done.set()
                return

    if path == "/background":
        await send(
            {
                "type": "http.response.start",
                "status": 200,
                "headers": [
                    (b"content-type", b"text/plain"),
                    (b"content-length", b"2"),
                ],
            }
        )
        await send({"type": "http.response.body", "body": b"ok", "more_body": False})
        st.mark(
            "final http.response.body handed to uvicorn send() (writes EndOfMessage)"
        )
        await asyncio.sleep(0.50)  # server-side background work, NOT awaited by client
        st.mark("server background work finished")
        st.bg_done.set()

    if path == "/slow-stream":
        try:
            await send(
                {
                    "type": "http.response.start",
                    "status": 200,
                    "headers": [
                        (b"content-type", b"text/plain"),
                        (b"transfer-encoding", b"chunked"),
                    ],
                }
            )
            for i in range(8):
                await send(
                    {
                        "type": "http.response.body",
                        "body": f"c{i}\n".encode(),
                        "more_body": True,
                    }
                )
                st.mark(f"sent chunk {i}")
                await asyncio.sleep(0.20)
        finally:
            st.mark("slow-stream app finally block")


def wsgi_net_app(environ: dict, start_response: Any) -> Any:
    """Real WSGI app served by wsgiref over a real TCP socket."""
    st = WST
    assert st is not None
    path = environ["PATH_INFO"]

    if path == "/stream-close":
        start_response("200 OK", [("Content-Type", "text/plain")])

        def generator() -> Any:
            try:
                st.mark("wsgi generator: first next() -> yield b'chunk0'")
                yield b"chunk0"
                st.mark("wsgi generator: resumed after chunk0; parking on proceed gate")
                # Park inside next() (server worker) until the client has closed
                # and the probe releases us, so the next write hits a dead socket.
                st.proceed.wait(timeout=5.0)
                st.mark("proceed released; yielding a large second chunk")
                yield b"x" * (512 * 1024)
                st.normal_exhausted = True
                st.mark("wsgi generator: reached normal end")
            except BaseException as exc:  # noqa: BLE001
                st.last_recv = type(exc).__name__
                st.mark(f"wsgi generator received {type(exc).__name__} at yield point")
                raise
            finally:
                st.cleanup_done.set()
                st.mark("wsgi generator finally/close executed")

        return generator()

    if path == "/bg-thread":
        start_response(
            "200 OK",
            [("Content-Type", "text/plain"), ("Content-Length", "4")],
        )

        def background_thread() -> None:
            st.first_chunk.set()
            st.mark("wsgi background thread START")
            time.sleep(0.50)
            st.bg_done.set()
            st.mark("wsgi background thread END")

        threading.Thread(target=background_thread, daemon=True).start()
        return [b"done"]

    start_response("404 Not Found", [("Content-Type", "text/plain")])
    return [b"not found"]


# ---------------------------------------------------------------------------
# ASGI LOCAL transport experiments
# ---------------------------------------------------------------------------


async def asgi_a1_buffer_and_order() -> None:
    print("\n" + "=" * 78)
    print("ASGI-LOCAL A1: whole app (incl. post-send background) runs inside")
    print("handle_async_request; response is fully buffered before Response is built")
    print("=" * 78)
    tl = Timeline("A1")
    state: dict[str, float | None] = {"bg_end": None}

    async def app(scope: dict, receive: Any, send: Any) -> None:
        tl.mark("app entered")
        await send(
            {
                "type": "http.response.start",
                "status": 200,
                "headers": [(b"content-type", b"text/plain")],
            }
        )
        tl.mark("send(response.start) returned")
        await send(
            {"type": "http.response.body", "body": b"chunk1-", "more_body": True}
        )
        tl.mark("send(body chunk1, more_body=True) returned")
        await send(
            {"type": "http.response.body", "body": b"chunk2", "more_body": False}
        )
        tl.mark("send(final body, more_body=False) returned -> response_complete.set()")
        tl.mark("background work START (awaited inside the app coroutine)")
        await asyncio.sleep(0.20)
        state["bg_end"] = time.monotonic()
        tl.mark("background work END; app about to return")

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(
        transport=transport, base_url="http://testserver"
    ) as client:
        t0 = time.monotonic()
        r = await client.get("/")
        get_dt = time.monotonic() - t0
        tl.mark(
            f"client.get returned after {get_dt:.3f}s; content={r.content!r}; closed={r.is_closed}"
        )

        check(
            "A1 body is the joined buffered parts",
            r.content == b"chunk1-chunk2",
            repr(r.content),
        )
        check(
            "A1 client.get waits for in-app background (>=0.20s)",
            get_dt >= 0.18,
            f"dur={get_dt:.3f}s",
        )
        check(
            "A1 background completed before client.get returned",
            state["bg_end"] is not None,
        )
        bound = r.stream
        inner = bound._stream  # noqa: SLF001
        check(
            "A1 client wraps stream in BoundAsyncStream",
            type(bound).__name__ == "BoundAsyncStream",
            type(bound).__name__,
        )
        check(
            "A1 inner stream is ASGIResponseStream",
            type(inner).__name__ == "ASGIResponseStream",
            type(inner).__name__,
        )
        check(
            "A1 body_parts preserves every send() chunk",
            getattr(inner, "_body", None) == [b"chunk1-", b"chunk2"],
            str(getattr(inner, "_body", None)),
        )
        check(
            "A1 ASGIResponseStream does not override aclose (no resource to release)",
            type(inner).aclose is AsyncByteStream.aclose,
        )

        t0 = time.monotonic()
        async with client.stream("GET", "/") as rs:
            enter_dt = time.monotonic() - t0
            tl.mark(
                f"client.stream entered after {enter_dt:.3f}s -- app already fully ran"
            )
            chunks = [c async for c in rs.aiter_raw()]
            tl.mark(f"aiter_raw chunks = {chunks!r}")
            check(
                "A1 stream=True still joins the whole app first",
                enter_dt >= 0.18,
                f"enter={enter_dt:.3f}s",
            )
            check(
                "A1 'streaming' yields one joined buffer",
                chunks == [b"chunk1-chunk2"],
                repr(chunks),
            )
        check("A1 stream context closes response", rs.is_closed)


async def asgi_a2_synthetic_disconnect() -> None:
    print("\n" + "=" * 78)
    print("ASGI-LOCAL A2: receive() after request exhaustion blocks on")
    print("response_complete, then synthesizes http.disconnect (spec sentence)")
    print("=" * 78)
    tl = Timeline("A2")
    received: list[tuple[str, bytes, Any]] = []

    async def app(scope: dict, receive: Any, send: Any) -> None:
        await send(
            {
                "type": "http.response.start",
                "status": 200,
                "headers": [(b"content-type", b"text/plain")],
            }
        )
        while True:
            msg = await receive()
            received.append((msg["type"], msg.get("body", b""), msg.get("more_body")))
            tl.mark(
                f"receive -> type={msg['type']} body={msg.get('body', b'')!r} "
                f"more_body={msg.get('more_body')}"
            )
            if msg["type"] == "http.disconnect" or not msg.get("more_body", False):
                break
        await send({"type": "http.response.body", "body": b"done", "more_body": False})
        tl.mark(
            "final body sent; calling receive() again (ASGI spec: disconnect after response sent)"
        )
        msg = await receive()
        received.append((msg["type"], b"", None))
        tl.mark(f"post-final receive -> {msg['type']}")

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app)) as client:
        r = await client.post("http://testserver/", content=b"abc")
    check("A2 response delivered", r.content == b"done", repr(r.content))
    types = [m[0] for m in received]
    check(
        "A2 sequence ends with synthesized http.disconnect",
        types[-1] == "http.disconnect",
        str(types),
    )
    check(
        "A2 data chunk is reported more_body=True then an empty more_body=False",
        received[0] == ("http.request", b"abc", True)
        and received[1] == ("http.request", b"", False),
        str(received[:2]),
    )


async def asgi_a3_disconnect_before_final_blocks() -> None:
    print("\n" + "=" * 78)
    print("ASGI-LOCAL A3: an app that waits for http.disconnect BEFORE sending")
    print("the final body deadlocks: nothing can set response_complete; httpx")
    print("timeouts (request.extensions['timeout']) are never read by the transport")
    print("=" * 78)
    tl = Timeline("A3")
    app_parked = asyncio.Event()
    cleanup_done = asyncio.Event()
    state = {"got_disconnect": False, "cancelled": False}

    async def app(scope: dict, receive: Any, send: Any) -> None:
        try:
            await send(
                {
                    "type": "http.response.start",
                    "status": 200,
                    "headers": [(b"content-type", b"text/plain")],
                }
            )
            tl.mark("response.start sent; parking in receive() waiting for disconnect")
            app_parked.set()
            while True:
                msg = await receive()
                tl.mark(f"receive -> {msg['type']}")
                if msg["type"] == "http.disconnect":
                    state["got_disconnect"] = True
                    await send(
                        {
                            "type": "http.response.body",
                            "body": b"bye",
                            "more_body": False,
                        }
                    )
                    return
        except asyncio.CancelledError:
            state["cancelled"] = True
            tl.mark(
                "app raised CancelledError at its await point (no disconnect message)"
            )
            raise
        finally:
            cleanup_done.set()
            tl.mark("app finally block executed")

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), timeout=0.1
    ) as client:
        task = asyncio.create_task(client.get("http://testserver/longpoll"))
        await asyncio.wait_for(app_parked.wait(), timeout=2.0)
        tl.mark(
            "app is parked. Waiting 0.4s (>4x the configured 0.1s httpx timeout)..."
        )
        await asyncio.sleep(0.4)
        check(
            "A3 httpx timeout=0.1 does NOT fire for ASGITransport",
            not task.done(),
            "request task still pending after 0.4s",
        )
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
        tl.mark("probe cancelled the request task (simulating client disconnect)")

    await asyncio.wait_for(cleanup_done.wait(), timeout=2.0)
    check("A3 cancellation runs app finally", cleanup_done.is_set())
    check("A3 app never received http.disconnect", not state["got_disconnect"])
    check("A3 app observed CancelledError instead", state["cancelled"])


async def asgi_a4_cancel_slow_producer() -> None:
    print("\n" + "=" * 78)
    print("ASGI-LOCAL A4: cancelling the client request while the app produces")
    print("slowly propagates CancelledError into the app; no Response is returned")
    print("=" * 78)
    tl = Timeline("A4")
    started = asyncio.Event()
    finally_done = asyncio.Event()
    state = {"cancelled": False}

    async def app(scope: dict, receive: Any, send: Any) -> None:
        try:
            await send({"type": "http.response.start", "status": 200, "headers": []})
            for i in range(100):
                await send(
                    {
                        "type": "http.response.body",
                        "body": f"x{i}".encode(),
                        "more_body": True,
                    }
                )
                if i == 0:
                    started.set()
                    tl.mark(
                        "app sent first buffered chunk, now sleeping between productions"
                    )
                await asyncio.sleep(10)
        except asyncio.CancelledError:
            state["cancelled"] = True
            tl.mark("app CancelledError at slow production await")
            raise
        finally:
            finally_done.set()
            tl.mark("app finally ran")

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app)) as client:
        task = asyncio.create_task(client.get("http://testserver/slow"))
        await asyncio.wait_for(started.wait(), timeout=2.0)
        await asyncio.sleep(0.05)
        task.cancel()
        exc: str | None = None
        try:
            await task
        except BaseException as exc_obj:  # noqa: BLE001
            exc = type(exc_obj).__name__
        tl.mark(f"client.get task ended with {exc}")
        check(
            "A4 cancellation surfaces as CancelledError to caller",
            exc == "CancelledError",
            exc or "none",
        )

    await asyncio.wait_for(finally_done.wait(), timeout=2.0)
    check("A4 app cleanup ran", finally_done.is_set() and state["cancelled"])


async def asgi_a5_direct_stream_close_noop() -> None:
    print("\n" + "=" * 78)
    print("ASGI-LOCAL A5: direct transport call; closing the returned stream")
    print("after the app has already finished cannot reach the app")
    print("=" * 78)
    tl = Timeline("A5")
    app_finished = threading.Event()

    async def app(scope: dict, receive: Any, send: Any) -> None:
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"z", "more_body": False})
        app_finished.set()
        tl.mark("app finished (set event)")

    transport = httpx.ASGITransport(app=app)
    request = httpx.Request("GET", "http://testserver/")
    response = await transport.handle_async_request(request)
    check("A5 app finished before Response exists", app_finished.is_set())
    check(
        "A5 stream type is ASGIResponseStream",
        type(response.stream).__name__ == "ASGIResponseStream",
    )
    await response.aread()
    await response.aclose()
    check("A5 Response marked closed; stream aclose is base no-op", response.is_closed)
    check(
        "A5 base AsyncByteStream.aclose is a no-op coroutine",
        inspect.getsource(AsyncByteStream.aclose).strip().endswith("pass"),
    )


async def asgi_a6_starlette_background() -> None:
    print("\n" + "=" * 78)
    print("ASGI-LOCAL A6: Starlette BackgroundTask runs AFTER final send but")
    print("INSIDE the awaited app coroutine -> client.get waits for it")
    print("=" * 78)
    try:
        from starlette.applications import Starlette
        from starlette.background import BackgroundTask
        from starlette.responses import PlainTextResponse
        from starlette.routing import Route
    except Exception as exc:  # pragma: no cover
        check("A6 starlette available", False, repr(exc))
        return

    tl = Timeline("A6")
    order: list[str] = []

    async def background() -> None:
        order.append("bg-start")
        tl.mark("Starlette BackgroundTask started (post-send)")
        await asyncio.sleep(0.25)
        order.append("bg-end")
        tl.mark("Starlette BackgroundTask ended")

    async def homepage(request: Any) -> Any:
        return PlainTextResponse("ok", background=BackgroundTask(background))

    app = Starlette(routes=[Route("/", homepage)])
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        t0 = time.monotonic()
        r = await client.get("/")
        dt = time.monotonic() - t0
        order.append("client-return")
        tl.mark(f"client.get returned after {dt:.3f}s text={r.text!r}; order={order}")

    check("A6 starlette response body", r.text == "ok", r.text)
    check(
        "A6 background fully ran before client return",
        order == ["bg-start", "bg-end", "client-return"],
        str(order),
    )
    check("A6 client latency includes background (>=0.25s)", dt >= 0.23, f"{dt:.3f}s")


async def asgi_a7_spawned_task_untracked() -> None:
    print("\n" + "=" * 78)
    print("ASGI-LOCAL A7: fire-and-forget asyncio.create_task inside the app")
    print("is NOT tracked by ASGITransport; it lives on the caller's event loop")
    print("=" * 78)
    tl = Timeline("A7")
    bg_started = asyncio.Event()
    bg_done = asyncio.Event()
    bg_holder: list[asyncio.Task] = []

    async def background() -> None:
        bg_started.set()
        tl.mark("spawned task START")
        await asyncio.sleep(0.30)
        bg_done.set()
        tl.mark("spawned task END")

    async def app(scope: dict, receive: Any, send: Any) -> None:
        bg_holder.append(asyncio.create_task(background()))
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send(
            {"type": "http.response.body", "body": b"spawned", "more_body": False}
        )
        tl.mark("app returned without awaiting spawned task")

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        t0 = time.monotonic()
        r = await client.get("/")
        dt = time.monotonic() - t0
        tl.mark(f"client.get returned after {dt:.3f}s content={r.content!r}")
        check("A7 response fast (does not join spawned task)", dt < 0.15, f"{dt:.3f}s")
        check("A7 spawned task still running at client return", not bg_done.is_set())
        await asyncio.wait_for(bg_done.wait(), timeout=2.0)
        check("A7 spawned task completes on the shared caller loop", bg_done.is_set())
        for t in bg_holder:
            with contextlib.suppress(Exception):
                await t

    # Long-lived spawned task: transport/client shutdown does not own it;
    # cancelling it is the probe's own choice.
    tl2 = Timeline("A7b")
    long_started = asyncio.Event()
    long_holder: list[asyncio.Task] = []

    async def long_bg() -> None:
        long_started.set()
        tl2.mark("long spawned task START (sleep 10s)")
        await asyncio.sleep(10)

    async def app2(scope: dict, receive: Any, send: Any) -> None:
        long_holder.append(asyncio.create_task(long_bg()))
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"x", "more_body": False})

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app2), base_url="http://testserver"
    ) as client:
        await client.get("/")
        await asyncio.wait_for(long_started.wait(), timeout=2.0)
        tl2.mark(
            "request done; the spawned task is still pending and unreferenced by transport"
        )
        long_holder[0].cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await long_holder[0]
        tl2.mark("probe cancelled the orphan task itself (transport never tracked it)")
    check(
        "A7b transport has no task registry (ASGITransport __dict__ keys)",
        not any(
            "task" in k.lower() for k in vars(httpx.ASGITransport(app=app2)).keys()
        ),
    )


# ---------------------------------------------------------------------------
# REAL NETWORK (async) experiments against uvicorn
# ---------------------------------------------------------------------------


async def net_b1_aclose_propagates(harness: UvicornHarness) -> None:
    global NS
    print("\n" + "=" * 78)
    print("NET-B1: real TCP + httpcore + uvicorn; client reads one chunk then")
    print("closes the response -> socket teardown -> uvicorn delivers http.disconnect")
    print("=" * 78)
    NS = NetState("B1")
    tl = Timeline("B1-client")
    async with httpx.AsyncClient(
        transport=httpx.AsyncHTTPTransport(), base_url=harness.base, timeout=5.0
    ) as client:
        async with client.stream("GET", "/disconnect-watch") as r:
            check("B1 status 200", r.status_code == 200, str(r.status_code))
            chain = stream_chain(r)
            tl.mark("response stream chain: " + " -> ".join(chain))
            check(
                "B1 chain Bound -> httpx AsyncResponseStream -> httpcore Pool -> h11 stream",
                chain
                == [
                    "BoundAsyncStream",
                    "AsyncResponseStream",
                    "PoolByteStream",
                    "HTTP11ConnectionByteStream",
                ],
                " -> ".join(chain),
            )
            agen = r.aiter_raw()
            chunk = await agen.__anext__()
            tl.mark(f"read first raw chunk {chunk!r}")
            check("B1 first chunk", chunk == b"chunk0\n", repr(chunk))
            with contextlib.suppress(Exception):
                await agen.aclose()
            await asyncio.to_thread(NS.first_chunk.wait, 2.0)
        tl.mark(
            "stream context exited -> Response.aclose() -> chain aclose -> socket close"
        )
        ok = await asyncio.to_thread(NS.cleanup_done.wait, 3.0)
        check(
            "B1 uvicorn ran disconnect cleanup",
            ok,
            f"disconnect_seen={NS.disconnect_seen.is_set()}",
        )
        check(
            "B1 server receive() observed http.disconnect",
            NS.last_recv == "http.disconnect",
            str(NS.last_recv),
        )
    NS.dump()


async def net_b2_cancel_get_propagates(harness: UvicornHarness) -> None:
    global NS
    print("\n" + "=" * 78)
    print("NET-B2: cancelling client.get mid-body -> client send() except handler")
    print("calls response.aclose() -> same socket teardown -> server disconnect")
    print("=" * 78)
    NS = NetState("B2")
    tl = Timeline("B2-client")
    async with httpx.AsyncClient(
        transport=httpx.AsyncHTTPTransport(), base_url=harness.base, timeout=5.0
    ) as client:
        task = asyncio.create_task(client.get("/disconnect-watch"))
        await asyncio.to_thread(NS.first_chunk.wait, 2.0)
        await asyncio.sleep(0.2)
        check("B2 get still pending while response body open", not task.done())
        task.cancel()
        exc_name = "none"
        try:
            await task
        except BaseException as exc:  # noqa: BLE001
            exc_name = type(exc).__name__
        tl.mark(f"client.get terminated by {exc_name}")
        check("B2 caller sees CancelledError", exc_name == "CancelledError", exc_name)
        ok = await asyncio.to_thread(NS.cleanup_done.wait, 3.0)
        check(
            "B2 server observed disconnect + cleanup after task cancel",
            ok and NS.last_recv == "http.disconnect",
            f"ok={ok} recv={NS.last_recv}",
        )
    NS.dump()


async def net_b3_background_overlap(harness: UvicornHarness) -> None:
    global NS
    print("\n" + "=" * 78)
    print("NET-B3: real server sends final body (Content-Length) then runs a")
    print("0.5s background; client.get returns as soon as bytes arrive -- overlap")
    print("=" * 78)
    NS = NetState("B3")
    tl = Timeline("B3-client")
    t_probe = time.monotonic()
    async with httpx.AsyncClient(
        transport=httpx.AsyncHTTPTransport(), base_url=harness.base, timeout=5.0
    ) as client:
        r = await client.get("/background")
        client_dt = time.monotonic() - t_probe
        tl.mark(f"client.get returned after {client_dt:.3f}s content={r.content!r}")
        check("B3 body ok", r.content == b"ok", repr(r.content))
        await asyncio.to_thread(NS.bg_done.wait, 3.0)
        final_rel = next(
            (dt for dt, m in NS.events if "final http.response.body" in m), None
        )
        bg_rel = next(
            (dt for dt, m in NS.events if "background work finished" in m), None
        )
        tl.mark(
            f"server final-send rel={final_rel:.3f}s bg-end rel={bg_rel:.3f}s "
            f"client-return rel~{client_dt:.3f}s"
        )
        check(
            "B3 client returns before server background finishes",
            bg_rel is not None and client_dt < bg_rel - 0.25,
            f"client={client_dt:.3f} bg_end={bg_rel}",
        )
        check("B3 server background still ran to completion", NS.bg_done.is_set())
    NS.dump()


# ---------------------------------------------------------------------------
# WSGI LOCAL experiments (sync)
# ---------------------------------------------------------------------------


def wsgi_c1_early_close() -> None:
    print("\n" + "=" * 78)
    print("WSGI-LOCAL C1: generator app; WSGIByteStream ctor eagerly pulls the")
    print("first chunk; early response.close() forwards to generator.close()")
    print("(PEP 3333) -> GeneratorExit in the app generator's finally")
    print("=" * 78)
    tl = Timeline("C1")
    st: dict[str, Any] = {"first_yield": False, "gen_exc": None, "closed": False}

    def app(environ: dict, start_response: Any) -> Any:
        def generator() -> Any:
            try:
                st["first_yield"] = True
                tl.mark(
                    "generator executes up to first yield (driven by WSGIByteStream ctor)"
                )
                yield b"chunk0"
                tl.mark("generator resumed after chunk0")
                yield b"chunk1"
            except BaseException as exc:  # noqa: BLE001
                st["gen_exc"] = type(exc).__name__
                tl.mark(f"generator caught {type(exc).__name__}")
                raise
            finally:
                st["closed"] = True
                tl.mark("generator finally ran")

        start_response("200 OK", [("Content-Type", "text/plain")])
        tl.mark("app body called start_response and returned generator")
        return generator()

    transport = httpx.WSGITransport(app=app)
    request = httpx.Request("GET", "http://testserver/")
    t0 = time.monotonic()
    response = transport.handle_request(request)
    handle_dt = time.monotonic() - t0
    tl.mark(
        f"handle_request returned in {handle_dt:.4f}s; first_yield already happened={st['first_yield']}"
    )

    check(
        "C1 first chunk + start_response executed eagerly inside handle_request",
        st["first_yield"],
    )
    check(
        "C1 returned stream is WSGIByteStream",
        type(response.stream).__name__ == "WSGIByteStream",
        type(response.stream).__name__,
    )
    close_fn = response.stream._close  # noqa: SLF001
    check(
        "C1 WSGIByteStream.close is bound to the app generator's close",
        close_fn is not None and inspect.isgenerator(close_fn.__self__),
    )
    chunk = next(response.iter_raw())
    check(
        "C1 first iter_raw chunk is the prefetched chunk0",
        chunk == b"chunk0",
        repr(chunk),
    )
    response.close()
    check("C1 Response.is_closed", response.is_closed)
    check(
        "C1 early close delivered GeneratorExit and ran finally synchronously",
        st["gen_exc"] == "GeneratorExit" and st["closed"],
        str(st),
    )


def wsgi_c2_full_read() -> None:
    print("\n" + "=" * 78)
    print("WSGI-LOCAL C2: full read exhausts the generator; request body is")
    print("fully buffered via request.read() + io.BytesIO before the app runs")
    print("=" * 78)
    tl = Timeline("C2")
    st: dict[str, Any] = {
        "input_type": None,
        "body": None,
        "finally": False,
        "parts": [],
    }

    def app(environ: dict, start_response: Any) -> Any:
        st["input_type"] = type(environ["wsgi.input"]).__name__
        st["body"] = environ["wsgi.input"].read()
        start_response(
            "200 OK", [("Content-Type", "text/plain"), ("Content-Length", "11")]
        )

        def generator() -> Any:
            try:
                for part in (b"hello ", b"world"):
                    st["parts"].append(part)
                    yield part
                tl.mark("generator exhausted by consumer")
            finally:
                st["finally"] = True
                tl.mark("generator finally ran on exhaustion/close")

        return generator()

    with httpx.Client(
        transport=httpx.WSGITransport(app=app), base_url="http://testserver"
    ) as client:
        r = client.post("/", content=b"abc")
        check("C2 concatenated body", r.content == b"hello world", repr(r.content))
        check(
            "C2 wsgi.input is an in-memory BytesIO with the full request",
            st["input_type"] == "BytesIO" and st["body"] == b"abc",
            f"{st['input_type']} {st['body']!r}",
        )
        check(
            "C2 generator parts pulled lazily through iteration",
            st["parts"] == [b"hello ", b"world"],
        )
        check(
            "C2 generator finally ran and response auto-closed",
            st["finally"] and r.is_closed,
        )


def wsgi_c3_network_early_close(harness: WsgiServerHarness) -> None:
    global WST
    print("\n" + "=" * 78)
    print("WSGI-NET C3: wsgiref over TCP + httpx.HTTPTransport; early response")
    print("close closes the socket; the server handler closes the app iterator")
    print("=" * 78)
    WST = NetState("C3")
    tl = Timeline("C3-client")
    with httpx.Client(
        transport=httpx.HTTPTransport(), base_url=harness.base, timeout=5.0
    ) as client:
        with client.stream("GET", "/stream-close") as r:
            check("C3 status 200", r.status_code == 200, str(r.status_code))
            chain = stream_chain(r)
            tl.mark("response stream chain: " + " -> ".join(chain))
            check(
                "C3 chain Bound -> httpx ResponseStream -> httpcore Pool -> h11 stream",
                chain
                == [
                    "BoundSyncStream",
                    "ResponseStream",
                    "PoolByteStream",
                    "HTTP11ConnectionByteStream",
                ],
                " -> ".join(chain),
            )
            chunk = next(r.iter_raw())
            tl.mark(f"client read {chunk!r}")
            check("C3 chunk0", chunk == b"chunk0", repr(chunk))
        tl.mark("stream context exited -> socket closed by httpcore")
        time.sleep(0.3)  # let the client FIN propagate
        WST.proceed.set()  # release server generator into the next (large) write
        ok = WST.cleanup_done.wait(5.0)
        check(
            "C3 real WSGI server finalized the app iterator after client disconnect", ok
        )
        path = WST.last_recv or (
            "normal-exhaustion" if WST.normal_exhausted else "unknown"
        )
        tl.mark(f"server-side generator termination path: {path}")
        check(
            "C3 iterator finalization observed (GeneratorExit via close, or exhaustion)",
            WST.cleanup_done.is_set(),
        )
    WST.dump()


def wsgi_c4_network_background_thread(harness: WsgiServerHarness) -> None:
    global WST
    print("\n" + "=" * 78)
    print("WSGI-NET C4: WSGI has no background-task protocol; app spawns a raw")
    print("thread; client.get returns while the thread keeps running")
    print("=" * 78)
    WST = NetState("C4")
    tl = Timeline("C4-client")
    with httpx.Client(
        transport=httpx.HTTPTransport(), base_url=harness.base, timeout=5.0
    ) as client:
        t0 = time.monotonic()
        r = client.get("/bg-thread")
        dt = time.monotonic() - t0
        tl.mark(f"client.get returned after {dt:.3f}s content={r.content!r}")
        check("C4 body done", r.content == b"done", repr(r.content))
        check("C4 client returns before background thread finishes", dt < 0.3)
        check("C4 background thread completes independently", WST.bg_done.wait(3.0))
    WST.dump()


# ---------------------------------------------------------------------------
# Trio backend probe for ASGITransport.create_event()
# ---------------------------------------------------------------------------


def asgi_trio_probe() -> None:
    print("\n" + "=" * 78)
    print("ASGI-LOCAL TRIO: same wait-for-disconnect deadlock under trio;")
    print("create_event() selects trio.Event; cancellation is trio.Cancelled")
    print("=" * 78)
    try:
        import trio
    except Exception as exc:  # pragma: no cover
        check("TRIO trio installed", False, repr(exc))
        return

    tl = Timeline("TRIO")
    result: dict[str, Any] = {}

    async def app(scope: dict, receive: Any, send: Any) -> None:
        try:
            await send({"type": "http.response.start", "status": 200, "headers": []})
            # Drain the (empty) request body, then park in receive() waiting
            # for the disconnect that ASGITransport never delivers externally.
            while True:
                msg = await receive()
                tl.mark(
                    f"app receive -> {msg['type']} more_body={msg.get('more_body')}"
                )
                if msg["type"] == "http.disconnect" or not msg.get("more_body", False):
                    if msg["type"] == "http.disconnect":
                        result["got_disconnect"] = True
                        return
        except trio.Cancelled:
            result["cancelled"] = True
            tl.mark("app received trio.Cancelled")
            raise
        finally:
            result["cleanup"] = True
            tl.mark("app finally ran")

    async def main() -> None:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, timeout=0.1) as client:
            with trio.move_on_after(0.5) as cancel_scope:
                await client.get("http://testserver/longpoll")
            result["scope_cancelled"] = cancel_scope.cancelled_caught
        await trio.sleep(0.05)

    try:
        trio.run(main)
    except Exception:  # noqa: BLE001
        check(
            "TRIO probe completed without escaping exception",
            False,
            traceback.format_exc(limit=4),
        )
        return
    check(
        "TRIO move_on_after cancelled the stuck request",
        result.get("scope_cancelled") is True,
        str(result),
    )
    check(
        "TRIO app observed trio.Cancelled and ran finally (no disconnect message)",
        result.get("cancelled") is True
        and result.get("cleanup") is True
        and not result.get("got_disconnect"),
        str(result),
    )


async def run_async_sections(uv: UvicornHarness) -> None:
    sections = [
        asgi_a1_buffer_and_order,
        asgi_a2_synthetic_disconnect,
        asgi_a3_disconnect_before_final_blocks,
        asgi_a4_cancel_slow_producer,
        asgi_a5_direct_stream_close_noop,
        asgi_a6_starlette_background,
        asgi_a7_spawned_task_untracked,
        lambda: net_b1_aclose_propagates(uv),
        lambda: net_b2_cancel_get_propagates(uv),
        lambda: net_b3_background_overlap(uv),
    ]
    for section in sections:
        try:
            await asyncio.wait_for(section(), timeout=30)
        except Exception:  # noqa: BLE001
            check(
                f"SECTION {getattr(section, '__name__', section)} did not raise",
                False,
                traceback.format_exc(limit=3).splitlines()[-1],
            )


def main() -> int:
    versions()
    uv = UvicornHarness(net_asgi_app)
    ws = WsgiServerHarness(wsgi_net_app)
    uv.start()
    ws.start()
    try:
        asyncio.run(run_async_sections(uv))
        for section in (
            wsgi_c1_early_close,
            wsgi_c2_full_read,
            lambda: wsgi_c3_network_early_close(ws),
            lambda: wsgi_c4_network_background_thread(ws),
        ):
            try:
                section()
            except Exception:  # noqa: BLE001
                check(
                    f"SECTION {getattr(section, '__name__', section)} did not raise",
                    False,
                    traceback.format_exc(limit=3).splitlines()[-1],
                )
        try:
            asgi_trio_probe()
        except Exception:  # noqa: BLE001
            check(
                "SECTION asgi_trio_probe did not raise",
                False,
                traceback.format_exc(limit=3).splitlines()[-1],
            )
    finally:
        uv.stop()
        ws.stop()

    passed = sum(1 for ok, _, _ in RESULTS if ok)
    failed = sum(1 for ok, _, _ in RESULTS if not ok)
    print("\n" + "=" * 78)
    print(f"SUMMARY: {passed} checks passed, {failed} failed")
    print("=" * 78)
    for ok, label, detail in RESULTS:
        if not ok:
            print(f"FAILED: {label} | {detail}")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
