# Timeout 四阶段与连接池等待的错误归因分析

> 范围：httpx 0.29.0（当前工作区源码）+ httpcore 1.0.9（实际承载连接池与 socket I/O 的依赖，安装于验证用 venv）。
> 结论一句话：四个超时阶段在**异常类型**上彼此平级、互不隶属，在**抛出点**上分布于不同的源码层；连接池等待（`PoolTimeout`）发生在取得连接之前，与网络 I/O 完全隔离，重试包装只包裹 connect 阶段，因此池等待既不会被重试，也不可能被误报为 `ReadTimeout`。

---

## 1. 四阶段的配置与异常类型

### 1.1 四个独立的超时预算

`httpx.Timeout` 把一次请求的超时预算拆成四个互不影响的字段（`httpx/_config.py:72-138`）：

| 字段 | 含义 | 默认值 |
|---|---|---|
| `connect` | 建立 TCP 连接（含 TLS 握手）的超时 | `5.0` |
| `read` | 等待接收对端数据的超时 | `5.0` |
| `write` | 发送请求数据的超时 | `5.0` |
| `pool` | 从连接池获取一个连接的等待超时 | `5.0` |

`Timeout.as_dict()`（`httpx/_config.py:132-138`）把四值打包成 dict，由客户端注入请求的 `extensions["timeout"]`：

- 构造请求时：`httpx/_client.py:371-377`，`extensions = dict(**extensions, timeout=timeout.as_dict())`
- 直接 `client.send(request)` 时：`Client._set_timeout`，`httpx/_client.py:584-591`

httpcore 各层在需要时用同一把钥匙取出对应预算，例如：

- 池层取 `pool`：`httpcore/_sync/connection_pool.py:215-216`（`timeouts.get("pool", None)`）
- 连接层取 `connect`：`httpcore/_sync/connection.py:106-108`
- HTTP/1.1 层取 `write` / `read`：`httpcore/_sync/http11.py:141-142`、`153-154`、`173-174`、`199-200`

**关键点：四个阶段读取的是 dict 中不同的 key，预算各自独立，不存在“池等待消耗掉 read 预算”之类的耦合。**

### 1.2 异常层次：四个平级子类

httpx 的异常树（`httpx/_exceptions.py:1-32` 的文档串与类定义）：

```
TransportError
└── TimeoutException
    ├── ConnectTimeout   (_exceptions.py:140)
    ├── ReadTimeout      (_exceptions.py:146)
    ├── WriteTimeout     (_exceptions.py:152)
    └── PoolTimeout      (_exceptions.py:158)
```

四者是**平级兄弟类**，共同继承 `TimeoutException`。实测 MRO（见第 6 节观察输出）：

```
PoolTimeout.mro    = [PoolTimeout,    TimeoutException, TransportError, RequestError, HTTPError]
ConnectTimeout.mro = [ConnectTimeout, TimeoutException, TransportError, RequestError, HTTPError]
WriteTimeout.mro   = [WriteTimeout,   TimeoutException, TransportError, RequestError, HTTPError]
ReadTimeout.mro    = [ReadTimeout,    TimeoutException, TransportError, RequestError, HTTPError]
```

因此 `isinstance(pool_timeout_exc, httpx.ReadTimeout)` 恒为 `False`——类型系统本身就排除了“池等待误报为网络读取”的可能。httpcore 侧的异常树结构完全平行（`httpcore/_exceptions.py:45-62`），同样是四个平级类。

### 1.3 两层异常的映射

httpcore 抛出的是 `httpcore.*` 异常，httpx 在传输层用一张映射表 + 上下文管理器统一翻译（`httpx/_transports/default.py:74-118`）：

```python
httpcore.TimeoutException -> TimeoutException
httpcore.ConnectTimeout   -> ConnectTimeout
httpcore.ReadTimeout      -> ReadTimeout
httpcore.WriteTimeout     -> WriteTimeout
httpcore.PoolTimeout      -> PoolTimeout
...
# default.py:105-118：遍历映射表，选最具体的子类，
# 然后 raise mapped_exc(message) from exc
```

映射逻辑有两条保证（`default.py:105-118`）：

1. **选最具体**：`if mapped_exc is None or issubclass(to_exc, mapped_exc)`，`httpcore.ReadTimeout` 不会被降级成基类 `TimeoutException`。
2. **保留因果链**：`raise mapped_exc(message) from exc`，新异常的 `__cause__` 指向原始 httpcore 异常，消息文本 `str(exc)` 原样保留。

