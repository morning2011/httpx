"""
Regression coverage for the observability of request/response event hooks
and the request exception chain.

The tests assert against *observable* outcomes only:

* the ordered sequence of hook observations (event kind, URL, status code),
* the request context attached to exceptions that escape the client,
* the public ``is_closed`` / ``is_stream_consumed`` state of responses and
  clients.

They do not mock or count internal client calls and do not influence the
production implementation in any way.
"""

from __future__ import annotations

import pytest

import httpx

# ---------------------------------------------------------------------------
# Test doubles
# ---------------------------------------------------------------------------


class RequestHookFailure(RuntimeError):
    """Raised deliberately by a request event hook."""


class ResponseHookFailure(RuntimeError):
    """Raised deliberately by a response event hook."""


class DummySyncByteStream(httpx.SyncByteStream):
    """
    A transport-level stream that stays open and unconsumed until the
    response is actually iterated, mirroring a real network body.
    """

    def __init__(self, chunks: list[bytes]) -> None:
        self._chunks = chunks
        self.closed = False

    def __iter__(self):
        yield from self._chunks

    def close(self) -> None:
        self.closed = True


class DummyDualByteStream(DummySyncByteStream, httpx.AsyncByteStream):
    """
    Implements both the sync and async stream protocols so a single
    ``MockTransport`` handler can serve ``Client`` and ``AsyncClient``.
    """

    async def __aiter__(self):
        for chunk in self._chunks:
            yield chunk

    async def aclose(self) -> None:
        self.closed = True


def app(request: httpx.Request) -> httpx.Response:
    path = request.url.path
    if path == "/redirect":
        return httpx.Response(303, headers={"location": "/destination"})
    if path == "/redirect-loop":
        return httpx.Response(302, headers={"location": "/redirect-loop"})
    if path.startswith("/status/"):
        return httpx.Response(int(path.rsplit("/", 1)[-1]))
    if path == "/boom":
        raise httpx.ReadError("connection dropped mid-transfer", request=request)
    # A genuine stream keeps the response open until the caller reads it.
    return httpx.Response(200, stream=DummyDualByteStream([b"hel", b"lo"]))


def make_hooks(events: list[dict[str, object]]) -> dict[str, list]:
    """
    Build synchronous request/response hooks that record observable event
    dicts: ``{"event": "request"/"response", "path": ..., ...}``.
    """

    def on_request(request: httpx.Request) -> None:
        events.append({"event": "request", "path": request.url.path})

    def on_response(response: httpx.Response) -> None:
        events.append(
            {
                "event": "response",
                "path": response.request.url.path,
                "status_code": response.status_code,
            }
        )

    return {"request": [on_request], "response": [on_response]}


def make_async_hooks(events: list[dict[str, object]]) -> dict[str, list]:
    """Async counterpart of :func:`make_hooks` for ``AsyncClient``."""

    async def on_request(request: httpx.Request) -> None:
        events.append({"event": "request", "path": request.url.path})

    async def on_response(response: httpx.Response) -> None:
        events.append(
            {
                "event": "response",
                "path": response.request.url.path,
                "status_code": response.status_code,
            }
        )

    return {"request": [on_request], "response": [on_response]}


# ---------------------------------------------------------------------------
# Success path
# ---------------------------------------------------------------------------


def test_event_hook_order_on_success() -> None:
    events: list[dict[str, object]] = []

    with httpx.Client(
        event_hooks=make_hooks(events), transport=httpx.MockTransport(app)
    ) as client:
        response = client.get("http://127.0.0.1:8000/")

    assert response.status_code == 200
    assert events == [
        {"event": "request", "path": "/"},
        {"event": "response", "path": "/", "status_code": 200},
    ]


@pytest.mark.anyio
async def test_async_event_hook_order_on_success() -> None:
    events: list[dict[str, object]] = []

    async with httpx.AsyncClient(
        event_hooks=make_async_hooks(events), transport=httpx.MockTransport(app)
    ) as client:
        response = await client.get("http://127.0.0.1:8000/")

    assert response.status_code == 200
    assert events == [
        {"event": "request", "path": "/"},
        {"event": "response", "path": "/", "status_code": 200},
    ]


