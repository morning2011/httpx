# 本地 ASGI/WSGI 传输的断开与后台任务 —— 技术分析报告

- 仓库：`/srv/fb2/morning2011/0073-httpx-9-87fc5a3a`（httpx，分支 `task/73`，基线提交 `e347fb5 Fix Python version in publish.yml (#3872)`，包版本 `0.29.0`）
- 主题：`httpx.ASGITransport` / `httpx.WSGITransport` 这两条**进程内应用传输**，在「客户端断开」「后台任务」「响应流结束」三个时点上的对象/状态生命周期，与真实网络传输（`httpx.HTTPTransport` / `AsyncHTTPTransport` → `httpcore` → TCP → 真实 ASGI/WSGI 服务器）的差异。
- 证据形式：仓库源码逐行定位（`file:line`）+ 可运行边界探针 `analysis/probe_lifecycle.py`（61 项断言全部通过，原始记录 `analysis/observations.txt`）+ 新增 pytest 边界用例 `tests/test_local_transport_lifecycle_boundary.py`（9 项全部通过；与既有 `tests/test_asgi.py`、`tests/test_wsgi.py` 合计 45 项全部通过）。
- 复现环境：Python 3.12.3；在仓库内创建了被 `.gitignore` 的 `venv-analysis/`（`uv venv` + `uv pip install -e ".[brotli,cli,http2,socks,zstd]" httpcore anyio pytest pytest-anyio trio uvicorn starlette trustme cryptography ruff==0.12.11`）。关键依赖版本：`httpcore 1.0.9`、`anyio 4.16.0`、`h11 0.16.0`、`uvicorn 0.55.0`、`starlette 1.10.0`、`trio 0.35.0`。

---

## 0. 结论速览

1. **本地传输没有「连接」对象，因此没有真正的客户端断开事件通道。** `ASGITransport` 不持有 socket/连接池；它在调用方的同一个 asyncio/trio 任务里 `await self.app(scope, receive, send)`（`httpx/_transports/asgi.py:170`）。客户端取消请求时，`CancelledError` 直接灌进应用协程；应用只有在「请求体已读完 **且** 响应已发完（`response_complete` 置位）之后再次调用 `receive()`」时，才会拿到一个**合成的** `{"type": "http.disconnect"}`（`asgi.py:137-139`）。若应用像真实长连接服务那样「先发响应头、然后等 `http.disconnect` 再发最终体」，在本地传输里会**永久阻塞**，只能靠外部取消打破（探针 A3、TRIO 实测）。
2. **真实网络路径的断开是带外的 socket 事件。** 客户端关闭/取消 → httpx 包装流 → httpcore 的 `PoolByteStream` → `HTTP11ConnectionByteStream.aclose()` → `AsyncHTTP11Connection._response_closed()` → 非 DONE 状态下 `aclose()` 关闭 TCP socket（`venv-analysis/.../httpcore/_async/http11.py:344-348,238-258`）。服务端 uvicorn 在 `connection_lost` 里置 `cycle.disconnected=True` 并唤醒 `message_event`，使应用的 `receive()` 返回 `http.disconnect`（`uvicorn/protocols/http/h11_impl.py:106-129,518-536`）。探针 B1（主动 `aclose`）与 B2（取消 `client.get`）都在约 1 ms 内观测到服务端收到 `http.disconnect` 并跑完清理。
3. **后台任务的时序被本地传输「join」了。** ASGI 框架（以 Starlette 为例）在发完最终 `http.response.body` 之后才 `await background()`（`starlette/responses.py:171-175`）；由于 `ASGITransport` 等整个 app 协程返回，后台任务必须在 `client.get` 返回**之前**跑完（探针 A6：后台睡眠 0.25 s，`client.get` 恰好 0.251 s 返回，顺序 `['bg-start','bg-end','client-return']`）。真实网络下最终字节已写入 socket，客户端读到完整响应即返回，服务器后台与客户端并发（探针 B3：客户端 0.016 s 返回，服务端后台 0.516 s 才结束）。
4. **两条本地路径的响应流形态不同。** ASGI 把所有 `send()` 的 body 块收集进 `body_parts`，构造一个一次性 `yield b"".join(self._body)` 的 `ASGIResponseStream`（`asgi.py:55-60,128,163-164,185`），其 `aclose` 是 `AsyncByteStream` 的空实现（`httpx/_types.py:113-114`）——响应对象返回时 app 早已结束，关闭流对 app 毫无作用。WSGI 则把 app 返回的可迭代对象包成 `WSGIByteStream` 懒迭代，但构造函数会通过 `_skip_leading_empty_chunks` **热切到第一个非空块**（`wsgi.py:22-33`）；`close()` 直接转发给 app 迭代器的 `close`（`wsgi.py:39-41`），早期关闭会在调用栈内同步抛出 `GeneratorExit`（探针 C1 实测）。
5. **WSGI 协议本身没有断开消息**；真实 WSGI 服务器（wsgiref）只能在写 socket 失败或响应迭代结束时调用迭代器 `close()`（`/usr/lib/python3.12/wsgiref/handlers.py:173-196`）。探针 C3 用「关闭后再放行大块写入」稳定复现了服务端生成器在 yield 点收到 `GeneratorExit`；而本地 `WSGITransport` 的 C1 把同一机制变成了 `response.close()` 同栈同步、确定性的传播。
6. **代价取舍明确**：本地路径零 socket/零序列化/零上下文切换、确定性强、适合测试，但代价是响应全缓冲（ASGI）、请求全缓冲（WSGI）、app 执行时间全额计入调用方延迟、无背压、**httpx 超时对本地传输完全无效**（超时只写入 `request.extensions["timeout"]`，由 httpcore 读取，`httpx/_client.py:584-591` vs `httpcore/_async/http11.py:141-142`；两个本地 transport 从不读 `extensions`）。网络路径有内核缓冲、h11 解析、连接池与异常映射成本，但提供真实流式/背压/超时/并发与真实断开语义。

---

## 1. 涉及的实现与共享流水线

### 1.1 三个传输实现

| 路径 | 文件 | 入口 | 流类型 |
|---|---|---|---|
| 本地 ASGI（异步） | `httpx/_transports/asgi.py`（188 行） | `ASGITransport.handle_async_request` (`asgi.py:99`) | `ASGIResponseStream(AsyncByteStream)` (`asgi.py:55`) |
| 本地 WSGI（同步） | `httpx/_transports/wsgi.py`（150 行） | `WSGITransport.handle_request` (`wsgi.py:91`) | `WSGIByteStream(SyncByteStream)` (`wsgi.py:30`) |
| 真实网络（同步/异步） | `httpx/_transports/default.py` | `HTTPTransport.handle_request` (`default.py:230`) / `AsyncHTTPTransport.handle_async_request` (`default.py:374`) | `ResponseStream` (`default.py:121`) / `AsyncResponseStream` (`default.py:265`)，内部是 httpcore 的 `PoolByteStream` → `HTTP11ConnectionByteStream` |

### 1.2 客户端共享的对象包装与 Response 状态机

无论哪种传输，`_send_single_request` 都会把传输返回的流再包一层「Bound」流，用于在关闭时设置 `response.elapsed`：

- 同步：`Client._send_single_request` 中 `response.stream = BoundSyncStream(response.stream, response=response, start=start)`（`httpx/_client.py:1019-1021`）；`BoundSyncStream.close()` 先写 `response.elapsed` 再委托内层 `close()`（`httpx/_client.py:156-159`）。
- 异步：`AsyncClient._send_single_request` 中 `response.stream = BoundAsyncStream(...)`（`httpx/_client.py:1734-1736`）；`BoundAsyncStream.aclose()` 同理（`httpx/_client.py:179-182`）。

`Response` 自身有两个状态位（`httpx/_models.py:543-544`）：

```python
self.is_closed = False
self.is_stream_consumed = False
```

迭代入口有严格守卫：`iter_raw()` 在已消费时抛 `StreamConsumed`、已关闭时抛 `StreamClosed`（`httpx/_models.py:939-944`）；正常迭代结束后**自动** `self.close()`（`httpx/_models.py:959`）。异步版对应 `aiter_raw()`（`httpx/_models.py:1043-1048,1063`）与 `aclose()`（`httpx/_models.py:1065-1076`）。`close()`/`aclose()` 用 `if not self.is_closed` 保证幂等（`httpx/_models.py:969-972,1073-1076`）。

客户端在三条路径上保证「异常时关闭响应」：

- 普通 `Client.send`：非流式时 `response.read()`，`except BaseException: response.close()`（`httpx/_client.py:920-928`）；`AsyncClient.send` 对应 `await response.aread()` 与 `await response.aclose()`（`httpx/_client.py:1635-1643`）。
- `client.stream(...)` 上下文：`finally: response.close()`（`httpx/_client.py:874-877`）/ `finally: await response.aclose()`（`httpx/_client.py:1589-1592`）。
- 鉴权/重定向层在替换或失败时也会关闭中间响应（`httpx/_client.py:958-959,997-999,1673-1675,1713-1715`）。

