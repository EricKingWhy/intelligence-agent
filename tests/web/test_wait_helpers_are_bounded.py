"""#1514（并入章节的原 #1514）：等待/活性辅助器**被违反时必须失败**，不能挂死。

`tests/web/` 里两个共享辅助器是这段判据的现场：

- `test_board_broadcaster.py::_read_until_pong` 有 50 **帧**上限，但单次
  `ws.receive_text()` 没有外层**时间**界——读循环真断了时它永久阻塞，用例挂死而不是失败；
- `test_web_ws_relay.py::_recv_until` 有 `asyncio.wait_for`，但超时后 `except
  TimeoutError: pass` 把异常吞了并返回半截帧列表 ⇒ 调用方拿到的是"看起来正常"的
  空/短列表，失败点无法归因（聚合方案簇 C 的原话：**不能把所有超时都称为假绿**，
  要逐调用方确认判据）。

本文件用**替身 ws 与 SSE 响应**直接钉这些语义（替身用例不启服务器，跑得快且不怕负载）：
被违反时必须在有限时间内抛出、且错误里带得出等待点，而不是返回半截结果。
例外：#1761 的 3 个 `bounded_*` 反控起本地 TCP 替身 `_HangingHttpServer`
（`127.0.0.1` 随机端口）以覆盖真实的「等响应头 / 等 body」回流路径；#1765 的
`test_ws_auth_ws_receive_is_bounded_and_names_its_wait_point` 直接调真实用例函数
（起真实 uvicorn，随机端口 127.0.0.1）以走真实 httpx2 anyio TaskGroup 路径。
只有 #1765 这条起真实服务：墙钟上界用宽值 30s（与 `tests/web/test_metrics.py:400`
先例同值，含服务起停；挂死路径是 300s 看门狗），其余用例仍不启服务器。

变异判据（改完必须复跑，见回报）：

- `bounded_ws_receive`（共享实现现在 `tests/web/_harness.py`；board 的
  `_receive_text_within` 仅为薄包装）：去掉 **worker 线程 + `result.get(timeout=…)`**
  那层（内层 `wait_for` 只挡得住"portal 还能跑"的情况，portal 本身卡死时它是冗余的），
  `tests/web/test_board_broadcaster.py` 的
  `test_pong_wait_is_bounded_when_portal_loop_stalls` /
  `test_permanent_portal_stall_is_confined_to_a_supervised_child[receive…]` 必须红。
  **本文件不杀这条变异**：本文件的替身 portal 永远能跑，内层 `wait_for` 自己就能
  有界收场，所以本文件仍 10 passed（要杀它需要 `call` 自己卡死的替身 portal）；
- `_recv_until`：把 `partial_ok` 默认改回 True，本文件必须红；
- `iter_sse_lines`：去掉单次 `anext` 外层的 `async with asyncio.timeout(timeout)`
  （#1746），本文件的静默 SSE 反控用例必须挂死并被外层 pytest test_timeout
  杀掉（不是 0.3s 内 AssertionError）；恢复 deadline 后转绿。
- `bounded_stream`/`bounded_post`/`bounded_aread`（#1761）：去掉任一 helper 的
  `async with asyncio.timeout(timeout)` 层，对应反控节点（永不回响应头 / 永不回
  body 的本地 TCP 夹具）必须挂死并被 `pytest -o test_timeout=4` 的看门狗以
  `[test-timeout]` 杀掉（rc=1）；恢复 deadline 后转绿。
- `tests/web/test_ws_auth.py:461-463`（#1765）：去掉 `asyncio.wait_for` 改回裸
  `await ws.receive_text()`，本文件的
  `test_ws_auth_ws_receive_is_bounded_and_names_its_wait_point` 必须挂死并被
  `pytest -o test_timeout=10` 的看门狗以 `[test-timeout]` 杀掉（rc=1）；恢复
  deadline 后转绿。
- `bounded_ws_receive`（#1766，`tests/web/_harness.py`）：把超时改极大（如 3600，内/
  外两层同时失效）或同时拿掉内层 `wait_for` 与外层 `result.get(timeout=…)`，本文件的
  `test_bounded_ws_receive_fails_within_deadline_when_ws_stays_silent` 必须挂死并被
  `pytest -o test_timeout=4` 的看门狗以 `[test-timeout]` 杀掉（rc=1）；恢复
  deadline 后同命令转绿。**仅**拿掉外层 `result.get(timeout=…)` 时本文件不杀这一支
  （`_FakePortal.call` = `asyncio.run`，内层 `wait_for(0.8×timeout)` 自己就能有界返回，
  实测 1 passed）：该支由 `test_board_broadcaster.py` 的
  `test_permanent_portal_stall_is_confined_to_a_supervised_child[receive…]` 钉住
  （其替身 portal 会卡死）。（`_SilentWs` 无 `receive_text` 方法，换回裸
  `ws.receive_text()` 会 `AttributeError` 秒红而非挂死，不作为变异候选。）
"""