# ---------------------------------------------------------------------------
# Redirect path: one extra request/response pair per hop, strictly ordered
# ---------------------------------------------------------------------------


def test_event_hook_order_on_redirect() -> None:
    events: list[dict[str, object]] = []

    with httpx.Client(
        event_hooks=make_hooks(events),
        transport=httpx.MockTransport(app),
        follow_redirects=True,
    ) as client:
        response = client.get("http://127.0.0.1:8000/redirect")

    assert response.status_code == 200
    assert response.url.path == "/destination"
    assert [r.url.path for r in response.history] == ["/redirect"]
    # Two complete, strictly ordered request -> response pairs.
    assert events == [
        {"event": "request", "path": "/redirect"},
        {"event": "response", "path": "/redirect", "status_code": 303},
        {"event": "request", "path": "/destination"},
        {"event": "response", "path": "/destination", "status_code": 200},
    ]


@pytest.mark.anyio
async def test_async_event_hook_order_on_redirect() -> None:
    events: list[dict[str, object]] = []

    async with httpx.AsyncClient(
        event_hooks=make_async_hooks(events),
        transport=httpx.MockTransport(app),
        follow_redirects=True,
    ) as client:
        response = await client.get("http://127.0.0.1:8000/redirect")

    assert response.status_code == 200
    assert response.url.path == "/destination"
    assert [r.url.path for r in response.history] == ["/redirect"]
    assert events == [
        {"event": "request", "path": "/redirect"},
        {"event": "response", "path": "/redirect", "status_code": 303},
        {"event": "request", "path": "/destination"},
        {"event": "response", "path": "/destination", "status_code": 200},
    ]


def test_event_hook_order_on_redirect_loop() -> None:
    events: list[dict[str, object]] = []

    with httpx.Client(
        event_hooks=make_hooks(events),
        transport=httpx.MockTransport(app),
        follow_redirects=True,
        max_redirects=2,
    ) as client:
        with pytest.raises(httpx.TooManyRedirects) as exc_info:
            client.get("http://127.0.0.1:8000/redirect-loop")

    # The failing request keeps the original target context, and every hop
    # produced a full request -> response pair before the error surfaced.
    assert exc_info.value.request.url.path == "/redirect-loop"
    observed_paths = [event["path"] for event in events]
    assert observed_paths == ["/redirect-loop"] * (2 * (2 + 1))
    assert events[0] == {"event": "request", "path": "/redirect-loop"}
    assert all(
        events[index]["event"] == "request" and events[index + 1]["event"] == "response"
        for index in range(0, len(events), 2)
    )


@pytest.mark.anyio
async def test_async_event_hook_order_on_redirect_loop() -> None:
    events: list[dict[str, object]] = []

    async with httpx.AsyncClient(
        event_hooks=make_async_hooks(events),
        transport=httpx.MockTransport(app),
        follow_redirects=True,
        max_redirects=2,
    ) as client:
        with pytest.raises(httpx.TooManyRedirects) as exc_info:
            await client.get("http://127.0.0.1:8000/redirect-loop")

    assert exc_info.value.request.url.path == "/redirect-loop"
    assert [event["path"] for event in events] == ["/redirect-loop"] * (2 * (2 + 1))
    assert all(
        events[index]["event"] == "request" and events[index + 1]["event"] == "response"
        for index in range(0, len(events), 2)
    )


def test_event_hooks_when_redirects_are_not_followed() -> None:
    events: list[dict[str, object]] = []

    with httpx.Client(
        event_hooks=make_hooks(events),
        transport=httpx.MockTransport(app),
        follow_redirects=False,
    ) as client:
        response = client.get("http://127.0.0.1:8000/redirect")

    # Only the first hop is observed; the next request is exposed but unsent.
    assert response.status_code == 303
    assert response.next_request is not None
    assert response.next_request.url.path == "/destination"
    assert events == [
        {"event": "request", "path": "/redirect"},
        {"event": "response", "path": "/redirect", "status_code": 303},
    ]


# ---------------------------------------------------------------------------
# Streaming path: hooks fire before the body is consumed; state stays open
# ---------------------------------------------------------------------------