**关键推论**：对 ASGI 本地传输而言，这些关闭动作作用于一个「app 已经执行完毕、body 已在内存」的 `ASGIResponseStream`，因此整条关闭链没有任何 app 侧效果；真正能打断 app 的只有「取消 `handle_async_request` 所在任务」。

---

## 2. ASGITransport：对象与状态沿调用链的变化

### 2.1 进入 `handle_async_request` 时建立的状态

`asgi.py:99-130` 建立了一组被两个闭包共享的局部状态（等价于一个微型「连接周期」状态机）：

```python
assert isinstance(request.stream, AsyncByteStream)          # asgi.py:103
scope = { "type": "http", "asgi": {"version": "3.0"}, ... } # asgi.py:106-119
request_body_chunks = request.stream.__aiter__()            # asgi.py:122
request_complete = False                                    # asgi.py:123
status_code = None                                          # asgi.py:126
response_headers = None                                     # asgi.py:127
body_parts: list[bytes] = []                                # asgi.py:128
response_started = False                                    # asgi.py:129
response_complete = create_event()                          # asgi.py:130
```

注意三点：

- `scope["client"]` 是构造参数里的静态二元组，默认 `("127.0.0.1", 123)`（`asgi.py:92,117`）；`scope` 中没有任何 socket、端口连接或对端对象——它只是一个字典。
- `create_event()` 用 `sniffio` 判定运行库：trio 下返回 `trio.Event()`，否则 `asyncio.Event()`（`asgi.py:29-52`）。这是整个本地传输唯一的异步运行库适配点。
- `request_body_chunks` 直接复用客户端 `Request` 上的流对象。对 `content=b"..."`，它是 `ByteStream`（同时实现同步/异步迭代，`httpx/_content.py:31-39`）；对异步生成器内容则是 `AsyncIteratorByteStream`（`httpx/_content.py:67-89`）。**请求体的生产与 app 的消费在同一任务内交替推进，没有网络缓冲与流控。**

### 2.2 `receive()` 的状态迁移与「合成断开」的精确条件

`asgi.py:134-146`：

```python
async def receive() -> dict[str, typing.Any]:
    nonlocal request_complete
    if request_complete:
        await response_complete.wait()
        return {"type": "http.disconnect"}          # (A) 合成断开
    try:
        body = await request_body_chunks.__anext__()
    except StopAsyncIteration:
        request_complete = True
        return {"type": "http.request", "body": b"", "more_body": False}  # (B)
    return {"type": "http.request", "body": body, "more_body": True}      # (C)
```

状态迁移：

1. 第一次及后续拉取请求块：只要底层迭代器还有块，就走 (C)，且**无论该块是不是最后一块，`more_body` 一律硬编码为 `True`**（`asgi.py:146`）。探针 A2 实测 POST `b"abc"` 的消息序列第一条就是 `('http.request', b'abc', True)`。
2. 底层迭代器耗尽（`StopAsyncIteration`）：置 `request_complete=True`，补发一个空的、`more_body=False` 的终态请求消息 (B)。A2 实测第二条为 `('http.request', b'', False)`。
3. 此后任何 `receive()` 调用走 (A)：**先等待 `response_complete` 事件，再返回 `http.disconnect`**。`response_complete` 只在 `send()` 收到终态 body（`more_body=False`）时置位（`asgi.py:166-167`），或在 `raise_app_exceptions=False` 的异常兜底里置位（`asgi.py:175`）。

这与 ASGI 规范里「如果在响应发送之后调用 receive，应得到 disconnect」的那句话对应——仓库既有测试 `test_asgi_disconnect_after_response_complete`（`tests/test_asgi.py:184-215`）锁定的正是这个**响应完成之后**的合成断开。但它**不是**客户端关闭响应触发的：httpx 客户端在 `handle_async_request` 返回之前根本拿不到 `Response`，也就无从「关闭」。

由此产生一个关键边界（探针 A3 实测）：若 app 按真实服务器上的常见模式编写——`send(response.start)` 后循环 `await receive()` 等待 `http.disconnect`，收到后再发最终 body——则第三次 `receive()`（请求已耗尽）会阻塞在 `response_complete.wait()`，而 `response_complete` 又只能由 app 自己发最终 body 来置位 → **自死锁**。探针用 `timeout=httpx.Timeout(0.1)` 的客户端 + 外层看门狗等待 0.4 s（4 倍超时），请求任务仍未完成；随后探针 `task.cancel()`，app 在 `await response_complete.wait()` 处收到 `asyncio.CancelledError`，`finally` 执行，但**始终没有收到 `http.disconnect`**：

```
[A3] + 0.000s | response.start sent; parking in receive() waiting for disconnect
[A3] + 0.000s | receive -> http.request
[A3] + 0.000s | receive -> http.request
[A3] + 0.000s | app is parked. Waiting 0.4s (>4x the configured 0.1s httpx timeout)...
[CHECK PASS] A3 httpx timeout=0.1 does NOT fire for ASGITransport | request task still pending after 0.4s
[A3] + 0.401s | app raised CancelledError at its await point (no disconnect message)
[A3] + 0.401s | app finally block executed
[CHECK PASS] A3 app never received http.disconnect
[CHECK PASS] A3 app observed CancelledError instead
```

trio 后端同样成立（探针 TRIO，`trio.move_on_after(0.5)` 取消后 app 收到 `trio.Cancelled` 并执行 finally，`result == {'cancelled': True, 'cleanup': True, 'scope_cancelled': True}`），证明 `create_event()` 的后端适配不改变语义缺口。

### 2.3 `send()` 的状态迁移与缓冲

`asgi.py:148-167`：

- `http.response.start`：`assert not response_started`（重复 start 直接 AssertionError），记录 `status_code`、`response_headers`，置 `response_started=True`（`asgi.py:151-156`）。
- `http.response.body`：`assert not response_complete.is_set()`（响应完成后再发 body 直接 AssertionError，对应真实服务器 uvicorn 的 `RuntimeError("Unexpected ASGI message ... after response already completed.")`，`uvicorn/.../h11_impl.py:508-510`）；把非空 body 追加进 `body_parts`，但 **HEAD 请求不收集 body**（`asgi.py:163-164`）；`more_body=False` 时 `response_complete.set()`（`asgi.py:166-167`）。

然后 `await self.app(scope, receive, send)`（`asgi.py:170`）**完整等待 app 协程返回**。这意味着 app 在最终 `send` 之后执行的任何代码（包括 Starlette 的 `BackgroundTask`，见 §5.2）都在 `handle_async_request` 之内完成。

异常路径（`asgi.py:171-183`）：

```python
except Exception:
    if self.raise_app_exceptions:
        raise
    response_complete.set()
    if status_code is None: status_code = 500
    if response_headers is None: response_headers = {}
assert response_complete.is_set()
assert status_code is not None
assert response_headers is not None
```

注意 `except Exception` **不捕获 `CancelledError`**（Python 3.8+ 中 `CancelledError` 继承 `BaseException`），所以取消会穿透传输——这正是 A3/A4 观测到的传播方式。默认 `raise_app_exceptions=True` 时，即使异常发生在响应已发送之后（仓库既有 `raise_exc_after_response`，`tests/test_asgi.py:63-70`，测试 `test_asgi_exc_after_response` 断言 `client.get` 抛 `RuntimeError`，`tests/test_asgi.py:176-180`），调用方也拿不到 `Response`；`raise_app_exceptions=False` 时则吞掉异常并返回已缓冲的 200（若 start 已发）或合成 500。

### 2.4 返回的响应流是「已完成数据的视图」

```python
stream = ASGIResponseStream(body_parts)          # asgi.py:185
return Response(status_code, headers=response_headers, stream=stream)  # asgi.py:187
```

`ASGIResponseStream`（`asgi.py:55-60`）：

```python
class ASGIResponseStream(AsyncByteStream):
    def __init__(self, body: list[bytes]) -> None:
        self._body = body
    async def __aiter__(self) -> typing.AsyncIterator[bytes]:
        yield b"".join(self._body)
```

- 它把所有块**拼成一个 bytes 一次性 yield**；`aclose` 未覆写，继承 `AsyncByteStream.aclose` 的空实现（`httpx/_types.py:113-114`）。探针 A5 用 `inspect.getsource` 确认其源码就是 `pass` 语义，并验证 `type(inner).aclose is AsyncByteStream.aclose`。
- `Response(..., stream=...)` 走「transport 提供流」分支，不会自动读取（`httpx/_models.py:555-567`）。之后 `AsyncClient.send` 在非流式调用里执行 `await response.aread()`（`httpx/_client.py:1636-1637`），最终 `_content = b"".join([part async for part in self.aiter_bytes()])`（`httpx/_models.py:974-980`）。
- 因此内存中同时存在：`body_parts` 列表（被流持有）、`b"".join` 出的整包、以及 `Response._content`；峰值约为 body 的数倍。探针 A1 记录的对象链为 `Response.stream = BoundAsyncStream → ._stream = ASGIResponseStream → ._body == [b"chunk1-", b"chunk2"]`。

