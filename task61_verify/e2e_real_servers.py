"""
Real-socket end-to-end observation for the redirect header policy.

Starts local origin/target HTTP(S) servers (no MockTransport) and drives the
real httpx sync and async client stacks through actual redirects. Prints the
observable result of every contract scenario and exits non-zero if any
assertion fails.

Run with the task venv:
    .venv-task61/bin/python task61_verify/e2e_real_servers.py
"""

from __future__ import annotations

import asyncio
import json
import ssl
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import trustme

import httpx

RESULTS: list[tuple[str, bool, str]] = []


def record(name: str, ok: bool, detail: str) -> None:
    RESULTS.append((name, ok, detail))
    print(f"[{'PASS' if ok else 'FAIL'}] {name}\n       {detail}")


def make_handler(
    *,
    origin_port: int | None = None,
    target_http_port: int | None = None,
    target_https_port: int | None = None,
    echo: bool = False,
):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args):  # silence uvicorn-style noise
            pass

        def _send_json(self, payload: dict, status: int = 200) -> None:
            body = json.dumps(payload).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _redirect(self, location: str) -> None:
            body = b""
            self.send_response(303)
            self.send_header("Location", location)
            self.send_header("Content-Length", "0")
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:  # noqa: N802
            path = self.path.split("?", 1)[0]

            if path == "/target":
                headers = {k.lower(): v for k, v in self.headers.items()}
                self._send_json({"url": f"{self.server.scheme}://{self.host_header()}{self.path}",
                                 "headers": headers})
                return

            if path == "/cross-host":
                self._redirect(f"http://127.0.0.1:{target_http_port}/target?case=cross-host")
                return

            if path == "/cross-scheme":
                self._redirect(
                    f"https://127.0.0.1:{target_https_port}/target?case=cross-scheme"
                )
                return

            if path == "/relative":
                self._redirect("/target?case=relative")
                return

            if path == "/loop":
                self._redirect("/loop")
                return

            self._send_json({"error": "not found", "path": path}, status=404)

        def host_header(self) -> str:
            return self.headers.get("Host", "")

    return Handler


def start_server(handler, *, use_tls: bool = False, tls_dir: Path | None = None):
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    server.scheme = "https" if use_tls else "http"  # type: ignore[attr-defined]
    if use_tls:
        assert tls_dir is not None
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(
            certfile=str(tls_dir / "cert.pem"),
            keyfile=str(tls_dir / "key.pem"),
        )
        server.socket = ctx.wrap_socket(server.socket, server_side=True)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server


def headers_of(response: httpx.Response) -> dict[str, str]:
    return {k.lower(): v for k, v in response.json()["headers"].items()}


SENS = {
    "Authorization": "Bearer real-socket-secret",
    "Cookie": "session=real-cookie-secret",
    "Proxy-Authorization": "Basic cmVhbDpzZWNyZXQ=",
}
SAFE = {"X-Safe-Header": "safe-value", "X-Trace-Id": "trace-real-001"}


def sync_scenarios(ca_pem: str) -> None:
    # --- cross-host (plain HTTP, different port = different origin) ---
    with httpx.Client(follow_redirects=True, timeout=10) as client:
        r = client.get(
            f"http://127.0.0.1:{ORIGIN_PORT}/cross-host",
            headers={**SENS, **SAFE},
        )
        h = headers_of(r)
        ok = (
            r.status_code == 200
            and "authorization" not in h
            and "cookie" not in h
            and "proxy-authorization" not in h
            and h.get("x-safe-header") == "safe-value"
            and h.get("x-trace-id") == "trace-real-001"
        )
        record(
            "sync cross-host strips Auth/Cookie/Proxy-Auth, keeps safe headers",
            ok,
            f"final={r.url} auth={h.get('authorization', '<stripped>')!r} "
            f"cookie={h.get('cookie', '<stripped>')!r} "
            f"proxy-auth={h.get('proxy-authorization', '<stripped>')!r} "
            f"x-safe={h.get('x-safe-header')!r}",
        )

    # --- cross-scheme http -> https same host (real TLS) ---
    with httpx.Client(follow_redirects=True, verify=ca_pem, timeout=10) as client:
        r = client.get(
            f"http://127.0.0.1:{ORIGIN_PORT}/cross-scheme",
            headers={**SENS, **SAFE},
        )
        h = headers_of(r)
        ok = (
            r.status_code == 200
            and str(r.url).startswith("https://127.0.0.1:")
            and "authorization" not in h
            and "cookie" not in h
            and "proxy-authorization" not in h
            and h.get("x-safe-header") == "safe-value"
        )
        record(
            "sync cross-scheme http->https strips sensitive headers, keeps safe",
            ok,
            f"final={r.url} auth={h.get('authorization', '<stripped>')!r} "
            f"cookie={h.get('cookie', '<stripped>')!r} "
            f"x-safe={h.get('x-safe-header')!r}",
        )

    # --- relative Location stays same-origin: credentials preserved ---
    with httpx.Client(follow_redirects=True, timeout=10) as client:
        r = client.get(
            f"http://127.0.0.1:{ORIGIN_PORT}/relative",
            headers={"Authorization": "Bearer same-origin", **SAFE},
        )
        h = headers_of(r)
        ok = (
            r.status_code == 200
            and h.get("authorization") == "Bearer same-origin"
            and h.get("x-safe-header") == "safe-value"
            and len(r.history) == 1
            and r.history[0].headers["location"] == "/target?case=relative"
        )
        record(
            "sync relative Location resolves on same origin and keeps credentials",
            ok,
            f"final={r.url} auth={h.get('authorization')!r} history={len(r.history)}",
        )

    # --- client jar cookies do not leak across hosts ---
    with httpx.Client(
        cookies={"client_session": "jar-secret"}, follow_redirects=True, timeout=10
    ) as client:
        r = client.get(f"http://127.0.0.1:{ORIGIN_PORT}/cross-host")
        h = headers_of(r)
        ok = r.status_code == 200 and "cookie" not in h
        record(
            "sync client cookies are stripped on cross-host redirect",
            ok,
            f"final={r.url} cookie={h.get('cookie', '<absent>')!r}",
        )

    # --- redirect loop remains diagnosable ---
    with httpx.Client(follow_redirects=True, max_redirects=4, timeout=10) as client:
        try:
            client.get(f"http://127.0.0.1:{ORIGIN_PORT}/loop")
            record("sync redirect loop raises TooManyRedirects", False, "no exception")
        except httpx.TooManyRedirects as exc:
            record(
                "sync redirect loop raises TooManyRedirects with request context",
                exc.request.url.path == "/loop",
                f"error={exc!r} request_url={exc.request.url}",
            )