from __future__ import annotations

import asyncio
import json
import time
from typing import Self

import pytest

from tests.web import _harness as harness
from tests.web.test_board_broadcaster import _drain_blocking, _read_until_pong
from tests.web.test_web_ws_relay import _recv_until


class _FakePortal:
    """starlette `TestClient` 的 portal 替身：把协程跑在自己的循环里。"""

    def call(self, fn, *args):
        return asyncio.run(fn(*args))


class _NeverReceivingSendRx:
    """`_send_rx` 替身：`receive()` 永不返回（模拟读循环已断的死连接）。"""

    async def receive(self):
        await asyncio.sleep(3600)


class _SilentWs:
    """对端永不发帧的 ws 替身（board 辅助器用的那一套接口）。"""

    def __init__(self) -> None:
        self.portal = _FakePortal()
        self._send_rx = _NeverReceivingSendRx()
        self.sent: list[str] = []

    def send_text(self, data: str) -> None:
        self.sent.append(data)

    def _raise_on_close(self, message) -> None:  # pragma: no cover - 不会走到
        raise AssertionError(f"不该收到消息：{message!r}")


class _SingleFrameSendRx:
    """`_send_rx` 替身：一次 `receive()` 立刻返回一帧文本消息。"""

    def __init__(self, text: str) -> None:
        self._text = text

    async def receive(self):
        return {"type": "websocket.send", "text": self._text}


class _SingleFrameWs:
    """正常出帧的 ws 替身（同步 TestClient 接口，供 `bounded_ws_receive` 正常路径）。"""

    def __init__(self, text: str) -> None:
        self.portal = _FakePortal()
        self._send_rx = _SingleFrameSendRx(text)

    def _raise_on_close(self, message) -> None:
        assert message["type"] != "websocket.close", message


def test_bounded_ws_receive_fails_within_deadline_when_ws_stays_silent() -> None:
    """反控（#1766）：永不发帧的同步 ws ⇒ 短 deadline 内 AssertionError 且点名等待点。"""
    ws = _SilentWs()
    started = time.monotonic()
    with pytest.raises(AssertionError) as excinfo:
        harness.bounded_ws_receive(
            ws, timeout=0.3, wait_point="bounded_ws_receive 静默反控的等待点"
        )
    elapsed = time.monotonic() - started

    message = str(excinfo.value)
    assert elapsed < 5.0, f"bounded_ws_receive 无界：{elapsed:.1f}s 才失败（应 ~0.3s）"
    assert "bounded_ws_receive 静默反控的等待点" in message, f"未点名等待点：{message}"


def test_bounded_ws_receive_returns_text_when_a_frame_arrives() -> None:
    """正常路径不受影响：`_SingleFrameWs` 立即出帧 ⇒ 原样返回文本。"""
    text = json.dumps({"type": "pong"})
    assert harness.bounded_ws_receive(_SingleFrameWs(text), wait_point="正常出帧") == text


def test_bounded_ws_receive_rejects_non_positive_or_infinite_timeout() -> None:
    """非法 deadline（0/负/NaN/inf）立刻 ValueError，不退化成无界读。"""
    for bad in (0.0, -1.0, float("inf"), float("nan")):
        with pytest.raises(ValueError):
            harness.bounded_ws_receive(
                _SingleFrameWs("{}"), timeout=bad, wait_point="非法 deadline"
            )