---

## 3. WSGITransport：对象与状态沿调用链的变化

### 3.1 请求先被全量读入内存

`wsgi.py:91-117`：

```python
def handle_request(self, request: Request) -> Response:
    request.read()                                              # wsgi.py:92
    wsgi_input = io.BytesIO(request.content)                    # wsgi.py:93
    ...
    environ = {
        "wsgi.version": (1, 0),
        "wsgi.input": wsgi_input,                             # wsgi.py:99
        "wsgi.errors": self.wsgi_errors or sys.stderr,        # wsgi.py:100
        "wsgi.multithread": True,                             # wsgi.py:101
        "wsgi.multiprocess": False,
        "wsgi.run_once": False,
        ...
    }
```

`Request.read()` 把同步流拼进 `request._content`，并在流不是 `ByteStream` 时把 `request.stream` 替换为 `ByteStream(self._content)` 以保证可重放（`httpx/_models.py:468-479`）。随后 `io.BytesIO(request.content)` 给 WSGI app 一个可 seek 的 `wsgi.input`。探针 C2 实测 app 内 `type(environ["wsgi.input"]).__name__ == "BytesIO"` 且 `.read() == b"abc"`。

值得记录的语义瑕疵：environ 声明 `wsgi.multithread: True`（`wsgi.py:101`），但 `WSGITransport` 本身**不创建任何线程**，app 调用与响应迭代都在调用线程内同步完成；这个标志只是按「WSGI 服务器通常多线程」的惯例填写。

请求头被翻译成 WSGI 的 `HTTP_*`/`CONTENT_TYPE`/`CONTENT_LENGTH`（`wsgi.py:113-117`）；`QUERY_STRING` 用 ascii 解码（`wsgi.py:107`）。

### 3.2 `start_response` 闭包与「热切首块」

`wsgi.py:119-136`：

```python
seen_status = None
seen_response_headers = None
seen_exc_info = None

def start_response(status, response_headers, exc_info=None):
    nonlocal seen_status, seen_response_headers, seen_exc_info
    seen_status = status
    seen_response_headers = response_headers
    seen_exc_info = exc_info
    return lambda _: None          # WSGI write() callable：空操作

result = self.app(environ, start_response)          # wsgi.py:134
stream = WSGIByteStream(result)                    # wsgi.py:136
```

这里有一个容易被忽略、但对生命周期至关重要的执行顺序：对于**生成器函数形式的 WSGI app**（仓库测试里的 `application_factory` 就是，`tests/test_wsgi.py:17-30`），调用 `self.app(environ, start_response)` 只返回生成器对象，函数体（包括 `start_response(...)`）一行都还没执行。真正驱动它的是 `WSGIByteStream.__init__` → `_skip_leading_empty_chunks`（`wsgi.py:22-33`）：

```python
def _skip_leading_empty_chunks(body):
    body = iter(body)
    for chunk in body:
        if chunk:
            return itertools.chain([chunk], body)   # 首个非空块被预取并缓存
    return []                                      # 全空则耗尽迭代器
```

构造函数同时保存原始结果的 `close`（`wsgi.py:30-33`）：

```python
class WSGIByteStream(SyncByteStream):
    def __init__(self, result):
        self._close = getattr(result, "close", None)
        self._result = _skip_leading_empty_chunks(result)
```

也就是说，**`handle_request` 返回之前，传输已经把 app 迭代器推进到了第一个非空 chunk**（并顺带执行了 `start_response`）；前导空块被丢弃（这是为兼容 `tests/test_wsgi.py:132-147` 那种 `[b"", b"", b"Some content", ...]`）。探针 C1 直接验证：`transport.handle_request(...)` 返回后、尚未调用任何 `response` 迭代时，app 生成器内的 `first_yield` 已为 `True`，且 `response.stream._close.__self__` 就是 app 的生成器对象。

随后的断言与异常重抛（`wsgi.py:138-149`）：

```python
assert seen_status is not None
assert seen_response_headers is not None
if seen_exc_info and seen_exc_info[0] and self.raise_app_exceptions:
    raise seen_exc_info[1]
status_code = int(seen_status.split()[0])
headers = [(key.encode("ascii"), value.encode("ascii")) for key, value in seen_response_headers]
return Response(status_code, headers=headers, stream=stream)
```

若 app 违反契约、从未调用 `start_response` 就返回 `[]`，这里直接抛 `AssertionError`（新增用例 `test_wsgi_app_that_never_calls_start_response_hits_transport_assert` 锁定）。`raise_exc` 类 app 通过 `start_response(status, headers, exc_info)` 传递异常信息，传输在构造 Response 前重抛原始异常（既有 `test_wsgi_exc`/`test_wsgi_http_error`，`tests/test_wsgi.py:118-129`）。

### 3.3 迭代与关闭：WSGI 断开语义的本地映射

`WSGIByteStream.__iter__` 只是逐块 `yield`（`wsgi.py:35-37`）；`close()` 转发给 app 结果的 `close`（`wsgi.py:39-41`）。对生成器而言，`generator.close()` 会在当前挂起的 `yield` 点抛出 `GeneratorExit`，使 `try/finally` 执行——这正是 PEP 3333 要求服务器在迭代提前终止时调用 `close()` 的机制。

完整读取路径：`Response.read()` → `iter_bytes()` → `iter_raw()` 遍历 `self.stream`（经 `BoundSyncStream` → `WSGIByteStream` → `chain`/生成器），耗尽后调用 `self.close()`（`httpx/_models.py:959`）→ `BoundSyncStream.close`（设置 elapsed，`httpx/_client.py:156-159`）→ `WSGIByteStream.close()` → `result.close()`。

提前关闭路径（探针 C1，经 `transport.handle_request` 直接驱动）：

```
[C1] + 0.000s | app body called start_response and returned generator
[C1] + 0.000s | generator executes up to first yield (driven by WSGIByteStream ctor)
[C1] + 0.000s | handle_request returned in 0.0000s; first_yield already happened=True
[CHECK PASS] C1 first chunk + start_response executed eagerly inside handle_request
[CHECK PASS] C1 WSGIByteStream.close is bound to the app generator's close
[CHECK PASS] C1 first iter_raw chunk is the prefetched chunk0 | b'chunk0'
[C1] + 0.000s | generator caught GeneratorExit
[C1] + 0.000s | generator finally ran
[CHECK PASS] C1 early close delivered GeneratorExit and ran finally synchronously | {'gen_exc': 'GeneratorExit', 'closed': True}
```

即：本地 WSGI 传输把「客户端断开」映射为**调用栈内同步、确定性的生成器关闭**。新增用例 `test_wsgi_close_forwards_to_custom_result_close` 还验证了非生成器结果只要带 `close` 也会被转发。

---

## 4. 真实网络传输的生命周期（对照基线）

探针在同一进程内用守护线程启动了两个真实服务器：uvicorn（`Config(app=..., lifespan="off", loop="asyncio", port=0, access_log=False)`，线程内 `server.run()`，端口由监听 socket 反查）承载原生 ASGI app；`wsgiref.simple_server.make_server(..., ThreadingMixIn)` 承载 WSGI app。客户端则使用**未修改的** `httpx.AsyncHTTPTransport()` / `httpx.HTTPTransport()`，因此走的是完整生产链路。

### 4.1 客户端链：从 `Response` 到 socket

`AsyncHTTPTransport.handle_async_request` 把 `request.stream` 与 `request.extensions`（含 `timeout` 字典）原样交给 httpcore（`httpx/_transports/default.py:381-394`）：

```python
req = httpcore.Request(..., content=request.stream, extensions=request.extensions)
resp = await self._pool.handle_async_request(req)
return Response(status_code=resp.status, headers=resp.headers,
                stream=AsyncResponseStream(resp.stream), extensions=resp.extensions)
```

探针 B1/C3 实测的流包装链（私有属性逐层下钻）为：

```
BoundAsyncStream -> AsyncResponseStream -> PoolByteStream -> HTTP11ConnectionByteStream
BoundSyncStream  -> ResponseStream      -> PoolByteStream -> HTTP11ConnectionByteStream
```

（`analysis/observations.txt` 中 B1-client 与 C3-client 的 `response stream chain:` 行。）

httpcore 侧关键事实（`httpcore 1.0.9`）：