def test_event_hooks_fire_before_stream_is_consumed() -> None:
    events: list[dict[str, object]] = []
    hook_observations: list[bool] = []

    def on_response(response: httpx.Response) -> None:
        hook_observations.append(response.is_stream_consumed)
        events.append({"event": "response", "path": response.request.url.path})

    with httpx.Client(
        event_hooks={"request": [], "response": [on_response]},
        transport=httpx.MockTransport(app),
    ) as client:
        with client.stream("GET", "http://127.0.0.1:8000/") as response:
            assert not response.is_closed
            assert not response.is_stream_consumed
            body = response.read()

    assert body == b"hello"
    assert response.is_closed
    assert hook_observations == [False]
    assert events == [{"event": "response", "path": "/"}]


@pytest.mark.anyio
async def test_async_event_hooks_fire_before_stream_is_consumed() -> None:
    events: list[dict[str, object]] = []
    hook_observations: list[bool] = []

    async def on_response(response: httpx.Response) -> None:
        hook_observations.append(response.is_stream_consumed)
        events.append({"event": "response", "path": response.request.url.path})

    async with httpx.AsyncClient(
        event_hooks={"request": [], "response": [on_response]},
        transport=httpx.MockTransport(app),
    ) as client:
        async with client.stream("GET", "http://127.0.0.1:8000/") as response:
            assert not response.is_closed
            assert not response.is_stream_consumed
            body = await response.aread()

    assert body == b"hello"
    assert response.is_closed
    assert hook_observations == [False]
    assert events == [{"event": "response", "path": "/"}]


def test_event_hook_order_inside_stream_with_redirect() -> None:
    events: list[dict[str, object]] = []

    with httpx.Client(
        event_hooks=make_hooks(events),
        transport=httpx.MockTransport(app),
        follow_redirects=True,
    ) as client:
        with client.stream("GET", "http://127.0.0.1:8000/redirect") as response:
            assert response.url.path == "/destination"
            body = response.read()

    assert body == b"hello"
    assert events == [
        {"event": "request", "path": "/redirect"},
        {"event": "response", "path": "/redirect", "status_code": 303},
        {"event": "request", "path": "/destination"},
        {"event": "response", "path": "/destination", "status_code": 200},
    ]


# ---------------------------------------------------------------------------
# Exception chain: transport failures keep the original request context
# ---------------------------------------------------------------------------


def test_transport_error_preserves_request_context() -> None:
    events: list[dict[str, object]] = []

    with httpx.Client(
        event_hooks=make_hooks(events), transport=httpx.MockTransport(app)
    ) as client:
        with pytest.raises(httpx.ReadError) as exc_info:
            client.get("http://127.0.0.1:8000/boom")

    assert exc_info.value.request.url.path == "/boom"
    # The request hook ran, but the response hook never observed a response.
    assert events == [{"event": "request", "path": "/boom"}]


@pytest.mark.anyio
async def test_async_transport_error_preserves_request_context() -> None:
    events: list[dict[str, object]] = []

    async with httpx.AsyncClient(
        event_hooks=make_async_hooks(events), transport=httpx.MockTransport(app)
    ) as client:
        with pytest.raises(httpx.ReadError) as exc_info:
            await client.get("http://127.0.0.1:8000/boom")

    assert exc_info.value.request.url.path == "/boom"
    assert events == [{"event": "request", "path": "/boom"}]


