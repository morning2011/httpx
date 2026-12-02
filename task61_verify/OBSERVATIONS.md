# 交付观察记录：重定向中 Authorization 与 Cookie 的跨源剥离（标记：戌）

> 任务：`0061-httpx-6-a9af540b`（httpx 0.29.0，基线提交 `e347fb5`）
> 契约（任务原文可观察结果）：**跨主机和跨 scheme 重定向时敏感请求头应按策略剥离并保留安全头；循环重定向和相对 Location 仍可诊断。**
> 交付尾注标记：**戌**

## 1. 基线问题（修改前实测）

基线代码的重定向头策略内联在 `httpx/_client.py::BaseClient._redirect_headers` 中，存在四处与契约不符或不一致的行为：

| # | 场景 | 基线可观察行为（证据见 `evidence-before-*.txt`） |
|---|------|--------------------------------------------------|
| 1 | 同主机 `http://` → `https://`（默认 80/443）跨 scheme 升级 | `Authorization: 'Bearer SECRET'` **被保留**（旧 `_is_https_redirect` 豁免），与“跨 scheme 应剥离”的契约冲突 |
| 2 | 跨主机重定向携带 `Proxy-Authorization` | 该敏感头**原样到达目标**（真实 socket 实验中回显 `Basic cmVhbDpzZWNyZXQ=`）；2026 年 redirect 凭据泄漏审计亦点名 httpx 保留该头 |
| 3 | `Client(cookies={"client_session": ...})` 跨主机重定向 | Cookie **泄漏到新源**：回显 `cookie='client_session=jar-secret'`。根因：构造期 cookie 以 `domain="" / domain_specified=False` 进入 `CookieJar`，`http.cookiejar` 会把它附加到任意主机；而 `_build_redirect_request` 每次都用 `Cookies(self.cookies)` 重建重定向请求 |
| 4 | 策略分散、无单一跨模块入口 | 源比较（`_same_origin`）、升级豁免（`_is_https_redirect`）、剥离动作（仅 `Authorization`）、Cookie 无条件 pop + jar 重建全部内联在 `_client.py`；sync/async 虽共用 `_build_redirect_request`，但策略本身没有可复用、可单测的跨模块实现 |

基线真实服务器实验 `evidence-before-e2e.txt`：**7 个场景仅 2 个通过**（相对 Location 同源源保留凭据、循环抛 `TooManyRedirects` 本来就正确）。

## 2. 修改内容

### 2.1 新增策略模块 `httpx/_redirects.py`（跨模块单一事实源）

- `SENSITIVE_REDIRECT_HEADERS = frozenset({"authorization", "cookie", "proxy-authorization"})`：按策略剥离的敏感请求头集合（大小写不敏感）。
- `origin_key(url)`：RFC 6454 源三元组 `(scheme, host, port)`，scheme/host 小写化、默认端口归一化（`http=80`、`https=443`），因此 `HTTPS://EXAMPLE.COM:443` 与 `https://example.com` 同源。
- `is_same_origin(source, target)` / `redirect_origin_changed(source, target)`：源比较，覆盖**跨主机、跨 scheme、跨端口**三类边界。新策略不再对同主机 http→https 升级做豁免——scheme 是源的组成部分，跨 scheme 即跨源。
- `strip_sensitive_headers(headers)`：一次性移除全部敏感头的所有原始值（`Headers.__delitem__` 删全部重复项），返回被移除的头名列表供诊断日志使用（只记头名，不记值）。

### 2.2 `httpx/_client.py`（相关入口与调用链）