- 请求体在 `_send_request_body` 中被 `async for chunk in request.stream` 迭代并写成 h11 `Data`，最后发 `EndOfMessage`（`httpcore/_async/http11.py:152-161`）；写超时取自 `request.extensions["timeout"]["write"]`（`http11.py:141-142,153-154,163-166`）。
- `handle_async_request` 在读完**响应头**后就返回 `Response(content=HTTP11ConnectionByteStream(self, request), ...)`（`httpcore/_async/http11.py:97-131`）——响应体还在 socket 上。
- 读体时 `_receive_event` 调用 `self._network_stream.read(64*1024, timeout=read_timeout)`（`httpcore/_async/http11.py:209-219`）；若服务器在响应中途断开且 h11 处于 `SEND_RESPONSE`，抛 `RemoteProtocolError("Server disconnected without sending a response.")`（`http11.py:229-231`）。
- 关闭链：`HTTP11ConnectionByteStream.aclose()`（`http11.py:344-348`）→ `AsyncHTTP11Connection._response_closed()`（`http11.py:238-250`）：若 h11 两端均 DONE，连接回到 IDLE 并 `start_next_cycle()` 供 keep-alive 复用；否则 `await self.aclose()` → `self._network_stream.aclose()` 关闭 TCP（`http11.py:254-258`）。池层 `PoolByteStream.aclose()` 还会把请求从池里移除并重新分配/关闭连接（`httpcore/_async/connection_pool.py:409-420`；同步版 `httpcore/_sync/connection_pool.py:409-419` 同构）。
- 流式迭代中异常也会先 `await self.aclose()` 再抛出（`http11.py:330-342`）；`httpx.AsyncResponseStream.__aiter__` 用 `map_httpcore_exceptions()` 把 httpcore 异常映射为 httpx 异常（`httpx/_transports/default.py:269-272,95-118`）。

### 4.2 服务端 ASGI（uvicorn）：断开是一等消息

uvicorn 的 h11 协议在收到请求事件时创建 `RequestResponseCycle` 并**用独立任务运行 ASGI app**（`uvicorn/protocols/http/h11_impl.py:236-256`）：

```python
self.cycle = RequestResponseCycle(..., message_event=asyncio.Event(), ...)
task = self.loop.create_task(self.cycle.run_asgi(app))
task.add_done_callback(self.tasks.discard)
self.tasks.add(task)
```

这与本地传输「app 内联在客户端任务里」形成根本对比：真实路径上客户端与服务端 app 是**不同线程/不同任务**，靠 socket + 事件协作。

断开检测与投递（`h11_impl.py:106-129` 与 `518-536`）：

```python
def connection_lost(self, exc):
    ...
    if self.cycle and not self.cycle.response_complete:
        self.cycle.disconnected = True          # 113-114
    ...
    if self.cycle is not None:
        self.cycle.message_event.set()          # 124 唤醒 receive()
    ...

async def receive(self):
    if not self.disconnected and not self.response_complete:
        await self.message_event.wait()         # 526-529
        self.message_event.clear()
    if self.disconnected or self.response_complete:
        return {"type": "http.disconnect"}      # 531-532
    message = {"type": "http.request", "body": bytes(self.body), "more_body": self.more_body}
    ...
```

请求数据到达时累积 body 并 `message_event.set()`（`h11_impl.py:258-264`）；`EndOfMessage` 置 `more_body=False`（`266-272`）；最终响应体发送后置 `response_complete=True` 并写 h11 `EndOfMessage`（`502-506`）。断开后 `send()` 直接 no-op（`455-456`）。`run_asgi` 捕获 app 异常：未发响应则补 500，已开始则 `transport.close()`（`405-431`）。

探针 B1 的观测（客户端读一个 chunk 后退出 `client.stream` → `response.aclose()`；以下取自最终 `analysis/observations.txt`，跨线程打印的同行竞态已按服务端干净 timeline 排序）：

```
[B1-client] + 0.154s | response stream chain: BoundAsyncStream -> AsyncResponseStream -> PoolByteStream -> HTTP11ConnectionByteStream
[B1-client] + 0.155s | read first raw chunk b'chunk0\n'
[B1-client] + 0.156s | stream context exited -> Response.aclose() -> chain aclose -> socket close
[NET-SRV/B1] server-side timeline (4 events):
    +  0.155s | sent first body chunk with more_body=True (response still open)
    +  0.155s | receive() -> http.request
    +  0.156s | receive() -> http.disconnect
    +  0.257s | disconnect cleanup work finished
[CHECK PASS] B1 chain Bound -> httpx AsyncResponseStream -> httpcore Pool -> h11 stream | BoundAsyncStream -> AsyncResponseStream -> PoolByteStream -> HTTP11ConnectionByteStream
[CHECK PASS] B1 server receive() observed http.disconnect | http.disconnect
[CHECK PASS] B1 uvicorn ran disconnect cleanup | disconnect_seen=True
```

B2 改为 `asyncio.create_task(client.get(...))` 后 `task.cancel()`：取消沿 `AsyncClient.send` 的 `except BaseException: await response.aclose()`（`httpx/_client.py:1641-1643`）收敛到同一条 socket 关闭链，服务端在同一时刻收到 disconnect（客户端 `CancelledError` 于 +0.215 s，服务端 `http.disconnect` 于 +0.216 s）。这说明**真实网络路径上「主动关流」与「任务取消」语义收敛**，而本地 ASGI 路径上两者都只能表现为 app 被取消（A3/A4）。

### 4.3 服务端 WSGI（wsgiref）：没有断开消息，只有迭代器关闭

wsgiref 的 `WSGIRequestHandler.handle` 构造 environ 后用 `ServerHandler` 执行 `handler.run(self.server.get_app())`（`/usr/lib/python3.12/wsgiref/simple_server.py:115-134`）。`BaseHandler.run` → `application(environ, start_response)` → `finish_response()`（`/usr/lib/python3.12/wsgiref/handlers.py:128-149,173-196`）：

```python
def finish_response(self):
    try:
        ...
        for data in self.result:
            self.write(data)
        self.finish_content()
    except:
        # Call close() on the iterable returned by the WSGI application
        if hasattr(self.result, 'close'):
            self.result.close()     # 189-190：写失败（如 BrokenPipe）时关闭迭代器
        raise
    else:
        self.close()                # 196：正常结束也关闭迭代器
```

`run` 对 `ConnectionAbortedError/BrokenPipeError/ConnectionResetError` 静默返回（`handlers.py:139-142`）；`BaseHandler.close` 再次调用 `self.result.close()`（`handlers.py:119-126`）。WSGI 规范因此只有「迭代器 `close()`」这一个断开传播点，没有等价于 `http.disconnect` 的消息。

探针 C3 用门控事件让服务端生成器在产出 `chunk0` 后停在 `next()` 内，客户端读到 `chunk0` 即关流，等待 0.3 s 后放行一个 512 KB 的大块（harness 把监听 socket 的 `SO_SNDBUF` 设为 4096，使对端已关闭时的大写确定性触发写错误）：

```
[C3-client] + 0.015s | response stream chain: BoundSyncStream -> ResponseStream -> PoolByteStream -> HTTP11ConnectionByteStream
[NET-SRV/C3] + 0.014s | wsgi generator: first next() -> yield b'chunk0'
[NET-SRV/C3] + 0.015s | wsgi generator: resumed after chunk0; parking on proceed gate
[C3-client] + 0.015s | client read b'chunk0'
[C3-client] + 0.015s | stream context exited -> socket closed by httpcore
[NET-SRV/C3] + 0.315s | proceed released; yielding a large second chunk
[NET-SRV/C3] + 0.315s | wsgi generator received GeneratorExit at yield point
[NET-SRV/C3] + 0.315s | wsgi generator finally/close executed
[C3-client] + 0.315s | server-side generator termination path: GeneratorExit
```

作为对照，第一次未加小发送缓冲/门控的运行里，服务端生成器在客户端关闭后仍把两个小块跑完并正常耗尽（finally 同样执行）——这恰好说明 WSGI 网络路径的断开传播是**协作式、时序相关**的：服务器通常要到下一次写或迭代结束才感知。而本地 `WSGITransport` 的 C1 把同一 `close()` 机制变成了同栈、即时、确定的 `GeneratorExit`。

---

## 5. 三个时点的生命周期对比（核心）

### 5.1 时点一：客户端断开