def test_read_until_pong_fails_within_a_bound_instead_of_hanging() -> None:
    """marker 永不出现 ⇒ 有界失败，错误里点名等待点（原票验收框 ①）。"""
    ws = _SilentWs()
    started = time.monotonic()
    with pytest.raises(AssertionError) as excinfo:
        _read_until_pong(ws, timeout=0.4)
    elapsed = time.monotonic() - started

    assert elapsed < 5.0, f"辅助器没有时间界：{elapsed:.1f}s 才返回（应 ~0.4s 失败）"
    assert "pong" in str(excinfo.value), f"失败未点名等待点：{excinfo.value}"


def test_drain_blocking_is_bounded_end_to_end_when_no_frame_ever_arrives() -> None:
    """整条 `_drain_blocking` 也必须有界（每轮 receive 有界 ⇒ 总时长有界）。

    钉的是 `_receive_text_within` 的 worker + `result.get` 那层：内层 `wait_for`
    在替身 ws 上也会超时，所以真正兜住"portal 卡死"的是外层。注意**本用例不杀**
    "去掉 worker 层"这条变异——本文件的替身 portal 永远能跑（`_FakePortal.call`
    直接 `asyncio.run`），内层 `wait_for` 已经足够；该变异由
    `tests/web/test_board_broadcaster.py` 的两条 portal-stall 用例钉住。
    本用例钉的是这里的可观测契约：静默 ws 上多轮 drain 必须**有界失败**而不是挂死。
    """
    ws = _SilentWs()
    started = time.monotonic()
    with pytest.raises(AssertionError):
        _drain_blocking(ws, settle=0.0, timeout=0.3)
    elapsed = time.monotonic() - started
    assert elapsed < 20.0, f"多轮 drain 累加成无界等待：{elapsed:.1f}s"


@pytest.mark.asyncio
async def test_ws_auth_ws_receive_is_bounded_and_names_its_wait_point(
    tmp_path, monkeypatch,
) -> None:
    """#1765：钉住真实被改行 `test_ws_auth.py` 的 WS 收帧 deadline。

    把 app 里的 `handle_websocket` 换成「accept 后只读不回帧」的静默处理器，
    并把 `tests/web/test_ws_auth.py._WS_RECEIVE_TIMEOUT_SECONDS` 调成 0.3s，
    然后**直接 await 真实用例函数**（不复制调用形态）：超时必须抛顶层
    `AssertionError`（不是 ExceptionGroup）且点名等待点，耗时 < 30.0s
    （含真实 uvicorn 起停；挂死路径是 300s 看门狗）。
    """
    from tests.web import test_ws_auth

    silent_calls: list[bool] = []

    async def _silent_handle_websocket(websocket, state) -> None:
        silent_calls.append(True)
        await websocket.accept()
        await asyncio.sleep(3600)

    monkeypatch.setattr(
        "agent_harness.web.websocket.handle_websocket", _silent_handle_websocket
    )
    monkeypatch.setattr(test_ws_auth, "_WS_RECEIVE_TIMEOUT_SECONDS", 0.3)
    started = time.monotonic()
    with pytest.raises(AssertionError) as excinfo:
        await test_ws_auth.test_unauthorized_handshake_starts_no_session_work(tmp_path)
    elapsed = time.monotonic() - started

    assert silent_calls, "静默处理器没被调用：路径没走到带凭据的连接"
    assert "pong" in str(excinfo.value), f"失败未点名等待点：{excinfo.value}"
    # 真实 uvicorn 起停 ~3s 且并发敏感（终审 P2-1 实测 3 并发 >5s）；上界与
    # tests/web/test_metrics.py:400 先例同值 30s，挂死路径是 300s 看门狗。
    assert elapsed < 30.0, (
        f"WS 收帧用例未在有界时间内返回（含真实服务起停）：{elapsed:.1f}s"
    )


class _RecordingWs:
    """给 `_recv_until` 用的替身：按剧本吐帧，剧本耗尽后静默。

    `receive_text` 与 httpx2 同签名（带 `timeout` 参数），超时抛 `TimeoutError`。
    """

    def __init__(self, frames: list[dict]) -> None:
        self._frames = list(frames)
        self.calls = 0

    async def receive_text(self, timeout: float | None = None) -> str:
        self.calls += 1
        if self._frames:
            return json.dumps(self._frames.pop(0))
        await asyncio.sleep(timeout if timeout is not None else 0.05)
        raise TimeoutError