映射在三个位置生效，覆盖请求的全部生命周期：

- 发送请求：`HTTPTransport.handle_request`，`default.py:249-250`
- 同步流式读取响应体：`ResponseStream.__iter__`，`default.py:125-128`
- 异步流式读取：`AsyncResponseStream.__aiter__`，`default.py:269-272`

### 1.4 `.request` 的绑定：异常产生时不带 request，沿调用链回填

`RequestError.__init__` 的注释明确说明（`httpx/_exceptions.py:112-120`）：异常抛出点通常拿不到 request 实例，因此 request 由 `request_context` 上下文管理器事后回填（`httpx/_exceptions.py:364-377`）：

```python
@contextlib.contextmanager
def request_context(request=None):
    try:
        yield
    except RequestError as exc:
        if request is not None:
            exc.request = request
        raise exc
```

回填发生在两个层级，确保四个阶段的异常最终都带 `.request`：

| 异常发生时机 | 回填位置 | 依据 |
|---|---|---|
| 发送阶段（池等待、connect、write、读响应头） | `Client._send_single_request` 用 `with request_context(request=request)` 包住整个 transport 调用 | `httpx/_client.py:1013-1014`（异步 `:1729-1730`） |
| 流式读取响应体阶段（晚返回的 read 超时） | `Response.iter_bytes` / `aiter_bytes` 用 `with request_context(request=self._request)` 包住迭代 | `httpx/_models.py:896`、`915`，异步 `:996` 等 |

`Response` 对象本身在发送成功后也被显式赋上 `response.request = request`（`httpx/_client.py:1018`），所以流式阶段能从 `self._request` 取回原请求。

---

## 2. 对象与状态沿调用链的变化

以一次同步 `client.get(url)` 为例，标注对象身份与状态迁移。

### 2.1 调用链与对象变换

```
httpx.Client
  │  Request(method, url, headers, stream, extensions={"timeout": {connect,read,write,pool}})
  │  ── _set_timeout 注入四阶段预算 (_client.py:584-591)
  ▼
Client._send_single_request(request)                     _client.py:1001
  │  with request_context(request=request):              _client.py:1013  ← request 回填点 A
  ▼
HTTPTransport.handle_request(httpx.Request)             default.py:230
  │  重新构造一个 httpcore.Request（新对象，method/url/headers/content/extensions 拷贝）
  │  req = httpcore.Request(..., extensions=request.extensions)  default.py:237-248
  │  with map_httpcore_exceptions():                     default.py:249  ← 异常翻译点
  ▼
httpcore.ConnectionPool.handle_request(httpcore.Request)  connection_pool.py:199
  │  取出 pool 预算；把请求包进 PoolRequest（新对象，含 Event）  :215-221
  │  循环：_assign_requests_to_connections → wait_for_connection(pool 预算)
  ▼
httpcore.HTTPConnection.handle_request                   connection.py:69
  │  首次：_connect(request) 取 connect 预算，含重试循环   connection.py:105-165
  │  成功后构造 HTTP11Connection（新对象，持 NetworkStream）:94-98
  ▼
httpcore.HTTP11Connection.handle_request                 http11.py:65
  │  状态机 NEW/IDLE → ACTIVE（:72-78）；取 write 预算发请求、read 预算收响应
  ▼
NetworkStream（SyncStream / AnyIOStream）                _backends/sync.py / anyio.py
     socket.recv / send / create_connection，socket 层异常在此被映射
```

注意对象身份的两次“换装”：`httpx.Request → httpcore.Request → PoolRequest`，但 `extensions["timeout"]` 一路原样透传，所以每个阶段拿到的都是同一份四值预算；而异常向上冒泡时再被 `httpcore.* → httpx.*` 翻译一次，最后由 `request_context` 把最初的 `httpx.Request` 贴回去。

### 2.2 连接池的状态对象

`ConnectionPool` 维护两份可变状态（`connection_pool.py:118-126`），所有变更都在 `_optional_thread_lock` 内进行：

- `self._connections: list[ConnectionInterface]`——物理连接集合
- `self._requests: list[PoolRequest]`——排队请求队列

`PoolRequest` 的状态机（`connection_pool.py:17-40`）：

