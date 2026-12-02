"""
Contract tests for the cross-origin redirect header policy.

These tests pin the observable behaviour required by the redirect stripping
contract:

* across hosts and across schemes, sensitive request headers
  (``Authorization``, ``Cookie``, ``Proxy-Authorization``) are stripped
  according to the shared policy, while safe headers are preserved;
* same-origin redirects keep credentials and the cookie-jar flow;
* the manually driven ``Response.next_request`` chain applies the same policy;
* redirect loops and relative / malformed ``Location`` headers remain
  diagnosable, and the redirect response is closed on the error boundary;
* the sync and async client chains behave identically.
"""

from __future__ import annotations

import pytest

import httpx
from httpx._redirects import (
    origin_key,
    redirect_origin_changed,
    strip_sensitive_headers,
)

SAFE_HEADERS = {
    "X-Safe-Header": "keep-me",
    "X-Trace-Id": "trace-001",
}

SENSITIVE_HEADERS = {
    "Authorization": "Bearer super-secret-token",
    "Cookie": "session=explicit-cookie-secret",
    "Proxy-Authorization": "Basic cHJveHk6cHJveHktc2VjcmV0",
}


def policy_handler(request: httpx.Request) -> httpx.Response:
    path = request.url.path

    if path == "/cross-host":
        return httpx.Response(
            303, headers={"location": "https://target.example.net/target"}
        )

    if path == "/cross-scheme-upgrade":
        # Same host, scheme changes http -> https (default ports).
        return httpx.Response(
            303, headers={"location": "https://origin.example.com/target"}
        )

    if path == "/cross-host-and-scheme":
        return httpx.Response(
            303, headers={"location": "https://target.example.net/target"}
        )

    if path == "/relative" or path.endswith("/relative"):
        return httpx.Response(303, headers={"location": "/target"})

    if path.endswith("/relative-up"):
        return httpx.Response(303, headers={"location": "../target"})

    if path == "/loop":
        return httpx.Response(303, headers={"location": "/loop"})

    if path == "/set-cookie-cross-origin":
        return httpx.Response(
            303,
            headers={
                "location": "https://target.example.net/target",
                "set-cookie": "origin_session=set-by-origin; Path=/",
            },
        )

    if path == "/bad-location":
        raw_location = "https://\U0001f607/".encode("utf-8")
        return httpx.Response(303, headers=[(b"location", raw_location)])

    if path == "/target" or path.endswith("/target"):
        return httpx.Response(
            200,
            json={"url": str(request.url), "headers": dict(request.headers)},
        )

    return httpx.Response(404, json={"path": path})


def _target_headers(response: httpx.Response) -> dict[str, str]:
    return {key.lower(): value for key, value in response.json()["headers"].items()}


# ---------------------------------------------------------------------------
# Policy unit tests
# ---------------------------------------------------------------------------


def test_origin_key_normalizes_scheme_host_and_default_ports():
    assert origin_key(httpx.URL("https://Example.COM/")) == (
        "https",
        "example.com",
        443,
    )
    assert origin_key(httpx.URL("http://example.com:80/")) == (
        "http",
        "example.com",
        80,
    )
    assert origin_key(httpx.URL("https://example.com:8443/")) == (
        "https",
        "example.com",
        8443,
    )


@pytest.mark.parametrize(
    "source,target,changed",
    [
        ("https://a.example.com/", "https://a.example.com/path", False),
        ("https://a.example.com:443/", "https://a.example.com/", False),
        ("http://a.example.com/", "http://a.example.com:80/", False),
        ("https://a.example.com/", "https://b.example.com/", True),  # host
        ("http://a.example.com/", "https://a.example.com/", True),  # scheme
        ("https://a.example.com/", "https://a.example.com:8443/", True),  # port
        ("http://a.example.com:8080/", "https://a.example.com:8443/", True),
    ],
)
def test_redirect_origin_changed_matrix(source, target, changed):
    assert redirect_origin_changed(httpx.URL(source), httpx.URL(target)) is changed