| 维度 | 本地 ASGI | 本地 WSGI | 真实网络（ASGI 服务器） | 真实网络（WSGI 服务器） |
|---|---|---|---|---|
| 断开的物理载体 | 无 | 无 | TCP socket（FIN/RST） | TCP socket |
| 客户端动作如何到达 app | 只能取消调用任务 → `CancelledError` 进入 app  await 点（`asgi.py:170` 无 shielding） | `response.close()` 同步调用链 → 生成器 `close()` | 关流/取消 → httpcore 关 socket（`http11.py:238-258`） | 同左 → 服务器写失败/收尾 |
| app 收到的信号 | 无 `http.disconnect`；仅在响应完成后的额外 `receive()` 才得合成 disconnect（`asgi.py:137-139`） | 无协议信号；生成器 yield 点收到 `GeneratorExit`（`wsgi.py:41`） | `receive()` 返回 `{"type":"http.disconnect"}`（`h11_impl.py:531-532`） | 迭代器 `close()` → `GeneratorExit`（`handlers.py:189-190,196`） |
| 等待断开的 app 能否正常推进 | 不能：响应完成前等待即死锁，需外部取消（A3/TRIO） | 不存在「等待」语义；生成器只在被拉取时推进 | 能：`connection_lost` 主动唤醒（B1 中 disconnect 比 cleanup 早 ~100 ms） | 取决于下一次写/迭代（C3 由门控+大写稳定触发） |
| 清理代码执行位置 | 客户端任务内、取消传播栈中（A3/A4 finally） | 调用线程、`response.close()` 栈内同步（C1） | 服务器独立任务内，可继续 `await` 清理（B1 cleanup 0.1 s 完成） | 服务器工作线程内（C3） |
| 超时能否兜底 | 不能（超时扩展被忽略，A3 实测 0.1 s 超时 0.4 s 未触发） | 不能（同步传输无超时包装） | 能：httpcore socket 读写超时（`http11.py:217-219` 等） | 同左（httpcore 客户端侧） |

边界测试对应：探针 A3/A4/TRIO（本地 ASGI 断开缺口与取消语义）、C1（本地 WSGI 同步关闭）、B1/B2（网络 ASGI 断开消息与取消收敛）、C3（网络 WSGI 迭代器关闭）；pytest 用例 `test_asgi_disconnect_wait_before_final_body_needs_cancellation`、`test_asgi_cancellation_reaches_app_as_cancelled_error`、`test_wsgi_eager_first_chunk_then_early_close_closes_generator`。

### 5.2 时点二：后台任务

后台任务有两种含义，必须分开：

**(a) 框架挂在响应上的后台任务（Starlette `BackgroundTask`）。** Starlette `Response.__call__` 的顺序是：发 `response.start` → 发最终 `response.body`（无 `more_body`）→ `await self.background()`（`starlette/responses.py:168-175`）；`BackgroundTasks` 顺序 await 每个任务，同步函数经 `run_in_threadpool`（`starlette/background.py:12-36`）。

- 本地 ASGI：`send` 最终体只置位 `response_complete` 并缓存字节；`ASGITransport` 仍在 `await self.app(...)`（`asgi.py:170`），所以 Starlette 的后台协程在 `handle_async_request` 返回前跑完，进而 `client.get` 的延迟**包含**后台时长。A6 实测（后台 `sleep(0.25)`）：

  ```
  [A6] + 0.000s | Starlette BackgroundTask started (post-send)
  [A6] + 0.251s | Starlette BackgroundTask ended
  [A6] + 0.251s | client.get returned after 0.251s text='ok'; order=['bg-start', 'bg-end', 'client-return']
  ```

  新增 pytest `test_asgi_app_and_background_run_before_response_is_returned` 用 0.05 s 后台锁定同一顺序。

- 真实网络 ASGI：uvicorn 的 `send` 写最终体时把 `EndOfMessage` 写入 socket 并置 `response_complete`（`h11_impl.py:502-506`），随后 app 协程继续跑后台；客户端 `aread` 读到 Content-Length/结束帧即返回，二者并发。B3 实测（服务端后台 `sleep(0.50)`）：

  ```
  [B3-client]   + 0.016s | client.get returned after 0.016s content=b'ok'
  [NET-SRV/B3] + 0.016s | final http.response.body handed to uvicorn send() (writes EndOfMessage)
  [NET-SRV/B3] + 0.517s | server background work finished
  [CHECK PASS] B3 client returns before server background finishes | client=0.016 bg_end=0.516
  ```

**(b) app 自发的游离任务（`asyncio.create_task` / 线程）。**

- 本地 ASGI（A7）：app 内 `asyncio.create_task(background())` 后立即返回，`client.get` 0.000 s 返回且不等待；任务挂在**调用方的事件循环**上，传输对象没有任何任务注册表（检查 `vars(ASGITransport)` 无 task 相关键）。探针随后 `await asyncio.sleep` 让它在同一循环跑完（0.301 s 完成）；另一个睡眠 10 s 的长任务在请求结束后仍 pending，由探针自己 cancel——证明传输既不跟踪也不 shield 它；若测试循环关闭，这类任务会被事件循环销毁并可能产生 pending-task 警告。
- 真实网络 ASGI：uvicorn 只把**周期任务** `cycle.run_asgi(app)` 登记进 `self.tasks`（`h11_impl.py:252-256`），app 内部 `create_task` 的游离任务同样不被服务器跟踪；区别在于服务器事件循环在守护线程里长寿运行，请求结束后游离任务通常能继续，直到服务器关闭。
- WSGI 两侧都没有后台协议：本地 `WSGITransport` 在调用线程内同步执行，app 想后台只能自己开线程；网络 wsgiref 同理（C4 实测自发线程 0.5 s 后结束，而 `client.get` 0.001 s 返回 `b'done'`）。

**代价/语义含义**：用 `ASGITransport` 做测试时，「响应已返回」等价于「app 及其框架后台全部完成」，断言时序更简单、无并发竞态；但这也意味着测试无法复现真实部署中「客户端已拿到响应、后台仍在跑」的竞态（例如后台写库失败、后台任务被服务器关闭打断），且慢后台会拖慢每个测试。

### 5.3 时点三：响应流结束

- **正常读完**：三条路径最终都会走到 `Response` 的自动关闭（`httpx/_models.py:959,1063`），但关闭的内涵不同：
  - 本地 ASGI：`ASGIResponseStream.__aiter__` 只 yield 一次 join 后的 bytes；迭代结束 → `Response.aclose()` → `BoundAsyncStream.aclose`（记 elapsed）→ `ASGIResponseStream.aclose`（基类空操作）。没有资源释放，`is_closed=True` 仅是状态位（A5）。
  - 本地 WSGI：迭代耗尽 `WSGIByteStream._result`（`chain` 或列表）后 → `WSGIByteStream.close()` → app 结果 `close()`；对生成器而言此时它已正常返回，`close()` 幂等；`finally` 在耗尽恢复时已执行（C2 实测 `generator finally ran on exhaustion/close`）。
  - 网络：迭代到 h11 `EndOfMessage` 后 `_response_closed` 见 DONE/DONE，连接归还池成为 IDLE keep-alive（`httpcore/_async/http11.py:240-248`）；随后 `PoolByteStream.aclose` 把请求移出池（`connection_pool.py:416-418`）。连接可被后续请求复用。
- **提前结束（break / 不读 / 显式 close）**：
  - 本地 ASGI：由于 app 在 Response 构造前已跑完，提前结束流**没有任何 app 侧后果**；`ASGIResponseStream` 也没有可关闭的迭代器。
  - 本地 WSGI：即时同步触发 app 迭代器 `close()`/`GeneratorExit`（C1）。
  - 网络 ASGI/WSGI：触发 socket 关闭与对端断开检测（B1/C3），连接不能复用（h11 状态非 DONE → `aclose()` 而非回池）。
- **流式 API 的假象**：`AsyncClient.stream(..., stream=True)` 只让 `send` 跳过 `aread()`（`httpx/_client.py:1635-1639`），但 `_send_single_request` 仍要 `await transport.handle_async_request`；对 ASGI 传输而言这一步已跑完整个 app（含后台）。A1 实测 `client.stream` 进入上下文耗时 0.201 s（正好是 app 内后台时长），随后 `aiter_raw()` 只得到 `[b'chunk1-chunk2']` 一个块。WSGI 的 `stream=True` 则不同：`handle_request` 只热切首块，其余块在用户迭代时才从生成器拉取，保留了真正的惰性。

---

## 6. 对象与状态沿调用链变化（时序视图）

### 6.1 本地 ASGI 正常请求（含 app 内后台）

```
AsyncClient.get
└─ build_request: Request.stream = ByteStream(body)          # _content 已在 Request.__init__ 读入 (_models.py:422-423)
└─ send → _set_timeout: request.extensions["timeout"]=...    # _client.py:584-591（ASGI transport 不读）
   └─ _send_single_request
      └─ ASGITransport.handle_async_request                  # asgi.py:99
         ├─ scope(dict) + 闭包状态: request_complete=F, response_started=F,
         │   status=None, headers=None, body_parts=[], response_complete=Event
         ├─ request_body_chunks = request.stream.__aiter__()
         ├─ await app(scope, receive, send)                  # asgi.py:170（同一任务）
         │   ├─ send(start) → status_code/response_headers/response_started=T
         │   ├─ receive()×N → 驱动 ByteStream；耗尽后 request_complete=T
         │   ├─ send(body,more_body=True) → body_parts.append
         │   ├─ send(body,more_body=False) → body_parts.append; response_complete.set()
         │   └─ app 继续执行后台 await sleep/...（仍在本调用内）
         ├─ assert response_complete / status / headers
         ├─ stream = ASGIResponseStream(body_parts)          # 持有同一 list
         └─ return Response(200, headers, stream=ASGIResponseStream)
      ├─ response.request = request
      └─ response.stream = BoundAsyncStream(ASGIResponseStream, response, t0)   # _client.py:1734
   └─ await response.aread()                                 # _client.py:1637
      └─ aiter_raw: is_stream_consumed=T → async for Bound → ASGIResponseStream
         │   yields b"".join(body_parts) 一次
         └─ 结束 → await response.aclose() → BoundAsyncStream.aclose 记 elapsed
                    → ASGIResponseStream.aclose = 基类空操作 → is_closed=T
   └─ return response（此时 app 与后台均已结束）
```