- 删除私有辅助 `_is_https_redirect` / `_port_or_default` / `_same_origin`，改为从 `._redirects` 导入策略函数。
- `BaseClient._redirect_headers()`（sync `Client` 与 async `AsyncClient` 共用）：
  - 当 `redirect_origin_changed(request.url, url)` 为真时，调用 `strip_sensitive_headers` 按策略剥离敏感头，记录 `logger.debug("Stripped sensitive redirect header(s) ...")`，并把 `Host` 更新为目标 authority；
  - 方法降级为 GET 时仍剥离 `Content-Length` / `Transfer-Encoding`（不变）；
  - 仍无条件移除原始 `Cookie` 头（Cookie 改由 cookie store 决定，避免转发陈旧/显式 Cookie）。
- `BaseClient._build_redirect_request()`（自动跟随循环与 `Response.next_request` 手动驱动两条链路的共同入口）：
  - **跨源**：`cookies=None`，不再从客户端 jar 重新附加 Cookie，堵住域为空的默认 cookie 跨源泄漏；
  - **同源**：保持 `cookies=Cookies(self.cookies)`，登录 Set-Cookie → 同源重定向的持久化流程（`test_redirect_cookie_behavior`）行为不变。
- 异常/取消边界：sync `_send_handling_redirects` 与 async `_send_handling_redirects` 原有的 `try/except BaseException: response.close()/aclose(); raise` 保持不变；`_redirect_url` 对非法 Location 包装 `RemoteProtocolError(..., request=request)` 的诊断路径不变。策略函数为纯函数、不引入新的异常路径，因此 `CancelledError` 等 `BaseException` 边界仍会正确关闭响应。

### 2.3 文档与测试

- `docs/quickstart.md` 的 “Redirection and History” 增加策略说明：源定义、三类跨源触发、敏感头集合、安全头保留、Host 更新、Cookie jar 语义、循环与相对 Location 行为。
- 新增 `tests/client/test_redirect_policy.py`（26 个用例；3 个 async 用例在 **asyncio 与 trio 双后端**各跑一次，共 6 个 async 实例）：
  - 策略纯函数单测：`origin_key` 归一化、7 组源比较矩阵、大小写不敏感/重复头剥离；
  - sync 端到端（MockTransport）：跨主机、跨 scheme 同主机升级、跨主机+跨 scheme 三种边界下 Auth/Cookie/Proxy-Auth 被剥离而 `X-Safe-Header`/`X-Trace-Id`/`User-Agent` 保留、Host 正确；同源相对重定向保留 Authorization；`../target` 点段相对 Location 解析；客户端 cookie 跨源不泄漏 / 同源重新附加；跨源 Set-Cookie 不入目标请求但仍入本域 jar；`follow_redirects=False` 的 `response.next_request` 应用同一策略且可继续发送；循环抛带 request 上下文的 `TooManyRedirects`；非法 Location 抛 `RemoteProtocolError` 且关联 request、重定向响应在错误边界被 `close()`（`is_closed is True`）；
  - async（asyncio+trio）跨主机/跨 scheme/`next_request` 与 sync 一致。
- 更新两个钉住**旧豁免行为**的既有测试以匹配新契约：
  - `tests/client/test_headers.py::test_is_https_redirect` → `test_https_upgrade_redirect_strips_authorization`（断言升级时 Authorization 被剥离）；
  - `tests/client/test_redirects.py::test_same_domain_https_redirect_with_auth_header` → `test_same_domain_https_redirect_strips_auth_header`（断言目标回显无 `authorization`）。
- `.gitignore` 增加 `.venv*/`（任务验证用虚拟环境不入库）。

公开接口完全兼容：未改动 `httpx/__init__.py` 的 `__all__`，未新增/删除任何公开类或函数签名；`Client`/`AsyncClient` 构造参数与 `_redirect_headers`/`_build_redirect_request` 方法签名保持不变。

## 3. 可观察结果（完成后实测）

### 3.1 真实 socket 端到端（本地 HTTP + 信任 TLS 的 HTTPS 服务器，非 MockTransport）

脚本：`task61_verify/e2e_real_servers.py`；日志：`evidence-after-e2e.txt`（修复后 **7/7 PASS**）、`evidence-before-e2e.txt`（基线 **2/7 PASS**）。

