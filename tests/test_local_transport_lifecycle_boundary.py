"""
Boundary tests for the in-process ASGI/WSGI transports, companion to
``analysis/probe_lifecycle.py`` and the technical report ``analysis.md``.

These tests pin the lifecycle semantics that differ from the real network
transport (``httpx._transports.default`` -> httpcore -> TCP -> server):

* ASGITransport awaits the whole ASGI app coroutine inside
  ``handle_async_request`` and fully buffers ``http.response.body`` chunks,
  so post-send work (e.g. Starlette BackgroundTask) finishes before the
  ``Response`` is returned; the returned stream has no real close action.
* The only ``http.disconnect`` the transport synthesizes is delivered to a
  ``receive()`` call made *after* the request body is exhausted and the
  response has been completed.  There is no external client-disconnect
  channel: an app parking in ``receive()`` before the final body can only
  be unblocked by task cancellation (``CancelledError``), and httpx timeouts
  stored in ``request.extensions["timeout"]`` are never consulted.
* WSGITransport buffers the request body (``request.read()`` +
  ``io.BytesIO``) and eagerly advances the app iterator to its first
  non-empty chunk inside the ``WSGIByteStream`` constructor; early
  ``Response.close()`` forwards to the iterator's ``close()``, delivering
  ``GeneratorExit`` synchronously in the caller's stack.
"""

from __future__ import annotations

import asyncio
import contextlib

import pytest

import httpx
from httpx._client import BoundAsyncStream
from httpx._types import AsyncByteStream


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


# ---------------------------------------------------------------------------
# ASGI
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_asgi_app_and_background_run_before_response_is_returned() -> None:
    order: list[str] = []

    async def app(scope, receive, send):
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"a", "more_body": True})
        await send({"type": "http.response.body", "body": b"b", "more_body": False})
        order.append("final-sent")
        # Post-response work inside the same app coroutine.
        await asyncio.sleep(0.05)
        order.append("background-done")

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://t") as client:
        response = await client.get("/")

    assert response.content == b"ab"
    # The transport joins the app coroutine, so all in-app work is done
    # before the client observes the response.
    assert order == ["final-sent", "background-done"]
    assert isinstance(response.stream, BoundAsyncStream)
    inner = response.stream._stream  # type: ignore[attr-defined]
    assert type(inner).__name__ == "ASGIResponseStream"
    assert inner._body == [b"a", b"b"]  # type: ignore[attr-defined]
    assert type(inner).aclose is AsyncByteStream.aclose


@pytest.mark.anyio
async def test_asgi_receive_sequence_and_synthesized_disconnect() -> None:
    messages: list[tuple[str, bytes, bool | None]] = []

    async def app(scope, receive, send):
        await send({"type": "http.response.start", "status": 200, "headers": []})
        while True:
            message = await receive()
            messages.append(
                (
                    message["type"],
                    message.get("body", b""),
                    message.get("more_body"),
                )
            )
            if message["type"] == "http.disconnect" or not message.get(
                "more_body", False
            ):
                break
        await send({"type": "http.response.body", "body": b"done", "more_body": False})
        # ASGI spec: receive() called after the response was sent -> disconnect.
        message = await receive()
        messages.append((message["type"], b"", None))

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app)) as client:
        response = await client.post("http://t/", content=b"abc")

    assert response.content == b"done"
    assert messages == [
        ("http.request", b"abc", True),  # transport hardcodes more_body=True
        ("http.request", b"", False),  # StopAsyncIteration -> terminal request
        ("http.disconnect", b"", None),  # after response_complete is set
    ]


@pytest.mark.anyio
async def test_asgi_disconnect_wait_before_final_body_needs_cancellation() -> None:
    parked = asyncio.Event()
    cleanup = asyncio.Event()
    state = {"disconnect": False, "cancelled": False}

    async def app(scope, receive, send):
        try:
            await send({"type": "http.response.start", "status": 200, "headers": []})
            parked.set()
            while True:
                message = await receive()
                if message["type"] == "http.disconnect":
                    state["disconnect"] = True
                    return
        except asyncio.CancelledError:
            state["cancelled"] = True
            raise
        finally:
            cleanup.set()

    # A 0.05s httpx timeout would fire on the real network transport because
    # httpcore reads request.extensions["timeout"]; ASGITransport ignores it.
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), timeout=0.05
    ) as client:
        task = asyncio.create_task(client.get("http://t/longpoll"))
        await asyncio.wait_for(parked.wait(), timeout=2.0)
        await asyncio.sleep(0.2)
        assert not task.done()  # httpx timeout did not unblock the app
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task

    await asyncio.wait_for(cleanup.wait(), timeout=2.0)
    assert state["cancelled"] is True
    assert state["disconnect"] is False