```
创建：connection=None，Event 未 set，is_queued()==True
  │  _assign_requests_to_connections() 三种分配（:302-337）：
  │    1) 有可复用的 idle/available 连接 → assign_to_connection（复用）
  │    2) 连接数 < max_connections → create_connection 后 assign（新建）
  │    3) 满员但有 idle 连接 → 关掉 idle 再新建（挤兑）
  ▼
assign_to_connection：connection=<连接>，Event.set()，is_queued()==False
  │
  │  若连接随后变得不可用：handle_request 抛 ConnectionNotAvailable
  │  → clear_connection()：connection=None，换一个新 Event，回到排队态（:239-244）
  ▼
wait_for_connection 返回连接，请求在连接上执行
```

`HTTP11Connection` 自身还有一条连接状态机（`http11.py:36-41, 72-78, 238-250`）：`NEW → ACTIVE →（响应关闭）IDLE →（下次请求）ACTIVE … → CLOSED`。池只把 `IDLE` 连接视为可复用（`is_available()`，`http11.py:267-272`）。

### 2.3 异常路径上的清理状态

池的 `handle_request` 用 `except BaseException` 兜底（`connection_pool.py:248-256`）：任何异常（含 `PoolTimeout`）都会把该 `PoolRequest` 从 `_requests` 移除、重新分配队列、关闭待关闭连接，然后 `raise exc from None`。响应流的 `PoolByteStream.close` 在流关闭时做对称处理（`connection_pool.py:409-420`）。即异常不会在队列里留下僵尸请求。

---

## 3. 四个阶段各自的抛出点（可定位源码依据）

### 3.1 池等待超时 → `PoolTimeout`（与网络 I/O 无关）

超时不是在 socket 上发生的，而是在**等一个 Event**：

- 同步：`PoolRequest.wait_for_connection` → `Event.wait(timeout=pool预算)`（`connection_pool.py:31-37`）→ `httpcore/_synchronization.py:287-291`：

  ```python
  def wait(self, timeout=None):
      if timeout == float("inf"): timeout = None
      if not self._event.wait(timeout=timeout):   # threading.Event 超时返回 False
          raise PoolTimeout()
  ```

- 异步：`AsyncEvent.wait`（`httpcore/_synchronization.py:137-151`）
  - asyncio：`anyio.fail_after(timeout)` 到期抛内置 `TimeoutError`，映射为 `PoolTimeout`（`:148-151`）
  - trio：`trio.fail_after` 到期抛 `trio.TooSlowError`，映射为 `PoolTimeout`（`:142-146`）

抛出时还**没有任何连接被分配给该请求**（`connection is None`），代码路径完全不经过 `HTTPConnection` / `NetworkStream`，因此与 connect/read/write 没有交集。

### 3.2 TCP 连接（含 TLS 握手）超时 → `ConnectTimeout`

- 预算提取：`HTTPConnection._connect`，`connection.py:106-108`
- 同步 socket 层映射（`httpcore/_backends/sync.py`）：
  - TCP：`SyncBackend.connect_tcp` 中 `{socket.timeout: ConnectTimeout, OSError: ConnectError}`，`:202-216`
  - TLS 握手：`SyncStream.start_tls` 中同一张映射表，`:150-153`
- 异步 anyio 层（`httpcore/_backends/anyio.py`）：`connect_tcp` 用 `anyio.fail_after(timeout)` 包住，`{TimeoutError: ConnectTimeout, ...}`，`:108-123`；`start_tls` 在 `:61-69`
- trio 后端同构：`_backends/trio.py:62, 124, 147`（`trio.TooSlowError → ConnectTimeout`）

真实 socket 实测（第 6 节）：连不可达地址 + `connect=0.001`，得到 `httpx.ConnectTimeout('timed out')`，`__cause__` 为 `httpcore.ConnectTimeout`。

### 3.3 写入超时 → `WriteTimeout`

- 预算提取：`HTTP11Connection._send_request_headers` / `_send_request_body`，`http11.py:140-161`
- 落点：`_send_event → self._network_stream.write(bytes_to_send, timeout=write预算)`，`http11.py:163-166`
- 同步映射：`SyncStream.write` 中 `{socket.timeout: WriteTimeout, OSError: WriteError}`，`sync.py:130-139`
- 异步映射：`AnyIOStream.write` 中 `{TimeoutError: WriteTimeout, ...}` + `anyio.fail_after`，`anyio.py:39-50`