| 场景 | 基线 | 修复后 |
|------|------|--------|
| sync 跨主机：Auth/Cookie/Proxy-Auth 剥离，`X-Safe-*` 保留 | ❌ Proxy-Auth 泄漏 | ✅ 三个敏感头均 `<stripped>`，`x-safe='safe-value'` |
| sync 跨 scheme `http://127.0.0.1:P_o` → `https://127.0.0.1:P_s`（真实 TLS） | ❌ Proxy-Auth 泄漏 | ✅ `final=https://127.0.0.1:32829/...`，三敏感头均剥离，安全头保留 |
| sync 相对 Location `/relative` → `/target`（同源） | ✅ Auth 保留、history=1、原始 Location 可诊断 | ✅ 不变：`auth='Bearer same-origin'` |
| sync `Client(cookies=...)` 跨主机 | ❌ `cookie='client_session=jar-secret'` | ✅ `cookie='<absent>'` |
| sync 循环重定向 | ✅ `TooManyRedirects`，`request_url=.../loop` | ✅ 不变（`max_redirects=4`） |
| async 跨主机（asyncio） | ❌ `sensitive_present=['proxy-authorization']` | ✅ `sensitive_present=[]` |
| async 跨 scheme（asyncio） | ❌ `sensitive_present=['proxy-authorization']` | ✅ `sensitive_present=[]` |

### 3.2 Mock 策略矩阵（`task61_verify/probe_matrix.py`）

日志：`evidence-before-matrix.txt` / `evidence-after-matrix.txt`。关键对照：

- 场景 B（同主机 `http://a.example.com` → `https://a.example.com` 默认端口）：
  - 基线：`Authorization : 'Bearer SECRET'`（保留）；
  - 修复后：`Authorization : '— stripped —'`。
- 场景 F（客户端构造 cookie 跨主机到 `b.example.org`）：
  - 基线：`Cookie : 'client_cookie=constructor-value'`（泄漏）；
  - 修复后：`Cookie : '— absent —'`。
- 跨主机 https→https、跨主机+跨 scheme、非默认端口、`auth=(user,pass)`、显式 Cookie 头：修复后敏感头全部剥离、`X-Safe-Header`/`X-Trace` 保留、`Host` 正确更新。
- 同源控制（https→https）：`Authorization` 保留、安全头保留。

### 3.3 契约测试的区分度（变异/回归门槛）

- 修复后：`pytest tests/client/test_redirect_policy.py` → **26 passed**（`evidence-after-contract.txt`，含 `[asyncio]`/`[trio]` 双后端）。
- 仅把 `httpx/_client.py` 等三个已跟踪文件临时 stash 回基线（保留新测试文件与新策略模块）运行同一契约文件：**11 failed, 15 passed**（`evidence-before-contract.txt`）——失败项正是新契约行为（跨 scheme 剥离、cookie 跨源不泄漏、Proxy-Authorization 剥离、`next_request` 策略等），证明测试对目标行为有区分力；循环、相对 Location、非法 Location、同源保留等“仍可诊断/兼容”用例在基线上即通过，属于保持性回归守卫。

### 3.4 全量测试与静态检查

使用项目对齐的依赖（`pytest==8.4.1`、`chardet==5.2.0`、`uvicorn==0.38.0`、`click==8.1.8`、`ruff==0.12.11`、`mypy==1.17.1`、`trio`、`anyio`、`trustme`）于任务虚拟环境 `.venv-task61/`：

- `pytest tests/`（含 `test_main.py`）：**1443 passed, 1 skipped**（`evidence-final-full-suite.txt`；唯一 skip 为 `test_auth.py:273` 的 netrc/Python≥3.11 条件跳过）。
- `ruff check httpx/ tests/client/test_redirect_policy.py ...`：All checks passed；`ruff format --check` 全部符合。
- `mypy httpx`：Success: no issues found in 24 source files。