异常/取消变体：任务在 `await app` 内被取消 → `CancelledError` 穿透 `asgi.py:170`（不被 `except Exception` 捕获）→ 不产生 Response；客户端 `send` 中 `response` 尚未赋值，关闭逻辑不触发；app 自身的 `finally` 在取消栈中执行（A3/A4）。

### 6.2 本地 WSGI 早关请求

```
Client.stream("GET", "/")
└─ send(stream=True) → WSGITransport.handle_request           # wsgi.py:91
   ├─ request.read(); wsgi_input=BytesIO(request.content)
   ├─ environ(dict)
   ├─ start_response 闭包 → seen_status/seen_headers/seen_exc_info
   ├─ result = app(environ, start_response)                  # 生成器 app 此时未执行体
   ├─ stream = WSGIByteStream(result)
   │   ├─ self._close = result.close
   │   └─ _skip_leading_empty_chunks(result): iter(result) → next 驱动生成器
   │        → 执行 start_response(...)（seen_* 被赋值）→ 到首个非空 yield
   │        → 返回 chain([first_chunk], generator)
   ├─ asserts seen_status/headers
   └─ return Response → Client 包 BoundSyncStream
└─ 用户 next(response.iter_raw()) → ... → WSGIByteStream 产出预取的 chunk0
退出 stream 上下文 → response.close()                        # _client.py:877
└─ Response.close: is_closed=T → BoundSyncStream.close（记 elapsed）
   └─ WSGIByteStream.close → result.close()
      └─ 生成器在 yield chunk0 处收到 GeneratorExit → except/finally 同步执行（C1）
```

### 6.3 真实网络 ASGI（B1 关流）

```
AsyncClient.stream → AsyncHTTPTransport.handle_async_request
└─ httpcore AsyncConnectionPool.handle_async_request
   ├─ TCP 连接（必要时）+ 发请求头/体（socket write，超时生效）
   ├─ 读响应头 → 返回 httpcore Response(stream=PoolByteStream(HTTP11ConnectionByteStream))
   └─ httpx Response(stream=AsyncResponseStream(PoolByteStream(...))) → BoundAsyncStream
用户读 1 chunk（socket 读 → h11 Data）
退出上下文 → Response.aclose → BoundAsyncStream.aclose → AsyncResponseStream.aclose
└─ PoolByteStream.aclose → HTTP11ConnectionByteStream.aclose → _response_closed
   └─ h11 非 DONE → AsyncHTTP11Connection.aclose → network_stream.aclose() → TCP close
        ╎ （带外）
服务端线程/事件循环：uvicorn protocol.connection_lost
└─ cycle.disconnected=T; message_event.set()
   └─ app 内 await receive() 唤醒 → 返回 http.disconnect → app 清理 → return
```

### 6.4 语义与代价总表（两条处理路径）

| 维度 | 本地应用传输（ASGI/WSGI） | 真实网络传输（httpcore + 服务器） |
|---|---|---|
| 进程/线程/任务边界 | 同进程、同调用线程（WSGI）或同任务链（ASGI） | 客户端与服务器可分进程；uvicorn 为每个请求建独立 task |
| 连接/资源对象 | 无 socket、无池、无连接状态 | TCP socket、h11 状态机、连接池、keep-alive、TLS |
| 断开信号 | ASGI：合成 disconnect（仅响应完成后）或取消异常；WSGI：迭代器 `close()`/`GeneratorExit` | ASGI：`http.disconnect` 消息；WSGI：写失败触发迭代器 close |
| 断开传播时延/确定性 | WSGI 同步确定；ASGI 取消确定但「等断开」模式会死锁 | 事件驱动、毫秒级（B1/B2 实测 1 ms），但受调度/缓冲影响 |
| 后台任务时序 | 框架后台被 transport join，客户端延迟包含后台 | 后台与客户端读取并发，客户端先返回（B3/C4） |
| 请求体处理 | ASGI 经 receive 逐块转译（`more_body` 有硬编码 quirk）；WSGI 全量 BytesIO | 流式 socket 发送 + 背压 + 写超时 |
| 响应体处理 | ASGI 全量 `body_parts` 缓冲 + 单次 join；WSGI 懒迭代但热切首块 | 64 KB 分块 socket 读取 + h11 解析 + 解码器分块 |
| 超时 | 完全不生效（不读 `extensions["timeout"]`） | httpcore 读 timeout 并作用于 socket 读写 |
| 异常模型 | app 异常直接穿透（可经 `raise_app_exceptions` 开关）；无异常映射 | httpcore 异常经 `map_httpcore_exceptions` 映射为 httpx 异常；服务端异常被记录/兜底 |
| 内存代价 | ASGI 高（块列表 + join + `_content` 多份）；WSGI 请求体全量 + 响应半懒 | 低且有界（读缓冲 64 KB），但有连接/池元数据 |
| CPU/系统代价 | 无 syscall/序列化/上下文切换；协程/生成器切换 |  socket syscall、h11 解析、anyio/asyncio 调度、池锁 |
| 保真度 | 适合单元/集成测试与 mock；不覆盖真实断开、超时、流式背压、后台竞态 | 端到端真实语义；可用本地 uvicorn/wsgiref 获得 loopback 保真 |
| 典型用途 | 测试中的 app 直连（文档 `docs/advanced/transports.md:86-147`） | 生产流量与需要真实网络行为的测试 |

ASGI 与 WSGI 两条本地路径之间也有明确差异：ASGI 是异步、**整 app 协程 join + 响应全缓冲**、有事件对象与合成 disconnect；WSGI 是同步、**请求全缓冲 + 响应惰性迭代（首块热切）**、断开靠 `close()` 协议、没有 disconnect 消息。二者共享「没有真实连接生命周期」这一根本特征。

---

## 7. 边界测试与可观察结果

### 7.1 交付的测试产物与运行方式

| 文件 | 性质 | 运行命令 | 结果 |
|---|---|---|---|
| `analysis/probe_lifecycle.py` | 可观察边界探针（9 个本地实验 A1–A7/C1–C2、5 个真实服务器对照 B1–B3/C3–C4、1 个 trio 后端实验，共 61 项 CHECK） | `venv-analysis/bin/python analysis/probe_lifecycle.py` | `SUMMARY: 61 checks passed, 0 failed`，退出码 0；完整输出 `analysis/observations.txt` |
| `analysis/pytest_boundary_output.txt` | pytest 边界用例记录 | `venv-analysis/bin/python -m pytest tests/test_local_transport_lifecycle_boundary.py -q` | `9 passed` |
| `tests/test_local_transport_lifecycle_boundary.py` | 入库的 pytest 边界回归用例（9 个，async 用例固定 `anyio_backend=asyncio`） | 同上 | 9 passed；`ruff check` 通过、`ruff format --check` 干净 |
| 既有测试回归 | 仓库自带 ASGI/WSGI 测试 | `venv-analysis/bin/python -m pytest tests/test_asgi.py tests/test_wsgi.py tests/test_local_transport_lifecycle_boundary.py -q` | `45 passed`（原 36 + 新 9） |

探针用 `check(label, ok, detail)` 收集断言，任一项失败进程退出码为 1；每个实验独立 `try/except` 并由 `asyncio.wait_for(..., timeout=30)` 兜底，不会挂死。真实服务器在守护线程中运行，`finally` 里停止。

### 7.2 实验矩阵与 observed results（摘自 `analysis/observations.txt`，最终一次运行）