一个容易误判的细节：`HTTP11Connection.handle_request` 会捕获 **`WriteError`** 并压掉（`http11.py:89-95`，注释解释服务器可能提前关连接但仍回合法错误响应），但它捕获的是 `WriteError` 而非 `WriteTimeout`——二者在 httpcore 异常树里分属 `NetworkError` 与 `TimeoutException` 两支（`httpcore/_exceptions.py:53-61, 76-80`），所以**写超时不会被这个分支吞掉**，会原样冒泡。实测大 body + 极短 write 预算稳定得到 `WriteTimeout`。

### 3.4 读取超时 → `ReadTimeout`

- 预算提取：`_receive_response_headers`（`http11.py:170-174`）与 `_receive_response_body`（`:196-200`）
- 落点：`_receive_event → self._network_stream.read(READ_NUM_BYTES, timeout=read预算)`，`http11.py:209-219`
- 同步映射：`SyncStream.read` 中 `{socket.timeout: ReadTimeout, OSError: ReadError}`，`sync.py:124-128`
- 异步映射：`AnyIOStream.read` 中 `{TimeoutError: ReadTimeout, ...}` + `anyio.fail_after`，`anyio.py:25-37`
- 读超时可能晚到响应头之后、在用户迭代响应体时才抛出，因此需要 `Response.iter_bytes` 里的第二个 `request_context` 回填 request（`httpx/_models.py:896`）

真实 socket 实测（静默服务器 + `read=0.2`）：得到 `httpx.ReadTimeout('timed out')`，`__cause__` 为 `httpcore.ReadTimeout`，且 `isinstance(exc, PoolTimeout)` 为 `False`。

> HTTP/2 路径不另起炉灶：`httpcore/_sync/http2.py:434-479` 的 read/write 同样委托给同一个 `NetworkStream`，超时映射与 HTTP/1.1 完全一致。

---

## 4. 两条处理路径的语义与代价比较

### 4.1 路径 A：池等待（pool 阶段）

```
client.get → pool.handle_request
  → PoolRequest 入队（connection=None）
  → _assign_requests_to_connections：满员且无 idle 可挤 → 保持排队
  → Event.wait(pool 预算)
  → 超时 → PoolTimeout（同步 threading.Event / 异步 fail_after）
  → except BaseException：出队、重分配、关连接、raise from None
```

- **语义**：本地资源（并发连接配额）争用，**没有任何网络报文产生**，DNS、TCP、TLS 均未介入。
- **代价**：一次线程级 `Event.wait`（同步，无系统调用忙等，`threading.Event` 底层为条件变量）或一次 asyncio/trio 定时作用域；失败时 O(队列维护) 的出队清理。不占用新连接，不产生 socket。
- **可恢复性**：拿到异常后重试整个请求是安全的（原请求根本没发出去）。

### 4.2 路径 B：连接上的网络 I/O（connect/write/read 阶段）

```
pool 分配到连接（或新建 HTTPConnection）
  → HTTPConnection.handle_request
      首次 → _connect：connect_tcp（+start_tls），受 connect 预算约束
  → HTTP11Connection：write（write 预算）→ read（read 预算）
  → socket 层 socket.timeout / 内置 TimeoutError
  → 各层 map_exceptions 翻译成 ConnectTimeout/WriteTimeout/ReadTimeout
```

- **语义**：真实网络交互。connect 涉及 TCP 三次握手（可能还有 TLS 往返）；write/read 操作已建立的 socket，read 超时发生时请求**可能已经发到对端**。
- **代价**：真实系统调用（`connect(2)`、`send(2)`、`recv(2)`）、一个真实 socket 的创建与回收；TLS 场景还有握手 CPU 与证书校验。read/write 超时后连接通常不可复用，会被关闭（`http11.py:132-136` 的 `_response_closed` → `close`）。
- **可恢复性**：connect 失败可安全重试（连接未建成）；但 write/read 失败时请求可能已被服务器处理，盲目重试有非幂等副作用风险——这正是 httpcore 只对 connect 做内置重试的原因。

### 4.3 重试包装的边界：为什么池等待不可能被误报

`retries` 参数（`HTTPTransport(retries=N)`，`httpx/_transports/default.py:147, 165`）只在 `HTTPConnection._connect` 内生效（`httpcore/_sync/connection.py:110-165`，异步 `_async/connection.py:110-159` 同构）：