@pytest.mark.asyncio
async def test_recv_until_raises_when_the_predicate_never_holds() -> None:
    """条件永不成立 ⇒ 抛错并带上等待点与已收帧数，**不**返回半截列表。"""
    ws = _RecordingWs([{"type": "snapshot"}, {"type": "ping"}])
    with pytest.raises(AssertionError) as excinfo:
        await _recv_until(
            ws, lambda fs: any(f.get("type") == "done" for f in fs), timeout=0.3
        )
    message = str(excinfo.value)
    assert "done" in message or "predicate" in message, message
    assert "2" in message, f"应报出已收帧数（2），实际：{message}"


@pytest.mark.asyncio
async def test_recv_until_keeps_the_partial_frames_contract_when_opted_in() -> None:
    """显式 opt-in 的"短窗口、预期为空"用法照旧返回已收帧（既有断言不被削弱）。"""
    ws = _RecordingWs([{"type": "snapshot"}])
    frames = await _recv_until(
        ws,
        lambda fs: any(f.get("type") == "event" for f in fs),
        timeout=0.2,
        partial_ok=True,
    )
    assert frames == [{"type": "snapshot"}]


@pytest.mark.asyncio
async def test_recv_until_returns_as_soon_as_the_predicate_holds() -> None:
    """正常路径不受影响：一次命中即返回（不把超时当常规路径）。"""
    ws = _RecordingWs([{"type": "snapshot"}])
    frames = await _recv_until(ws, lambda fs: bool(fs), timeout=2.0)
    assert frames == [{"type": "snapshot"}]
    assert ws.calls == 1, f"命中后不应继续收帧（实收 {ws.calls} 次）"


@pytest.mark.asyncio
async def test_recv_until_bounds_a_single_receive_not_just_the_loop() -> None:
    """外层 deadline 必须真正包住**单次** receive（原票验收框 ①的后半句）。"""
    seen_timeouts: list[float | None] = []

    class _SlowWs:
        async def receive_text(self, timeout: float | None = None) -> str:
            seen_timeouts.append(timeout)
            await asyncio.sleep(3600)

    started = time.monotonic()
    with pytest.raises(AssertionError):
        await _recv_until(_SlowWs(), lambda fs: bool(fs), timeout=0.3)
    elapsed = time.monotonic() - started

    assert elapsed < 5.0, f"单次 receive 无界：{elapsed:.1f}s"
    assert seen_timeouts and seen_timeouts[0] is not None, (
        "单次 receive 必须自带 deadline（不能只靠外层 wait_for 取消）"
    )
    assert seen_timeouts[0] <= 0.3 + 1e-6, seen_timeouts


class _SilentSseResponse:
    """SSE 响应替身：连接建立后**永不发帧**（`aiter_lines` 卡在首次读）。"""

    def __init__(self) -> None:
        self.closed = False

    async def aiter_lines(self):
        try:
            await asyncio.sleep(3600)
            yield ""  # pragma: no cover - 永不抵达
        finally:
            self.closed = True


class _ScriptedSseResponse:
    """按剧本逐行吐 SSE 的响应替身；行间可延迟（仿真 keepalive / 长流）。"""

    def __init__(self, lines: list[str], gap: float = 0.0) -> None:
        self._lines = list(lines)
        self._gap = gap
        self.closed = False

    async def aiter_lines(self):
        try:
            for line in self._lines:
                if self._gap:
                    await asyncio.sleep(self._gap)
                yield line
        finally:
            self.closed = True


@pytest.mark.asyncio
async def test_iter_sse_lines_fails_within_deadline_when_no_frame_ever_arrives() -> None:
    """反控（#1746）：永不发帧的 SSE ⇒ deadline 内 AssertionError，点名等待点。"""
    response = _SilentSseResponse()
    started = time.monotonic()
    with pytest.raises(AssertionError) as excinfo:
        async for _line in harness.iter_sse_lines(
            response, "POST /api/sessions 首帧 session_id", timeout=0.3
        ):
            pass  # pragma: no cover - 不会收到行
    elapsed = time.monotonic() - started

    message = str(excinfo.value)
    assert elapsed < 5.0, f"iter_sse_lines 无界：{elapsed:.1f}s 才失败（应 ~0.3s）"
    assert "POST /api/sessions 首帧 session_id" in message, f"未点名等待点：{message}"
    assert "已读 0 行" in message, message
    assert response.closed, "失败后应关闭底层行迭代器"