| 编号 | 边界问题 | 关键可观察结果 | 结论 |
|---|---|---|---|
| A1 | ASGI 响应何时成形、后台是否被 join | `client.get returned after 0.202s`（app 内后台 0.20 s）；`body_parts == [b'chunk1-', b'chunk2']`；`client.stream entered after 0.201s`；`aiter_raw chunks = [b'chunk1-chunk2']`；链 `BoundAsyncStream → ASGIResponseStream`，`aclose is AsyncByteStream.aclose` | app 与后台先于 Response 完成；流式 API 不产生增量 |
| A2 | 合成 disconnect 的消息序列 | `receive → http.request b'abc' more_body=True` → `http.request b'' more_body=False` →（最终体后）`post-final receive → http.disconnect` | 合成断开仅在请求耗尽+响应完成后出现；末块 `more_body` 硬编码为 True |
| A3 | 等 disconnect 再发最终体的 app 是否可服务；httpx 超时是否生效 | 配置 `timeout=0.1`，等待 0.4 s 后 `request task still pending`；取消后 app `CancelledError` + finally；`got_disconnect=False` | 本地 ASGI 存在断开语义缺口；本地传输忽略超时；取消是唯一出口 |
| A4 | 慢生产中取消客户端任务 | 任务以 `CancelledError` 结束；app 在 `sleep(10)` 处收到取消并跑 finally | 取消沿同一任务链穿透 app |
| A5 | Response 返回后关流能否影响 app | `app finished` 先于 Response 存在；`response.is_closed=True`；基类 `aclose` 为 no-op | 关流对已结束的 app 无作用 |
| A6 | Starlette 后台任务时序 | `bg-start@0.000 → bg-end@0.251 → client-return@0.251`，正文 `ok` | 本地传输 join 框架后台 |
| A7/A7b | 游离 `create_task` 是否被跟踪 | `client.get returned after 0.000s`；spawned 任务 0.301 s 后自行完成；长任务保持 pending 由探针取消；transport 无 task 注册表 | 游离任务绑定调用方循环、传输不拥有 |
| B1 | 真实网络主动关流是否送达 disconnect | 链完整四层；读 `chunk0` 后关流；服务端 timeline `+0.156 receive() -> http.disconnect`，`+0.257 cleanup finished`；5 项 CHECK 全过 | 带外断开消息 + 可清理 |
| B2 | 取消 `client.get` 是否等价关流 | 客户端 `CancelledError@0.215`；服务端 `http.disconnect@0.216`；cleanup `@0.316` | 取消与关流在网络路径收敛 |
| B3 | 网络下后台是否与客户端并发 | 最终体 `@0.015`；`client.get@0.016` 返回 `b'ok'`；后台结束 `@0.516` | 客户端先于后台返回 |
| C1 | 本地 WSGI 早关传播 | `handle_request` 返回时首块已热切；`next(iter_raw())==b'chunk0'`；`response.close()` 后生成器 `caught GeneratorExit` + finally 同刻执行 | 同步、确定的 `GeneratorExit` 传播 |
| C2 | WSGI 全读与请求缓冲 | `wsgi.input` 为 `BytesIO`、内容 `b'abc'`；正文 `b'hello world'`；生成器 finally 执行；`r.is_closed` | 请求全缓冲、响应惰性耗尽 |
| C3 | 真实 WSGI 早关的迭代器关闭 | 链 `BoundSyncStream → ResponseStream → PoolByteStream → HTTP11ConnectionByteStream`；门控放行大写后 `generator received GeneratorExit at yield point` + finally | 网络 WSGI 经写失败→`result.close()` 传播 |
| C4 | 真实 WSGI 自发线程后台 | `client.get returned after 0.001s content=b'done'`；后台线程 `@0.515 END` | WSGI 无后台协议，线程独立 |
| TRIO | trio 后端是否改变结论 | `move_on_after(0.5)` 取消成功；app 收 `trio.Cancelled`、finally 执行、`got_disconnect` 为假 | `create_event` 仅换 Event 实现，语义缺口一致 |

### 7.3 新增 pytest 用例覆盖的边界

`tests/test_local_transport_lifecycle_boundary.py`（9 项，全部通过）：

1. `test_asgi_app_and_background_run_before_response_is_returned` — 顺序 `["final-sent","background-done"]`、`BoundAsyncStream` 包装、`_body` 列表、`aclose` 即基类空实现。
2. `test_asgi_receive_sequence_and_synthesized_disconnect` — 精确锁定三条 receive 消息序列（含 `more_body=True`  quirk）。
3. `test_asgi_disconnect_wait_before_final_body_needs_cancellation` — 0.05 s 超时下 0.2 s 任务仍 pending；取消后 app 见 `CancelledError`、未见 disconnect。
4. `test_asgi_cancellation_reaches_app_as_cancelled_error` — 慢生产者取消与 finally。
5. `test_asgi_close_after_returned_stream_cannot_reach_finished_app` — 直接调 transport 后 `aread/aclose`。
6. `test_wsgi_eager_first_chunk_then_early_close_closes_generator` — 热切首块 + 早关 → `GeneratorExit`。
7. `test_wsgi_full_read_buffers_request_and_exhausts_generator` — BytesIO/全量请求/finally/auto-close。
8. `test_wsgi_app_that_never_calls_start_response_hits_transport_assert` — 契约违例的 AssertionError。
9. `test_wsgi_close_forwards_to_custom_result_close` — 非生成器结果的 `close` 转发。

### 7.4 分析中发现的其他边界事实（可定位）

- **本地传输忽略超时**：`AsyncClient._set_timeout` 把 `Timeout.as_dict()` 写入 `request.extensions["timeout"]`（`httpx/_client.py:584-591`）；该扩展只被 httpcore 消费（`httpcore/_async/http11.py:141-142,153-154,173-174,199-200`）。`ASGITransport`/`WSGITransport` 的 `handle_*` 完全不读 `request.extensions`，所以 `httpx.Timeout` 对本地 app 调用无效——测试中卡死的 app 会挂住整个测试，需自行用 `asyncio.wait_for`/取消或 anyio 取消作用域兜底（A3/TRIO 即如此）。
- **ASGI `receive()` 的 `more_body` 保真度 quirk**：真实 uvicorn 在 `EndOfMessage` 时把 `more_body=False`（`h11_impl.py:271-272,534`），而本地传输对底层流给出的每个块都回报 `more_body=True`，再用一个空请求消息收尾（`asgi.py:146,143-145`）。依赖 `more_body` 判断最后一块的 app 在本地与真实服务器上的消息形状不同（A2 锁定）。
- **相对 URL + 无 base_url 的边角崩溃**：探针 A7 初版用 `client.get("/")` 且未设 `base_url`，ASGI app 实际已被调用并返回，但 `_send_single_request` 随后执行 `self.cookies.extract_cookies(response)`（`httpx/_client.py:1737`），`_CookieCompatRequest` 用 `urllib.request.Request(url=str(request.url))` 解析 scheme-less 的 `/`，抛 `ValueError: unknown url type: '/'`（`httpx/_models.py:1243-1254`；复现栈中 `urllib/request.py:373`）。这是客户端 cookie 兼容层的通用行为（与传输无关），但在本地传输「app 已执行、响应已生成」之后才爆，排查时容易误判为传输问题；规范用法是给 `AsyncClient(base_url="http://testserver")` 或传绝对 URL（修正后 A7 全绿）。
- **重复/越序 ASGI 消息由 `assert` 拦截**：`asgi.py:152,159` 的断言在 `-O` 或某些环境下行为需注意；真实服务器对应位置是显式 `RuntimeError`/协议处理（`h11_impl.py:461,491,510`）。
- **文档明确不处理 lifespan**：`docs/advanced/transports.md:143-147` 声明「It is not in the scope of HTTPX to trigger ASGI lifespan events」，建议配合 `asgi-lifespan`；探针/测试中 uvicorn 用 `lifespan="off"`、Starlette 直接经 ASGITransport 调用均不触发 lifespan。
- **`ASGITransport`/`WSGITransport` 没有需要关闭的资源**：二者均未覆写 `aclose`/`close`（继承 `AsyncBaseTransport.aclose`/`BaseTransport.close` 的 no-op，`httpx/_transports/base.py:61-62,85-86`），所以 `async with httpx.ASGITransport(...)` 的退出不清理任何 app 侧状态；这与 `HTTPTransport.close()` 关闭连接池（`default.py:261-262,405-406`）形成对比。

---

## 8. 对测试与使用的实践含义

1. **用 ASGITransport 测「请求/响应契约」很合适**：确定性、无端口、无时序；但不要用它验证「客户端断开后 app 是否收到 disconnect 并清理」「超时是否生效」「流式背压」「后台任务与响应的时序竞态」——这些必须用真实 uvicorn/wsgiref + `httpx.HTTPTransport`（探针 B/C 部分即是可复用模板：守护线程起服务器、端口 0 反查、线程安全状态对象 + `threading.Event` 同步）。
2. **若被测 ASGI app 有「等 disconnect 再收尾」的长连接逻辑**，在 ASGITransport 下应：(a) 让 app 把「等待 disconnect」与「发最终响应」解耦，或 (b) 测试中用任务取消/anyio 取消作用域模拟客户端断开，并断言 app 的 `CancelledError`/finally 行为；不要期待 `receive()` 在响应完成前返回 `http.disconnect`。
3. **断言后台任务**时记住本地传输会 join 框架后台：可直接在 `await client.get()` 后检查副作用；若要测「后台失败不影响响应」或「后台在客户端断开后继续」，改用真实服务器。
4. **WSGI 测试中**，若 app 返回生成器且关心清理，务必确保 `response.close()`/`client.stream` 退出或读完响应；`WSGITransport` 会把关闭同步传递到生成器 `close()`，这是可靠的 `GeneratorExit` 测试点。注意构造时首块已被热切，app 若在第一个 yield 前有副作用，它发生在 `handle_request` 内而非首次迭代时。
5. **不要依赖 httpx 超时为本地 app 兜底**；在测试外层加 `asyncio.wait_for`/`anyio.fail_after` 或 pytest-timeout。
6. 新增的 `tests/test_local_transport_lifecycle_boundary.py` 可作为上述语义的回归锁；`analysis/probe_lifecycle.py` 可作为手动/CI 演示脚本（它不在 `scripts/check` 的 lint 范围 `httpx tests` 内，其中 E501 不影响包与测试）。