```python
retries_left = self._retries
delays = exponential_backoff(factor=0.5)      # 0s, 0.5s, 1s, 2s, ...
while True:
    try:
        stream = self._network_backend.connect_tcp(...)   # 或 start_tls
        return stream
    except (ConnectError, ConnectTimeout):     # ← 只捕获 connect 家族
        if retries_left <= 0:
            raise
        retries_left -= 1
        self._network_backend.sleep(next(delays))
```

三条硬性边界：

1. **位置边界**：重试循环位于 `HTTPConnection._connect` 内部；而 `PoolTimeout` 在更外层的 `ConnectionPool.handle_request` 等待 Event 时抛出，根本进不到 `_connect`，重试代码无机会接触它。
2. **类型边界**：`except (ConnectError, ConnectTimeout)` 不包含 `PoolTimeout`/`ReadTimeout`/`WriteTimeout`，即便异常冒泡到这一层也不会被吞。
3. **预算边界**：重试只反复使用 `connect` 预算与指数退避（`RETRIES_BACKOFF_FACTOR = 0.5`，`connection.py:19`），与 `pool`/`read`/`write` 预算无关。

实测对照（第 6 节，`retries=3` + 池满）：池等待仍抛 `PoolTimeout`，且后端 `connect_tcp` 调用次数为 **1**（仅占用连接的那次请求），证明池等待既没触发重试，类型也没被改变。而同样 `retries=2` 下注入 connect 故障，`connect_tcp` 被调用 **3** 次，最终仍是 `ConnectTimeout`——重试只改变次数，不改变归因类型。

### 4.4 同步与异步实现的对照

| 维度 | 同步（`_sync/`，线程） | 异步（`_async/`，anyio/trio） |
|---|---|---|
| 池等待 | `threading.Event.wait` 返回 False → `PoolTimeout`（`_synchronization.py:287-291`） | `anyio.fail_after` 的 `TimeoutError` / `trio.fail_after` 的 `TooSlowError` → `PoolTimeout`（`:137-151`） |
| 池锁 | 真 `threading.Lock`（`ThreadLock`，`:256-277`） | 空操作（`AsyncThreadLock`，`:93-110`），靠事件循环串行 |
| I/O 超时 | `socket.settimeout` + `socket.timeout` 捕获（`_backends/sync.py`） | `anyio/trio.fail_after` 作用域 + 内置 `TimeoutError`/`TooSlowError` 捕获（`_backends/anyio.py`、`trio.py`） |
| 取消语义 | 无取消；清理用 no-op 的 `ShieldCancellation`（`:305-318`） | 清理用真正的 shield 作用域防取消打断（`:190-226`） |
| 状态机/异常类型/重试边界 | 完全相同（两份代码逐行镜像） | 同左 |

语义等价，代价不同：同步路径靠线程与阻塞系统调用，一个在等池的请求会挂起一个工作线程；异步路径靠事件循环的定时器与取消作用域，等待期间不占线程。

---

## 5. 端到端归因链路汇总

| 阶段 | 预算 key | 最底层触发 | httpcore 异常 | httpx 异常 | 关键源码依据 |
|---|---|---|---|---|---|
| 池等待 | `pool` | `threading.Event` 超时 / `fail_after` | `PoolTimeout` | `PoolTimeout` | `connection_pool.py:215-232`；`_synchronization.py:142-151, 287-291`；映射 `default.py:82` |
| TCP 连接 / TLS | `connect` | `socket.timeout` / `TimeoutError` | `ConnectTimeout` | `ConnectTimeout` | `connection.py:105-165`；`sync.py:202-216, 150-153`；`anyio.py:108-123` |
| 写请求 | `write` | `send(2)` 超时 | `WriteTimeout` | `WriteTimeout` | `http11.py:140-166`；`sync.py:130-139`；`anyio.py:39-50` |
| 读响应 | `read` | `recv(2)` 超时 | `ReadTimeout` | `ReadTimeout` | `http11.py:170-219`；`sync.py:124-128`；`anyio.py:25-37` |

所有 httpx 异常都满足：`.request` 是发起调用的 `httpx.Request`（经 `request_context` 回填），`__cause__` 是对应 httpcore 异常（经 `map_httpcore_exceptions` 翻译保留），消息文本沿用底层异常文本。

---

## 6. 可观察结果记录

