"""Systematic observation of redirect header policy in current httpx."""
import httpx


def handler(request: httpx.Request) -> httpx.Response:
    p = request.url.path
    if p == "/start":
        loc = request.headers.get("x-redirect-to", "/target")
        return httpx.Response(303, headers={"location": loc})
    if p == "/target":
        return httpx.Response(200, json={
            "url": str(request.url),
            "headers": dict(request.headers),
        })
    if p == "/setcookie":
        return httpx.Response(303, headers={
            "location": "/start",
            "set-cookie": "jar_session=set-by-server; Path=/",
        })
    return httpx.Response(404, json={"path": p})


def observe(label, start_url, redirect_to, *, client_kwargs=None, get_kwargs=None):
    ck = client_kwargs or {}
    gk = dict(get_kwargs or {})
    headers = dict(gk.pop("headers", {}) or {})
    headers.setdefault("X-Redirect-To", redirect_to)
    client = httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=True, **ck)
    r = client.get(start_url, headers=headers, **gk)
    h = {k.lower(): v for k, v in r.json()["headers"].items()}
    print(f"\n### {label}")
    print(f"  start   : {start_url}")
    print(f"  redirect: {redirect_to}")
    print(f"  final   : {r.json()['url']}")
    print(f"  Authorization : {h.get('authorization', '— stripped —')!r}")
    print(f"  Cookie        : {h.get('cookie', '— absent —')!r}")
    print(f"  X-Safe-Header : {h.get('x-safe-header', '— absent —')!r}")
    print(f"  X-Trace       : {h.get('x-trace', '— absent —')!r}")
    print(f"  Host          : {h.get('host')!r}")
    client.close()
    return h


SAFE = {"X-Safe-Header": "keep-me", "X-Trace": "trace-abc"}
SENS = {"Authorization": "Bearer SECRET", "Cookie": "explicit=cookie-value"}

# A. cross-host, same scheme https->https
observe("A cross-host https->https (explicit Auth+Cookie+safe)",
        "https://a.example.com/start", "https://b.example.org/target",
        get_kwargs={"headers": {**SENS, **SAFE}})

# B. cross-scheme same host http->https default ports (current upgrade exception)
observe("B same-host http->https :80->:443 (explicit Auth+Cookie+safe)",
        "http://a.example.com/start", "https://a.example.com/target",
        get_kwargs={"headers": {**SENS, **SAFE}})

# C. cross-scheme + cross-host http->https
observe("C cross-host AND cross-scheme http://a.com -> https://b.org",
        "http://a.example.com/start", "https://b.example.org/target",
        get_kwargs={"headers": {**SENS, **SAFE}})

# D. same origin https->https (control: everything kept)
observe("D same-origin https->https (control)",
        "https://a.example.com/start", "https://a.example.com/target",
        get_kwargs={"headers": {**SENS, **SAFE}})

# E. same host scheme change with non-default ports
observe("E same-host http:8080->https:8443",
        "http://a.example.com:8080/start", "https://a.example.com:8443/target",
        get_kwargs={"headers": {**SENS, **SAFE}})

# F. client constructor cookies (domain-less) across cross-host redirect
observe("F Client(cookies={...}) cross-host redirect",
        "https://a.example.com/setcookie", "https://b.example.org/target",
        client_kwargs={"cookies": {"client_cookie": "constructor-value"}})

# G. per-request cookies= across cross-host redirect
observe("G per-request cookies= cross-host",
        "https://a.example.com/start", "https://b.example.org/target",
        get_kwargs={"cookies": {"req_cookie": "per-request-value"}})

# H. per-request cookies= SAME-origin redirect
observe("H per-request cookies= same-origin",
        "https://a.example.com/start", "https://a.example.com/target",
        get_kwargs={"cookies": {"req_cookie": "per-request-value"}})

# I. auth= tuple across cross-host (BasicAuth flow)
observe("I auth=(user,pass) cross-host",
        "https://a.example.com/start", "https://b.example.org/target",
        get_kwargs={"auth": ("user", "pass"), "headers": dict(SAFE)})

# J. custom sensitive-looking headers (e.g. Proxy-Authorization) cross-host
observe("J Proxy-Authorization + custom secret headers cross-host",
        "https://a.example.com/start", "https://b.example.org/target",
        get_kwargs={"headers": {"Proxy-Authorization": "Basic cHJveHk6cGFzcw==",
                                "X-API-Key": "api-key-secret", **SAFE}})
