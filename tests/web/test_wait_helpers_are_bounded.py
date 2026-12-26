"""#1514（并入章节的原 #1514）：等待/活性辅助器**被违反时必须失败**，不能挂死。

`tests/web/` 里两个共享辅助器是这段判据的现场：

- `test_board_broadcaster.py::_read_until_pong` 有 50 **帧**上限，但单次
  `ws.receive_text()` 没有外层**时间**界——读循环真断了时它永久阻塞，用例挂死而不是失败；
- `test_web_ws_relay.py::_recv_until` 有 `asyncio.wait_for`，但超时后 `except
  TimeoutError: pass` 把异常吞了并返回半截帧列表 ⇒ 调用方拿到的是"看起来正常"的
  空/短列表，失败点无法归因（聚合方案簇 C 的原话：**不能把所有超时都称为假绿**，
  要逐调用方确认判据）。

本文件用**替身 ws 与 SSE 响应**直接钉这些语义（不启服务器，跑得快且不怕负载）：
被违反时必须在有限时间内抛出、且错误里带得出等待点，而不是返回半截结果。

变异判据（改完必须复跑，见回报）：

- `_receive_text_within`：去掉 **worker 线程 + `result.get(timeout=…)`** 那层（内层
  `wait_for` 只挡得住"portal 还能跑"的情况，portal 本身卡死时它是冗余的），
  `tests/web/test_board_broadcaster.py` 的
  `test_pong_wait_is_bounded_when_portal_loop_stalls` /
  `test_permanent_portal_stall_is_confined_to_a_supervised_child[receive…]` 必须红。
  **本文件不杀这条变异**：本文件的替身 portal 永远能跑，内层 `wait_for` 自己就能
  有界收场，所以本文件仍 10 passed（要杀它需要 `call` 自己卡死的替身 portal）；
- `_recv_until`：把 `partial_ok` 默认改回 True，本文件必须红；
- `iter_sse_lines`：去掉单次 `anext` 外层的 `async with asyncio.timeout(timeout)`
  （#1746），本文件的静默 SSE 反控用例必须挂死并被外层 pytest test_timeout
  杀掉（不是 0.3s 内 AssertionError）；恢复 deadline 后转绿。
"""

from __future__ import annotations

import asyncio
import json
import time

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
