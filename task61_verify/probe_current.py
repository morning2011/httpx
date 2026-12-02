"""Probe current redirect header-stripping behavior (baseline observation)."""
import json
import httpx


def make_handler(target_headers: dict | None = None):
    def handler(request: httpx.Request) -> httpx.Response:
        p = request.url.path
        if p == "/start":
            loc = request.headers.get("x-redirect-to", "/target")
            return httpx.Response(303, headers={"location": loc})
        if p == "/target":
            data = {
                "url": str(request.url),
                "headers": dict(request.headers),
                "cookie_header": request.headers.get("cookie"),
            }
            return httpx.Response(200, json=data)
        return httpx.Response(404)
    return handler


def run(label, url, **kw):
    client = httpx.Client(transport=httpx.MockTransport(make_handler()), **{k: v for k, v in kw.items() if k in ("cookies", "headers", "auth")})
    # configure redirect target via header
    r = client.get(url, headers=kw.get("headers"), follow_redirects=True)
    body = r.json()
    h = {k.lower(): v for k, v in body["headers"].items()}
    print(f"--- {label}")
    print("    final url :", body["url"])
    print("    auth      :", h.get("authorization", "<STRIPPED>"))
    print("    cookie    :", h.get("cookie", "<STRIPPED/ABSENT>"))
    print("    x-safe    :", h.get("x-safe-header", "<ABSENT>"))
    print("    host      :", h.get("host"))
    client.close()


# 1. cross-host https->https, explicit Authorization + explicit Cookie + safe header
run("cross-host https->https, explicit Auth+Cookie+X-Safe",
    "https://a.example.com/start",
    headers={"Authorization": "Bearer secret-token", "Cookie": "session=explicit-cookie",
             "X-Safe-Header": "keep-me", "X-Trace": "trace-1"})

# 2. cross-scheme same host http->https (default ports)
run("same-host http->https upgrade, explicit Auth+Cookie",
    "http://a.example.com/start",
    headers={"X-Redirect-To": "https://a.example.com/target",
             "Authorization": "Bearer upgrade-token", "Cookie": "session=upgrade-cookie",
             "X-Safe-Header": "keep-upgrade"})

# 3. cross-scheme same host but non-default ports http://8080 -> https://8443
run("same-host http:8080->https:8443, explicit Auth+Cookie",
    "http://a.example.com:8080/start",
    headers={"X-Redirect-To": "https://a.example.com:8443/target",
             "Authorization": "Bearer port-token", "Cookie": "session=port-cookie",
             "X-Safe-Header": "keep-port"})

# 4. cross-host with client cookie jar cookies scoped to origin
def jar_handler(request):
    if request.url.path == "/login":
        return httpx.Response(303, headers={"location": "/start",
            "set-cookie": "jar_session=from-set-cookie; Path=/"})
    if request.url.path == "/start":
        return httpx.Response(303, headers={"location": "https://b.example.com/target"})
    return httpx.Response(200, json={"url": str(request.url), "headers": dict(request.headers)})

client = httpx.Client(transport=httpx.MockTransport(jar_handler), follow_redirects=True,
                     cookies={"client_cookie": "constructor-value"})
r = client.get("https://a.example.com/login")
# login -> /start (same host) -> b.example.com/target
print("--- jar cookies: a.example.com login then cross-host to b.example.com")
print("    history urls:", [str(x.url) for x in r.history])
h = {k.lower(): v for k, v in r.json()["headers"].items()}
print("    final url :", r.json()["url"])
print("    cookie    :", h.get("cookie", "<ABSENT>"))
client.close()

# 5. per-request cookies= on cross-host redirect
client = httpx.Client(transport=httpx.MockTransport(make_handler()))
r = client.get("https://a.example.com/start",
               cookies={"req_cookie": "per-request-value"},
               headers={"X-Redirect-To": "https://b.example.com/target"},
               follow_redirects=True)
h = {k.lower(): v for k, v in r.json()["headers"].items()}
print("--- per-request cookies= cross-host")
print("    final url :", r.json()["url"])
print("    cookie    :", h.get("cookie", "<ABSENT>"))
client.close()
