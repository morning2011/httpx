"""
Redirect policy helpers.

This module is the single source of truth for the policy that HTTPX applies
when a request is followed through a redirect. Both the synchronous
(`httpx.Client`) and asynchronous (`httpx.AsyncClient`) redirect chains go
through `BaseClient._build_redirect_request`, so the rules defined here are
applied identically to:

* automatically followed redirects (``follow_redirects=True``),
* the manually driven ``Response.next_request`` entry point
  (``follow_redirects=False``), and
* the unit-level ``BaseClient._redirect_headers`` helper.

The policy is origin based. An origin is the tuple ``(scheme, host, port)``
with the default ports (``80`` for ``http``, ``443`` for ``https``) normalized.
Whenever a redirect targets a different origin, request headers that carry
credentials or other origin-bound secrets are stripped, while every other
("safe") header is preserved and copied onto the redirect request.
"""

from __future__ import annotations

import typing

from ._urls import URL

__all__ = [
    "SENSITIVE_REDIRECT_HEADERS",
    "origin_key",
    "is_same_origin",
    "redirect_origin_changed",
    "strip_sensitive_headers",
]

#: Lower-cased header names that must never be forwarded to a different
#: origin following a redirect.
#:
#: * ``authorization`` carries the credentials produced by the configured
#:   auth flow (basic/bearer/digest/...).
#: * ``cookie`` carries origin-bound session state. Cookie persistence is
#:   still handled separately through the client cookie jar, which re-attaches
#:   only cookies that match the redirect target.
#: * ``proxy-authorization`` carries credentials intended for a proxy and is
#:   likewise origin/proxy scoped.
SENSITIVE_REDIRECT_HEADERS: frozenset[str] = frozenset(
    {"authorization", "cookie", "proxy-authorization"}
)

_DEFAULT_PORTS: typing.Mapping[str, int] = {"http": 80, "https": 443}


def _default_port(scheme: str) -> int | None:
    return _DEFAULT_PORTS.get(scheme.lower())


def origin_key(url: URL) -> tuple[str, str, int | None]:
    """
    Return the RFC 6454 origin of ``url`` as ``(scheme, host, port)``.

    Scheme and host are lower-cased and default ports are normalized, so
    ``http://Example.COM:80/`` and ``http://example.com/`` compare equal.
    """
    scheme = url.scheme.lower()
    host = url.host.lower()
    port = url.port if url.port is not None else _default_port(scheme)
    return (scheme, host, port)


def is_same_origin(source: URL, target: URL) -> bool:
    """
    Return ``True`` if ``source`` and ``target`` share the same origin
    (scheme, host and port).
    """
    return origin_key(source) == origin_key(target)


def redirect_origin_changed(source: URL, target: URL) -> bool:
    """
    Return ``True`` if following a redirect from ``source`` to ``target``
    crosses an origin boundary (a different host, scheme, or port).
    """
    return not is_same_origin(source, target)


def strip_sensitive_headers(headers: typing.MutableMapping[str, str]) -> list[str]:
    """
    Remove every sensitive redirect header (case-insensitively) from
    ``headers``.

    Returns the lower-cased names of the headers that were actually removed,
    so callers can log or otherwise diagnose the policy decision without
    exposing header values.
    """
    removed: list[str] = []
    for name in SENSITIVE_REDIRECT_HEADERS:
        if name in headers:
            # ``Headers.pop`` removes all raw values for the given name.
            headers.pop(name, None)
            removed.append(name)
    return removed