def test_transport_error_on_redirected_hop_preserves_failing_request() -> None:
    events: list[dict[str, object]] = []

    def redirecting_app(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/start":
            return httpx.Response(303, headers={"location": "/boom"})
        return app(request)

    with httpx.Client(
        event_hooks=make_hooks(events),
        transport=httpx.MockTransport(redirecting_app),
        follow_redirects=True,
    ) as client:
        with pytest.raises(httpx.ReadError) as exc_info:
            client.get("http://127.0.0.1:8000/start")

    # The exception is bound to the request that actually failed, while the
    # first hop remains fully observable in the hook event sequence.
    assert exc_info.value.request.url.path == "/boom"
    assert events == [
        {"event": "request", "path": "/start"},
        {"event": "response", "path": "/start", "status_code": 303},
        {"event": "request", "path": "/boom"},
    ]


def test_streaming_read_error_preserves_request_context() -> None:
    class FailingSyncByteStream(httpx.SyncByteStream):
        def __init__(self, request: httpx.Request) -> None:
            self._request = request
            self.closed = False

        def __iter__(self):
            yield b"partial"
            raise httpx.ReadError("stream cut", request=self._request)

        def close(self) -> None:
            self.closed = True

    def failing_stream_app(request: httpx.Request) -> httpx.Response:
        failing_stream = FailingSyncByteStream(request)
        created_streams.append(failing_stream)
        return httpx.Response(200, stream=failing_stream)

    created_streams: list[FailingSyncByteStream] = []
    with httpx.Client(transport=httpx.MockTransport(failing_stream_app)) as client:
        with client.stream("GET", "http://127.0.0.1:8000/") as response:
            with pytest.raises(httpx.ReadError) as exc_info:
                response.read()
            # The error aborts iteration before the stream can close itself;
            # while still inside the stream context the body is unclosed.
            assert not response.is_closed
            assert created_streams[0].closed is False

    # Exiting the stream context releases the connection.
    assert response.is_closed
    assert created_streams[0].closed is True
    assert exc_info.value.request.url.path == "/"


# ---------------------------------------------------------------------------
# Exception chain: hook failures keep the original request context
# ---------------------------------------------------------------------------


def test_request_hook_exception_preserves_request_context() -> None:
    seen_requests: list[httpx.Request] = []

    def failing_request_hook(request: httpx.Request) -> None:
        seen_requests.append(request)
        raise RequestHookFailure("hook blew up")

    with httpx.Client(
        event_hooks={"request": [failing_request_hook], "response": []},
        transport=httpx.MockTransport(app),
    ) as client:
        with pytest.raises(RequestHookFailure):
            client.get("http://127.0.0.1:8000/")

    # The request object handed to the hook is the same request that escapes.
    (observed_request,) = seen_requests
    assert observed_request.url.path == "/"


@pytest.mark.anyio
async def test_async_request_hook_exception_preserves_request_context() -> None:
    seen_requests: list[httpx.Request] = []

    async def failing_request_hook(request: httpx.Request) -> None:
        seen_requests.append(request)
        raise RequestHookFailure("hook blew up")

    async with httpx.AsyncClient(
        event_hooks={"request": [failing_request_hook], "response": []},
        transport=httpx.MockTransport(app),
    ) as client:
        with pytest.raises(RequestHookFailure):
            await client.get("http://127.0.0.1:8000/")

    (observed_request,) = seen_requests
    assert observed_request.url.path == "/"


def test_response_hook_failure_preserves_context() -> None:
    seen: list[httpx.Response] = []

    def failing_response_hook(response: httpx.Response) -> None:
        seen.append(response)
        raise ResponseHookFailure("hook blew up")

    with httpx.Client(
        event_hooks={"request": [], "response": [failing_response_hook]},
        transport=httpx.MockTransport(app),
    ) as client:
        with pytest.raises(ResponseHookFailure):
            client.get("http://127.0.0.1:8000/")

    (observed_response,) = seen
    # Original request context survives on the response, and the failed
    # response is closed so its connection is released.
    assert observed_response.request.url.path == "/"
    assert observed_response.is_closed


@pytest.mark.anyio
async def test_async_response_hook_failure_preserves_context() -> None:
    seen: list[httpx.Response] = []

    async def failing_response_hook(response: httpx.Response) -> None:
        seen.append(response)
        raise ResponseHookFailure("async hook blew up")

    async with httpx.AsyncClient(
        event_hooks={"request": [], "response": [failing_response_hook]},
        transport=httpx.MockTransport(app),
    ) as client:
        with pytest.raises(ResponseHookFailure):
            await client.get("http://127.0.0.1:8000/")

    (observed_response,) = seen
    assert observed_response.request.url.path == "/"
    assert observed_response.is_closed


def test_response_hook_status_error_preserves_request_context() -> None:
    def raise_on_error(response: httpx.Response) -> None:
        response.raise_for_status()

    with httpx.Client(
        event_hooks={"request": [], "response": [raise_on_error]},
        transport=httpx.MockTransport(app),
    ) as client:
        with pytest.raises(httpx.HTTPStatusError) as exc_info:
            client.get("http://127.0.0.1:8000/status/500")

    assert exc_info.value.request.url.path == "/status/500"
    assert exc_info.value.response.status_code == 500
    assert exc_info.value.response.is_closed


def test_response_hook_exception_during_redirect_keeps_failing_hop() -> None:
    events: list[dict[str, object]] = []
    hooks = make_hooks(events)

    def failing_response_hook(response: httpx.Response) -> None:
        if response.request.url.path == "/destination":
            raise ResponseHookFailure("second hop hook blew up")

    hooks["response"].insert(0, failing_response_hook)

    with httpx.Client(
        event_hooks=hooks,
        transport=httpx.MockTransport(app),
        follow_redirects=True,
    ) as client:
        with pytest.raises(ResponseHookFailure) as exc_info:
            client.get("http://127.0.0.1:8000/redirect")

    # The first hop remains fully observable in order; the second hop got as
    # far as its request hook before its response hook chain failed, and the
    # escaping exception is the hook failure itself (no wrapper exception).
    assert events == [
        {"event": "request", "path": "/redirect"},
        {"event": "response", "path": "/redirect", "status_code": 303},
        {"event": "request", "path": "/destination"},
    ]
    assert exc_info.value.args == ("second hop hook blew up",)


# ---------------------------------------------------------------------------
# Multiple hooks: registration order is the observation order
# ---------------------------------------------------------------------------


def test_multiple_hooks_fire_in_registration_order() -> None:
    order: list[str] = []

    def request_hook_one(request: httpx.Request) -> None:
        order.append("request-1")

    def request_hook_two(request: httpx.Request) -> None:
        order.append("request-2")

    def response_hook_one(response: httpx.Response) -> None:
        order.append("response-1")

    def response_hook_two(response: httpx.Response) -> None:
        order.append("response-2")

    with httpx.Client(
        event_hooks={
            "request": [request_hook_one, request_hook_two],
            "response": [response_hook_one, response_hook_two],
        },
        transport=httpx.MockTransport(app),
    ) as client:
        client.get("http://127.0.0.1:8000/")

    assert order == ["request-1", "request-2", "response-1", "response-2"]


# ---------------------------------------------------------------------------
# Flow-control state: closed clients reject sends, and close on exceptions
# ---------------------------------------------------------------------------


def test_closed_client_rejects_send_and_stays_closed() -> None:
    client = httpx.Client(transport=httpx.MockTransport(app))
    client.close()

    assert client.is_closed
    with pytest.raises(RuntimeError, match="client has been closed"):
        client.get("http://127.0.0.1:8000/")
    assert client.is_closed


def test_client_state_closed_after_exception_inside_context_manager() -> None:
    def failing_response_hook(response: httpx.Response) -> None:
        raise ResponseHookFailure("hook blew up")

    client = httpx.Client(
        event_hooks={"request": [], "response": [failing_response_hook]},
        transport=httpx.MockTransport(app),
    )
    assert not client.is_closed

    with client:
        with pytest.raises(ResponseHookFailure):
            client.get("http://127.0.0.1:8000/")
        assert not client.is_closed

    assert client.is_closed
    with pytest.raises(RuntimeError, match="client has been closed"):
        client.get("http://127.0.0.1:8000/")


@pytest.mark.anyio
async def test_async_closed_client_rejects_send_and_stays_closed() -> None:
    client = httpx.AsyncClient(transport=httpx.MockTransport(app))
    await client.aclose()

    assert client.is_closed
    with pytest.raises(RuntimeError, match="client has been closed"):
        await client.get("http://127.0.0.1:8000/")
    assert client.is_closed


def test_response_returned_in_stream_mode_is_open_until_context_exits() -> None:
    with httpx.Client(transport=httpx.MockTransport(app)) as client:
        with client.stream("GET", "http://127.0.0.1:8000/") as response:
            assert not response.is_closed
            chunks = list(response.iter_bytes())
        assert response.is_closed

    assert b"".join(chunks) == b"hello"