---

## 9. 源码依据索引（可定位）

**仓库 httpx（本提交）**

- `httpx/_transports/asgi.py:55-60` — `ASGIResponseStream` 一次性 join、无 `aclose` 覆写。
- `httpx/_transports/asgi.py:44-52` — `create_event()` 按 sniffio 选择 `trio.Event`/`asyncio.Event`。
- `httpx/_transports/asgi.py:99-130` — `handle_async_request`、scope 与闭包状态初始化。
- `httpx/_transports/asgi.py:134-146` — `receive()`：请求耗尽后等待 `response_complete` 并合成 `http.disconnect`；`more_body=True` 硬编码。
- `httpx/_transports/asgi.py:148-167` — `send()`：start/body 状态记录、`body_parts` 缓冲、终态置事件与断言。
- `httpx/_transports/asgi.py:169-187` — `await self.app(...)`、异常开关与 500 兜底、断言、构造 `Response`。
- `httpx/_transports/wsgi.py:22-27` — `_skip_leading_empty_chunks` 热切首个非空块。
- `httpx/_transports/wsgi.py:30-41` — `WSGIByteStream` 保存并转发 `result.close`。
- `httpx/_transports/wsgi.py:91-117` — `request.read()`、`BytesIO`、WSGI environ（含 `wsgi.multithread=True`）。
- `httpx/_transports/wsgi.py:123-149` — `start_response` 闭包、app 调用、`WSGIByteStream` 构造、断言与 `exc_info` 重抛、`Response`。
- `httpx/_transports/default.py:121-132,265-276` — 网络响应流包装与 `close/aclose` 委托 httpcore。
- `httpx/_transports/default.py:230-259,374-403` — 两个真实传输把 `request.stream/extensions` 交给 httpcore 并包装响应流。
- `httpx/_transports/base.py:61-62,85-86` — 传输基类 `close/aclose` 默认 no-op。
- `httpx/_models.py:543-544` — `is_closed/is_stream_consumed` 初始状态。
- `httpx/_models.py:468-479` — `Request.read()` 全量缓冲与流替换。
- `httpx/_models.py:876-905,935-972` — 同步 `read/iter_bytes/iter_raw/close`：守卫、耗尽自动 close、幂等关闭。
- `httpx/_models.py:974-1005,1037-1076` — 异步 `aread/aiter_bytes/aiter_raw/aclose` 对应逻辑。
- `httpx/_models.py:1243-1254` — `_CookieCompatRequest` 用 urllib 解析 `str(request.url)`（相对 URL 崩溃点）。
- `httpx/_content.py:31-39,67-89` — `ByteStream` 双迭代；`AsyncIteratorByteStream`。
- `httpx/_types.py:92-114` — `SyncByteStream.close` / `AsyncByteStream.aclose` 默认空实现。
- `httpx/_client.py:139-182` — `BoundSyncStream/BoundAsyncStream` 关闭时写 elapsed 并委托。
- `httpx/_client.py:584-591` — 超时写入 `request.extensions["timeout"]`。
- `httpx/_client.py:827-928` — 同步 `stream` 上下文 finally close；`send` 非流式 read 与异常 close。
- `httpx/_client.py:1001-1021` — 同步 `_send_single_request` 调用传输并包 Bound 流。
- `httpx/_client.py:1542-1643` — 异步 `stream`/`send` 的 aclose 与取消时关闭。
- `httpx/_client.py:1717-1737` — 异步 `_send_single_request` 调用传输并包 Bound 流、抽取 cookie。
- `tests/test_asgi.py:35-45,63-70,176-215` — 既有 echo_body、响应后异常、响应完成后合成 disconnect 测试。
- `tests/test_wsgi.py:17-30,118-147` — 既有 generator app、exc_info、生成器空块测试。
- `docs/advanced/transports.md:38-147` — WSGI/ASGI 传输用法与「不触发 lifespan」声明。

**依赖与服务器（探针 venv 内版本，路径前缀 `venv-analysis/lib/python3.12/site-packages/`）**

- `httpcore/_async/http11.py:122-136` — 返回 `HTTP11ConnectionByteStream`；异常时 `_response_closed`。
- `httpcore/_async/http11.py:152-161` — 请求体流式写帧。
- `httpcore/_async/http11.py:196-236` — 响应体读取、socket read 超时、服务器断连判定。
- `httpcore/_async/http11.py:238-258` — `_response_closed`：DONE 回池否则关 socket；`aclose`。
- `httpcore/_async/http11.py:324-348` — `HTTP11ConnectionByteStream` 迭代异常关闭与 `aclose`。
- `httpcore/_async/connection_pool.py:389-420` 与 `httpcore/_sync/connection_pool.py:389-419` — `PoolByteStream` 关闭链与池请求回收。
- `uvicorn/protocols/http/h11_impl.py:106-129` — `connection_lost` 置 disconnected、唤醒 `message_event`。
- `uvicorn/protocols/http/h11_impl.py:236-256` — 每请求 `RequestResponseCycle` + 独立 `run_asgi` 任务。
- `uvicorn/protocols/http/h11_impl.py:405-431` — `run_asgi` 异常处理。
- `uvicorn/protocols/http/h11_impl.py:451-516` — `send`：断开 no-op、start/body 写 socket、终态 `response_complete` 与 EndOfMessage。
- `uvicorn/protocols/http/h11_impl.py:518-536` — `receive`：等待事件；disconnected/complete → `http.disconnect`。
- `starlette/responses.py:168-175` — Response 先发最终体再 await background。
- `starlette/background.py:12-36` — `BackgroundTask/BackgroundTasks` 顺序执行与线程池兜底。
- `/usr/lib/python3.12/wsgiref/handlers.py:119-126,128-149,173-196` — WSGI 服务器 run/finish_response/close 对迭代器 `close()` 的调用与连接异常静默。
- `/usr/lib/python3.12/wsgiref/simple_server.py:75-134` — `WSGIRequestHandler` environ 构造与 `handler.run(app)`。
- `/usr/lib/python3.12/wsgiref/validate.py`（`validator`/`IteratorWrapper`）— 仓库测试用 validator 包装生成器 app 时，`start_response` 同样延迟到首次迭代。

**本任务新增证据产物**

- `analysis/probe_lifecycle.py` — 全部边界实验的可执行定义（A1–A7、B1–B3、C1–C4、TRIO）。
- `analysis/observations.txt` — 最终运行的完整可观察记录（61/61 CHECK PASS）。
- `analysis/pytest_boundary_output.txt` — 9 个 pytest 边界用例通过记录。
- `tests/test_local_transport_lifecycle_boundary.py` — 可回归的边界测试。

---

## 10. 复现实验步骤

```bash
# 1) 准备环境（仓库根目录；已在本任务中创建 venv-analysis，且被 .gitignore 的 venv*/ 覆盖）
python3 -m venv venv-analysis
./venv-analysis/bin/python -m pip install -e ".[brotli,cli,http2,socks,zstd]" \
    httpcore anyio pytest pytest-anyio trio uvicorn starlette trustme cryptography ruff==0.12.11

# 2) 运行可观察边界探针（真实 uvicorn/wsgiref 服务器在守护线程内自动起停）
./venv-analysis/bin/python analysis/probe_lifecycle.py | tee analysis/observations.txt
# 期望末行：SUMMARY: 61 checks passed, 0 failed；退出码 0

# 3) 运行新增边界 pytest
./venv-analysis/bin/python -m pytest tests/test_local_transport_lifecycle_boundary.py -v

# 4) 回归既有 ASGI/WSGI 测试（anyio 插件会同时跑 asyncio 与 trio 后端）
./venv-analysis/bin/python -m pytest tests/test_asgi.py tests/test_wsgi.py \
    tests/test_local_transport_lifecycle_boundary.py -q
# 期望：45 passed
```

探针中的端口由操作系统分配（uvicorn `port=0` 后从 `server.servers[0].sockets[0].getsockname()` 反查；wsgiref `server_address[1]`），无端口冲突；不使用容器、不依赖外网（依赖已装入 venv）。

---

交付尾注：本地ASGI WSGI传输的断开与后台任务，标记子。