def test_strip_sensitive_headers_is_case_insensitive_and_complete():
    headers = httpx.Headers(
        [
            ("Authorization", "one"),
            ("AUTHORIZATION", "two"),
            ("Cookie", "c=1"),
            ("proxy-authorization", "p=1"),
            ("X-Safe", "kept"),
        ]
    )
    removed = strip_sensitive_headers(headers)

    assert sorted(removed) == ["authorization", "cookie", "proxy-authorization"]
    assert "authorization" not in headers
    assert "cookie" not in headers
    assert "proxy-authorization" not in headers
    assert headers["X-Safe"] == "kept"


# ---------------------------------------------------------------------------
# Sync end-to-end contract
# ---------------------------------------------------------------------------


def test_cross_host_redirect_strips_sensitive_headers_and_keeps_safe():
    client = httpx.Client(transport=httpx.MockTransport(policy_handler))
    response = client.get(
        "https://origin.example.com/cross-host",
        headers={**SENSITIVE_HEADERS, **SAFE_HEADERS},
        follow_redirects=True,
    )

    assert response.status_code == 200
    assert response.url == "https://target.example.net/target"
    headers = _target_headers(response)

    assert "authorization" not in headers
    assert "cookie" not in headers
    assert "proxy-authorization" not in headers
    assert headers["x-safe-header"] == "keep-me"
    assert headers["x-trace-id"] == "trace-001"
    assert headers["host"] == "target.example.net"
    # Standard non-sensitive headers survive.
    assert headers["user-agent"].startswith("python-httpx/")
    client.close()


def test_cross_scheme_same_host_redirect_strips_sensitive_headers():
    client = httpx.Client(transport=httpx.MockTransport(policy_handler))
    response = client.get(
        "http://origin.example.com/cross-scheme-upgrade",
        headers={**SENSITIVE_HEADERS, **SAFE_HEADERS},
        follow_redirects=True,
    )

    assert response.status_code == 200
    assert response.url == "https://origin.example.com/target"
    headers = _target_headers(response)

    assert "authorization" not in headers
    assert "cookie" not in headers
    assert "proxy-authorization" not in headers
    assert headers["x-safe-header"] == "keep-me"
    assert headers["host"] == "origin.example.com"
    client.close()


def test_cross_host_and_cross_scheme_redirect_strips():
    client = httpx.Client(transport=httpx.MockTransport(policy_handler))
    response = client.get(
        "http://origin.example.com/cross-host-and-scheme",
        headers=SENSITIVE_HEADERS,
        follow_redirects=True,
    )

    assert response.status_code == 200
    headers = _target_headers(response)
    assert "authorization" not in headers
    assert "cookie" not in headers
    assert "proxy-authorization" not in headers
    client.close()


def test_same_origin_relative_redirect_keeps_authorization_and_safe_headers():
    client = httpx.Client(transport=httpx.MockTransport(policy_handler))
    response = client.get(
        "https://origin.example.com/relative",
        headers={"Authorization": "Bearer same-origin", **SAFE_HEADERS},
        follow_redirects=True,
    )

    assert response.status_code == 200
    assert response.url == "https://origin.example.com/target"
    headers = _target_headers(response)
    assert headers["authorization"] == "Bearer same-origin"
    assert headers["x-safe-header"] == "keep-me"
    client.close()


def test_relative_location_with_dot_segment_resolves_and_stays_diagnosable():
    client = httpx.Client(transport=httpx.MockTransport(policy_handler))
    response = client.get(
        "https://origin.example.com/a/b/relative-up",
        follow_redirects=True,
    )
    assert response.status_code == 200
    assert response.url == "https://origin.example.com/a/target"
    assert len(response.history) == 1
    assert response.history[0].headers["location"] == "../target"
    client.close()


def test_client_cookies_do_not_cross_origin_on_redirect():
    client = httpx.Client(
        cookies={"client_session": "client-default-secret"},
        transport=httpx.MockTransport(policy_handler),
    )
    response = client.get(
        "https://origin.example.com/cross-host", follow_redirects=True
    )

    assert response.status_code == 200
    headers = _target_headers(response)
    assert "cookie" not in headers
    client.close()


def test_client_cookies_are_reattached_on_same_origin_redirect():
    client = httpx.Client(
        cookies={"client_session": "same-origin-value"},
        transport=httpx.MockTransport(policy_handler),
    )
    response = client.get("https://origin.example.com/relative", follow_redirects=True)

    assert response.status_code == 200
    headers = _target_headers(response)
    assert headers["cookie"] == "client_session=same-origin-value"
    client.close()