@pytest.mark.anyio
async def test_asgi_cancellation_reaches_app_as_cancelled_error() -> None:
    started = asyncio.Event()
    finally_done = asyncio.Event()
    saw_cancel = False

    async def app(scope, receive, send):
        nonlocal saw_cancel
        try:
            await send({"type": "http.response.start", "status": 200, "headers": []})
            await send(
                {"type": "http.response.body", "body": b"first", "more_body": True}
            )
            started.set()
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            saw_cancel = True
            raise
        finally:
            finally_done.set()

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app)) as client:
        task = asyncio.create_task(client.get("http://t/slow"))
        await asyncio.wait_for(started.wait(), timeout=2.0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    await asyncio.wait_for(finally_done.wait(), timeout=2.0)
    assert saw_cancel and finally_done.is_set()


@pytest.mark.anyio
async def test_asgi_close_after_returned_stream_cannot_reach_finished_app() -> None:
    app_done = asyncio.Event()

    async def app(scope, receive, send):
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"z", "more_body": False})
        app_done.set()

    transport = httpx.ASGITransport(app=app)
    response = await transport.handle_async_request(httpx.Request("GET", "http://t/"))
    assert app_done.is_set()
    await response.aread()
    await response.aclose()
    assert response.is_closed


# ---------------------------------------------------------------------------
# WSGI
# ---------------------------------------------------------------------------


def test_wsgi_eager_first_chunk_then_early_close_closes_generator() -> None:
    state: dict[str, object] = {"first_yield": False, "gen_exc": None, "closed": False}

    def app(environ, start_response):
        def generator():
            try:
                state["first_yield"] = True
                yield b"chunk0"
                yield b"chunk1"
            except BaseException as exc:  # noqa: BLE001
                state["gen_exc"] = type(exc).__name__
                raise
            finally:
                state["closed"] = True

        start_response("200 OK", [("Content-Type", "text/plain")])
        return generator()

    transport = httpx.WSGITransport(app=app)
    response = transport.handle_request(httpx.Request("GET", "http://t/"))

    # The constructor's _skip_leading_empty_chunks pulled the first chunk, so
    # start_response and the first yield already ran inside handle_request.
    assert state["first_yield"] is True
    assert type(response.stream).__name__ == "WSGIByteStream"
    assert response.stream._close.__self__  # type: ignore[attr-defined]  # generator

    assert next(response.iter_raw()) == b"chunk0"
    response.close()

    assert response.is_closed
    assert state["gen_exc"] == "GeneratorExit"
    assert state["closed"] is True


def test_wsgi_full_read_buffers_request_and_exhausts_generator() -> None:
    state: dict[str, object] = {"input_type": None, "body": None, "finally": False}

    def app(environ, start_response):
        state["input_type"] = type(environ["wsgi.input"]).__name__
        state["body"] = environ["wsgi.input"].read()
        start_response(
            "200 OK",
            [("Content-Type", "text/plain"), ("Content-Length", "11")],
        )

        def generator():
            try:
                yield b"hello "
                yield b"world"
            finally:
                state["finally"] = True

        return generator()

    with httpx.Client(transport=httpx.WSGITransport(app=app)) as client:
        response = client.post("http://t/", content=b"abc")

    assert response.content == b"hello world"
    assert state["input_type"] == "BytesIO"
    assert state["body"] == b"abc"
    assert state["finally"] is True
    assert response.is_closed


def test_wsgi_app_that_never_calls_start_response_hits_transport_assert() -> None:
    def app(environ, start_response):
        # Contract violation: returns an empty iterable without start_response.
        return []

    transport = httpx.WSGITransport(app=app)
    with pytest.raises(AssertionError):
        transport.handle_request(httpx.Request("GET", "http://t/"))


def test_wsgi_close_forwards_to_custom_result_close() -> None:
    closed = False

    class Result:
        def __iter__(self):
            yield b"data"

        def close(self):
            nonlocal closed
            closed = True

    def app(environ, start_response):
        start_response("200 OK", [("Content-Type", "text/plain")])
        return Result()

    transport = httpx.WSGITransport(app=app)
    response = transport.handle_request(httpx.Request("GET", "http://t/"))
    response.close()
    assert closed is True
    assert response.is_closed