@pytest.mark.asyncio
async def test_iter_sse_lines_yields_all_lines_and_closes_on_eof() -> None:
    """正常路径不受影响：逐行原样吐出，EOF 后关闭底层迭代器。"""
    response = _ScriptedSseResponse(["data: a", "", ": ping", "data: b"])
    lines = [line async for line in harness.iter_sse_lines(response, "到流结束")]
    assert lines == ["data: a", "", ": ping", "data: b"]
    assert response.closed


@pytest.mark.asyncio
async def test_iter_sse_lines_deadline_is_per_read_not_total_stream() -> None:
    """deadline 包住单次读而非整条流：行间隔 < timeout 的长流可超过 timeout 总时长。"""
    response = _ScriptedSseResponse(
        [f"data: {i}" for i in range(1, 25)], gap=0.05,
    )
    started = time.monotonic()
    lines = [
        line
        async for line in harness.iter_sse_lines(response, "长流每行间隔", timeout=1.0)
    ]
    elapsed = time.monotonic() - started
    assert lines == [f"data: {i}" for i in range(1, 25)]
    assert elapsed > 1.0, f"夹具没让总时长超过单次 deadline（{elapsed:.2f}s）"


@pytest.mark.asyncio
async def test_iter_sse_lines_rejects_non_positive_or_infinite_timeout() -> None:
    """调用方显式给非法 deadline 时立刻报 ValueError，不退化成无界读。"""
    for bad in (0.0, -1.0, float("inf"), float("nan")):
        with pytest.raises(ValueError):
            async for _line in harness.iter_sse_lines(
                _ScriptedSseResponse([]), "非法 deadline", timeout=bad
            ):
                pass  # pragma: no cover


class _HangingHttpServer:
    """本地 TCP 替身：按 `mode` 在响应不同阶段挂住（#1761 反控夹具）。

    - `never_headers`：读完请求头后**永不回响应头**（`bounded_stream` 入口 /
      `bounded_post` 等响应）。
    - `never_body`：立刻回 200 + `Content-Length`，**永不回 body**
      （`bounded_aread` 等响应体）。

    记录 `accepted`（接受连接事件）与 `closed`（客户端关连接事件）：`closed` 置位
    可证超时路径确实关掉了底层连接，而不是留着一条悬空 TCP 连接等进程退出。
    """

    def __init__(self, mode: str) -> None:
        self.mode = mode
        self.accepted = asyncio.Event()
        self.closed = asyncio.Event()
        self._server: asyncio.AbstractServer | None = None
        self.port = 0

    async def __aenter__(self) -> Self:
        self._server = await asyncio.start_server(self._handle, "127.0.0.1", 0)
        self.port = self._server.sockets[0].getsockname()[1]
        return self

    async def __aexit__(self, *exc) -> None:
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self.accepted.set()
        try:
            await reader.readuntil(b"\r\n\r\n")
            if self.mode == "never_body":
                writer.write(
                    b"HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\n"
                    b"Content-Length: 100\r\n\r\n"
                )
                await writer.drain()
            # 两种模式都在这里等客户端关连接（读返回 EOF 即关）：超时路径若没关
            # 连接，本协程会一直挂着、`closed` 不置位，用例超时失败。
            while await reader.read(1024):
                pass
        except (asyncio.IncompleteReadError, ConnectionError):
            pass
        finally:
            self.closed.set()
            writer.close()


class _RecordingStreamContext:
    """`client.stream(...)` 替身：`__aenter__` 永不返回（无响应头），支持 `async with`。"""

    def __init__(self) -> None:
        self.entered = 0
        self.exited = 0

    async def __aenter__(self):
        self.entered += 1
        await asyncio.sleep(3600)

    async def __aexit__(self, *exc):  # pragma: no cover - 超时路径不会走到
        self.exited += 1


class _FakeClient:
    """只提供 `stream` 的 client 替身：`stream` 产出 `_RecordingStreamContext`。"""

    def __init__(self) -> None:
        self.contexts: list[_RecordingStreamContext] = []

    def stream(self, *args, **kwargs):
        ctx = _RecordingStreamContext()
        self.contexts.append(ctx)
        return ctx