验证环境：venv 内 httpx 0.29.0（工作区 editable 安装）+ httpcore 1.0.9，Python 3.12，`python -I` 运行。脚本位于工作区外 `/tmp/httpx-obs/`（`observe_timeouts.py` 为确定性故障注入，`observe_real_socket.py` 为真实 socket）。

### 6.1 四阶段归因（同步 + asyncio，全部断言通过）

```
== sync path ==
  [pool]            PoolTimeout: '' | exc.request.url=http://example.org/path | __cause__=PoolTimeout
  [pool+retries=3]  PoolTimeout: '' | exc.request.url=http://example.org/path | __cause__=PoolTimeout
  [connect retries=0] ConnectTimeout: 'simulated connect timeout' | exc.request.url=... | __cause__=ConnectTimeout
  [connect retries=2] ConnectTimeout: 'simulated connect timeout' | exc.request.url=... | __cause__=ConnectTimeout
  [write]           WriteTimeout: 'simulated write timeout' | exc.request.url=... | __cause__=WriteTimeout
  [read(stream)]    ReadTimeout: 'simulated read timeout'  | exc.request.url=... | __cause__=ReadTimeout
== async path (asyncio) ==  （同样六项，类型与 request/cause 完全一致）
ALL ASSERTIONS PASSED
```

### 6.2 针对“重试包装不能把池等待误报为网络读取”的专项断言

- 池满 + `pool=0.01` + `retries=3`：抛 `PoolTimeout`，**不是** `ReadTimeout`；后端 `connect_calls == 1`（同步/异步均然），证明池等待未触发任何 connect 重试。
- 同场景 `isinstance(exc, httpx.ReadTimeout)` 显式断言为 False；`isinstance(exc, httpx.PoolTimeout)` 为 True。
- 对照：注入 connect 故障时 `retries=0 → connect_calls==1`、`retries=2 → connect_calls==3`，异常始终是 `ConnectTimeout`——重试只发生在 connect 层且不改变类型。
- 异常层次断言：四个类互为平级，`issubclass(PoolTimeout, ReadTimeout)` 为 False。

### 6.3 真实 socket 端到端（非 mock）

```
== real-socket sync ==
  blackhole -> ConnectTimeout: ConnectTimeout('timed out') | request=http://10.255.255.1/ | cause=ConnectTimeout
  silent server -> ReadTimeout: ReadTimeout('timed out') | request=http://127.0.0.1:<port>/ | cause=ReadTimeout
REAL-SOCKET ASSERTIONS PASSED
```

### 6.4 项目自带测试套交叉验证

```
pytest tests/test_timeouts.py -m "not network"  → 8 passed, 2 deselected
（anyio 插件在 asyncio 与 trio 两个后端下各跑一遍 read/write/pool/new-request-send 用例）
pytest tests/test_exceptions.py                 → 3 passed
```

其中 `tests/test_timeouts.py:37-44` 的 `test_pool_timeout`（`max_connections=1` + `pool=1e-4`，一个流式请求占住唯一连接后再发第二个请求）与本报告第 3.1 节描述的池等待路径完全对应，官方用例同样断言得到的是 `httpx.PoolTimeout`。

---

## 7. 结论

1. **类型准确反映阶段**：池等待、TCP 连接、写入、读取四类超时分别由 `PoolTimeout`/`ConnectTimeout`/`WriteTimeout`/`ReadTimeout` 四个平级类表达，抛出点分属池队列、连接建立、socket 写、socket 读四个不同源码层，经 `map_httpcore_exceptions` 一对一翻译，最具体子类优先，因果链（`__cause__`）与消息文本保留。
2. **request 信息准确**：异常抛出点不持有 request，由 `request_context` 在传输调用边界（发送期）与响应流迭代边界（流式读取期）两处统一回填，四个阶段的异常都能通过 `exc.request.url` 定位到原始请求；实测四种异常的 `exc.request.url` 均等于发起 URL。
3. **池等待不会被误报为网络读取**：`PoolTimeout` 在取得连接之前由 Event/定时器产生，路径不经过任何 socket；重试循环位于 `HTTPConnection._connect` 内且只捕获 `(ConnectError, ConnectTimeout)`，类型、位置、预算三重边界把池等待与 read 超时彻底隔离。实测 `retries=3` 下池等待仍是 `PoolTimeout` 且零额外连接尝试。