async def async_scenarios(ca_pem: str) -> None:
    async with httpx.AsyncClient(follow_redirects=True, timeout=10) as client:
        r = await client.get(
            f"http://127.0.0.1:{ORIGIN_PORT}/cross-host",
            headers={**SENS, **SAFE},
        )
        h = headers_of(r)
        ok = (
            "authorization" not in h
            and "cookie" not in h
            and "proxy-authorization" not in h
            and h.get("x-safe-header") == "safe-value"
        )
        record(
            "async cross-host policy matches sync",
            ok,
            f"final={r.url} sensitive_present={[k for k in ('authorization','cookie','proxy-authorization') if k in h]} "
            f"x-safe={h.get('x-safe-header')!r}",
        )

    async with httpx.AsyncClient(
        follow_redirects=True, verify=ca_pem, timeout=10
    ) as client:
        r = await client.get(
            f"http://127.0.0.1:{ORIGIN_PORT}/cross-scheme",
            headers=SENS,
        )
        h = headers_of(r)
        ok = (
            str(r.url).startswith("https://")
            and "authorization" not in h
            and "cookie" not in h
            and "proxy-authorization" not in h
        )
        record(
            "async cross-scheme policy matches sync",
            ok,
            f"final={r.url} sensitive_present={[k for k in ('authorization','cookie','proxy-authorization') if k in h]}",
        )


def main() -> int:
    global ORIGIN_PORT, TARGET_HTTP_PORT, TARGET_HTTPS_PORT

    tmp = Path(tempfile.mkdtemp(prefix="task61-tls-"))
    ca = trustme.CA()
    cert = ca.issue_cert("127.0.0.1", "localhost")
    cert.private_key_pem.write_to_path(str(tmp / "key.pem"))
    cert.cert_chain_pems[0].write_to_path(str(tmp / "cert.pem"))
    ca_pem = str(tmp / "ca.pem")
    Path(ca_pem).write_bytes(ca.cert_pem.bytes())

    target_http = start_server(make_handler(echo=True))
    TARGET_HTTP_PORT = target_http.server_address[1]

    target_https = start_server(make_handler(echo=True), use_tls=True, tls_dir=tmp)
    TARGET_HTTPS_PORT = target_https.server_address[1]

    origin = start_server(
        make_handler(
            origin_port=None,
            target_http_port=TARGET_HTTP_PORT,
            target_https_port=TARGET_HTTPS_PORT,
        )
    )
    ORIGIN_PORT = origin.server_address[1]

    print(f"origin http  : 127.0.0.1:{ORIGIN_PORT}")
    print(f"target http  : 127.0.0.1:{TARGET_HTTP_PORT}")
    print(f"target https : 127.0.0.1:{TARGET_HTTPS_PORT} (TLS, trustme CA)")
    print("=" * 100)

    try:
        sync_scenarios(ca_pem)
        asyncio.run(async_scenarios(ca_pem))
    finally:
        for server in (origin, target_http, target_https):
            server.shutdown()
            server.server_close()

    print("=" * 100)
    passed = sum(1 for _, ok, _ in RESULTS if ok)
    print(f"TOTAL: {passed}/{len(RESULTS)} scenario(s) passed")
    return 0 if passed == len(RESULTS) else 1


ORIGIN_PORT = 0
TARGET_HTTP_PORT = 0
TARGET_HTTPS_PORT = 0


if __name__ == "__main__":
    raise SystemExit(main())