def test_set_cookie_from_redirect_origin_is_not_sent_cross_origin():
    client = httpx.Client(transport=httpx.MockTransport(policy_handler))
    response = client.get(
        "https://origin.example.com/set-cookie-cross-origin",
        follow_redirects=True,
    )

    assert response.status_code == 200
    headers = _target_headers(response)
    assert "cookie" not in headers
    # The cookie was still persisted into the client jar for its own origin.
    assert client.cookies.get("origin_session", domain="origin.example.com") == (
        "set-by-origin"
    )
    client.close()


def test_next_request_applies_same_policy_when_not_following():
    client = httpx.Client(transport=httpx.MockTransport(policy_handler))
    request = client.build_request(
        "GET",
        "https://origin.example.com/cross-host",
        headers={**SENSITIVE_HEADERS, **SAFE_HEADERS},
    )
    response = client.send(request, follow_redirects=False)

    assert response.status_code == 303
    assert response.next_request is not None
    next_headers = {k.lower(): v for k, v in response.next_request.headers.items()}
    assert "authorization" not in next_headers
    assert "cookie" not in next_headers
    assert "proxy-authorization" not in next_headers
    assert next_headers["x-safe-header"] == "keep-me"
    assert next_headers["host"] == "target.example.net"

    # Driving the prepared next request through the same client yields the
    # target response with the policy already applied.
    target = client.send(response.next_request, follow_redirects=False)
    assert target.status_code == 200
    assert _target_headers(target)["x-safe-header"] == "keep-me"
    client.close()


def test_redirect_loop_still_raises_diagnostic_too_many_redirects():
    client = httpx.Client(
        transport=httpx.MockTransport(policy_handler), max_redirects=3
    )
    with pytest.raises(httpx.TooManyRedirects) as exc_info:
        client.get("https://origin.example.com/loop", follow_redirects=True)

    assert "Exceeded maximum allowed redirects" in str(exc_info.value)
    assert exc_info.value.request.url.path == "/loop"
    client.close()


def test_invalid_location_still_raises_remote_protocol_error_with_request():
    captured: list[httpx.Response] = []

    def handler(request: httpx.Request) -> httpx.Response:
        response = policy_handler(request)
        if request.url.path == "/bad-location":
            captured.append(response)
        return response

    client = httpx.Client(transport=httpx.MockTransport(handler))
    with pytest.raises(httpx.RemoteProtocolError) as exc_info:
        client.get("https://origin.example.com/bad-location", follow_redirects=True)

    # The error stays associated with the request that produced the bad
    # redirect, and the redirect response is closed at the error boundary.
    assert exc_info.value.request.url.path == "/bad-location"
    assert len(captured) == 1
    assert captured[0].is_closed is True
    client.close()


# ---------------------------------------------------------------------------
# Async parity
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_async_cross_origin_policy_matches_sync():
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(policy_handler)
    ) as client:
        response = await client.get(
            "https://origin.example.com/cross-host",
            headers={**SENSITIVE_HEADERS, **SAFE_HEADERS},
            follow_redirects=True,
        )
        assert response.status_code == 200
        headers = _target_headers(response)
        assert "authorization" not in headers
        assert "cookie" not in headers
        assert "proxy-authorization" not in headers
        assert headers["x-safe-header"] == "keep-me"


@pytest.mark.anyio
async def test_async_cross_scheme_upgrade_strips_sensitive_headers():
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(policy_handler)
    ) as client:
        response = await client.get(
            "http://origin.example.com/cross-scheme-upgrade",
            headers=SENSITIVE_HEADERS,
            follow_redirects=True,
        )
        assert response.status_code == 200
        headers = _target_headers(response)
        assert "authorization" not in headers
        assert "cookie" not in headers
        assert "proxy-authorization" not in headers


@pytest.mark.anyio
async def test_async_next_request_applies_same_policy():
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(policy_handler)
    ) as client:
        request = client.build_request(
            "GET",
            "https://origin.example.com/cross-host",
            headers=SENSITIVE_HEADERS,
        )
        response = await client.send(request, follow_redirects=False)
        assert response.next_request is not None
        next_headers = {k.lower(): v for k, v in response.next_request.headers.items()}
        assert "authorization" not in next_headers
        assert "cookie" not in next_headers
        assert "proxy-authorization" not in next_headers