> 说明：初次用未钉版本的环境跑全量时出现过 9 个与本改动无关的环境漂移失败（chardet 7 对 cp1252 探测变化、缺 socksio、uvicorn/click 新版本日志与弃用行为）；对齐 `requirements.txt` 钉版依赖后全部消失，且这些失败在修改前的基线运行中同样存在。

## 4. 任务要求逐条对照

1. **跨主机重定向敏感头按策略剥离、安全头保留** —— ✅ `redirect_origin_changed`（host 维度）+ `SENSITIVE_REDIRECT_HEADERS`；真实 socket 与 Mock 双重证据。
2. **跨 scheme 重定向同样剥离** —— ✅ 源三元组含 scheme；移除旧 http→https 豁免；新增同主机升级剥离测试（sync + asyncio + trio）。
3. **Authorization 与 Cookie 的跨源剥离** —— ✅ Authorization 策略化；Cookie 双保险（头复制层 pop + 跨源不重建 jar），修复域为空客户端 cookie 泄漏；同源 cookie 持久化流程不变。
4. **保留安全头** —— ✅ 仅移除策略集合内头，其余头原样复制；测试断言 `X-Safe-Header`、`X-Trace-Id`、`User-Agent` 到达目标。
5. **循环重定向仍可诊断** —— ✅ `TooManyRedirects` 消息与 `request` 上下文不变；真实服务器与单测均验证。
6. **相对 Location 仍可诊断** —— ✅ `_redirect_url` 的相对 join、`//host`、无 host 绝对形式、fragment 附加逻辑未改；新增 `/target`、`../target` 用例；非法 Location 仍抛带 request 的 `RemoteProtocolError` 且响应在边界关闭。
7. **公开接口兼容** —— ✅ `__all__`/公开签名/构造参数未变；全量 1443 测试通过。
8. **异常或取消边界正确** —— ✅ 未新增抛出路径；既有 `except BaseException` 关闭逻辑覆盖 `RemoteProtocolError` 与 `CancelledError`；新增错误边界 `is_closed` 断言。
9. **相关调用链一致** —— ✅ sync `Client`、async `AsyncClient`、`Response.next_request` 手动链全部经由同一个 `BaseClient._build_redirect_request` → `_redirect_headers` → `httpx._redirects` 策略；async 双后端测试通过。

## 5. 复现方式

```bash
cd /srv/fb2/morning2011/0061-httpx-6-a9af540b
python3 -m venv .venv-task61
.venv-task61/bin/pip install -e ".[http2,cli,socks]" pytest==8.4.1 anyio trio trustme chardet==5.2.0 uvicorn==0.38.0 "click==8.1.8" socksio ruff==0.12.11 mypy==1.17.1
# 契约测试
SSLKEYLOGFILE= .venv-task61/bin/python -m pytest tests/client/test_redirect_policy.py tests/client/test_redirects.py tests/client/test_headers.py -q
# 真实 socket 观察实验
SSLKEYLOGFILE= .venv-task61/bin/python task61_verify/e2e_real_servers.py
# 全量
SSLKEYLOGFILE= .venv-task61/bin/python -m pytest tests/ -q
```

## 6. 变更文件清单

- 新增：`httpx/_redirects.py`（策略模块）
- 修改：`httpx/_client.py`（入口接线、Cookie 跨源门控、诊断日志）
- 修改：`docs/quickstart.md`（策略文档）
- 新增：`tests/client/test_redirect_policy.py`（契约测试）
- 修改：`tests/client/test_redirects.py`、`tests/client/test_headers.py`（更新旧豁免断言）
- 修改：`.gitignore`（忽略任务 venv）
- 证据：`task61_verify/`（探针与真实服务器脚本、before/after 日志、本报告）

---

**交付尾注：重定向中 Authorization 与 Cookie 的跨源剥离，标记戌。**