@pytest.mark.asyncio
async def test_bounded_stream_fails_within_deadline_when_server_never_sends_headers() -> None:
    """反控（#1761）：服务端只收请求不回响应头 ⇒ deadline 内 AssertionError 点名等待点。"""
    import httpx2

    async with (
        _HangingHttpServer("never_headers") as server,
        httpx2.AsyncClient(timeout=None) as client,
    ):
        started = time.monotonic()
        with pytest.raises(AssertionError) as excinfo:
            async with harness.bounded_stream(
                client, "POST", f"http://127.0.0.1:{server.port}/api/sessions",
                "POST /api/sessions 首个 tool/approval-requested",
                timeout=0.3, json={"task": "慢任务"},
            ):
                pass  # pragma: no cover - 不会进入流
        elapsed = time.monotonic() - started

        message = str(excinfo.value)
        assert elapsed < 5.0, f"bounded_stream 无界：{elapsed:.1f}s 才失败（应 ~0.3s）"
        assert "POST /api/sessions 首个 tool/approval-requested" in message, message
        assert server.accepted.is_set(), "夹具没收到请求，反控没测到目标路径"
        await asyncio.wait_for(server.closed.wait(), timeout=2.0)


@pytest.mark.asyncio
async def test_bounded_post_fails_within_deadline_when_server_never_responds() -> None:
    """反控（#1761）：服务端收请求后不回响应 ⇒ deadline 内 AssertionError 点名等待点。"""
    import httpx2

    async with (
        _HangingHttpServer("never_headers") as server,
        httpx2.AsyncClient(timeout=None) as client,
    ):
        started = time.monotonic()
        with pytest.raises(AssertionError) as excinfo:
            await harness.bounded_post(
                client, f"http://127.0.0.1:{server.port}/api/sessions/s1/approve",
                "POST /api/sessions/s1/approve（批准审批卡）",
                timeout=0.3, json={"decision": "approve"},
            )
        elapsed = time.monotonic() - started

        message = str(excinfo.value)
        assert elapsed < 5.0, f"bounded_post 无界：{elapsed:.1f}s 才失败（应 ~0.3s）"
        assert "POST /api/sessions/s1/approve（批准审批卡）" in message, message
        assert server.accepted.is_set(), "夹具没收到请求，反控没测到目标路径"
        await asyncio.wait_for(server.closed.wait(), timeout=2.0)


@pytest.mark.asyncio
async def test_bounded_aread_fails_within_deadline_when_body_never_arrives() -> None:
    """反控（#1761）：已回响应头、body 永不回 ⇒ `bounded_aread` deadline 内 AssertionError。"""
    import httpx2

    async with (
        _HangingHttpServer("never_body") as server,
        httpx2.AsyncClient(timeout=None) as client,
        harness.bounded_stream(
            client, "GET", f"http://127.0.0.1:{server.port}/api/sessions/s1/events",
            "GET /api/sessions/s1/events 响应头", timeout=2.0,
        ) as response,
    ):
        started = time.monotonic()
        with pytest.raises(AssertionError) as excinfo:
            await harness.bounded_aread(
                response, "GET /api/sessions/s1/events 非 200 响应体", timeout=0.3,
            )
        elapsed = time.monotonic() - started

        message = str(excinfo.value)
        assert elapsed < 5.0, f"bounded_aread 无界：{elapsed:.1f}s 才失败（应 ~0.3s）"
        assert "GET /api/sessions/s1/events 非 200 响应体" in message, message
        assert server.accepted.is_set(), "夹具没收到请求，反控没测到目标路径"
        await asyncio.wait_for(server.closed.wait(), timeout=2.0)


@pytest.mark.asyncio
async def test_bounded_helpers_reject_non_positive_or_infinite_timeout() -> None:
    """调用方显式给非法 deadline 时立刻报 ValueError，不退化成无界等待。"""
    for bad in (0.0, -1.0, float("inf"), float("nan")):
        with pytest.raises(ValueError):
            async with harness.bounded_stream(
                _FakeClient(), "POST", "http://127.0.0.1:1/x", "非法 deadline", timeout=bad,
            ):
                pass  # pragma: no cover
        with pytest.raises(ValueError):
            await harness.bounded_post(
                _FakeClient(), "http://127.0.0.1:1/x", "非法 deadline", timeout=bad,
            )
        with pytest.raises(ValueError):
            await harness.bounded_aread(_SilentSseResponse(), "非法 deadline", timeout=bad)
