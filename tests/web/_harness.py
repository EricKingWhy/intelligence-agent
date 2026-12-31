"""`tests/web` 真实 uvicorn 服务器接缝（#1534）。

按**等价生命周期**收容重复 helper：起服务（启动 deadline + 启动失败 reap）、
拆服务、建会话，以及 #1746 的 SSE 有界读辅助器 `iter_sse_lines`（单次读
deadline，超时抛带等待点的 AssertionError）、#1761 的入口/非流读有界包装
（`bounded_stream`/`bounded_post`/`bounded_aread`: 单次等待 deadline，超时抛
带等待点的 AssertionError）与 #1766 的同步 WS 收帧有界包装
`bounded_ws_receive`（上移自 `test_board_broadcaster.py` 的
`_receive_text_within`，保留 `board-receive` worker 线程名）。只收容证实等价的
实现；带专属 monkeypatch / 请求载荷差异的文件保留一层薄 wrapper，调用点不动
（差异逐组记在 `docs/1534-test-harness-cohesion.md`）。

回收边界：本模块只负责**调用方 teardown 路径**（启动失败 / 断言失败 / 取消时
经 try/finally + `shutdown_test_server` 真实回收 serve_task 与 lifespan task）。
看门狗 `os._exit(1)` 的进程级回收不在本票范围（#1702）。
"""

from __future__ import annotations

import asyncio
import json
import math
import queue
import threading
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from functools import lru_cache
from typing import Any

#: SSE 帧前缀（`test_progress_api` / `test_artifacts_api` /
#: `test_session_list_workspace` 等仍自带的 `_DATA_PREFIX = "data:"` 同值）。
DATA_PREFIX = "data:"

#: SSE 行读的单次等待上限（秒）。产品 SSE 每 `SSE_PING_INTERVAL_SECONDS = 2`
#: 秒下发一条 keepalive 注释帧（`src/agent_harness/web/app.py::SSE_PING_INTERVAL_SECONDS`），
#: 10s = 连续 5 个 ping 周期没有任何字节到达才判定读挂死。
SSE_LINE_TIMEOUT_SECONDS = 10.0

#: 同步 WS 单次收帧的等待上限（秒），与 `SSE_LINE_TIMEOUT_SECONDS` 同值。
WS_RECEIVE_TIMEOUT_SECONDS = 10.0

#: 起服务的总 deadline。取代 15 份裸 `for _ in range(100): sleep(0.05)`：那些
#: 写法起不来时只 `assert server.started`，既无归因也不 reap 已经起来的任务。
SERVER_START_TIMEOUT_SECONDS = 30.0
_POLL_SECONDS = 0.05


def make_settings(tmp_path, **overrides: Any):
    """测试服务端统一 Settings：不读 .env、工作区进 tmp_path、假 API key。"""
    from agent_harness.config import Settings

    return Settings(
        _env_file=None, workspace_dir=str(tmp_path), model_api_key="sk-test", **overrides,
    )


async def start_test_server(
    tmp_path,
    monkeypatch=None,
    *,
    app=None,
    model_factory=None,
    settings_kwargs: dict[str, Any] | None = None,
    allow_testserver: bool = True,
):
    """起真实 uvicorn（port=0），返回 `(server, serve_task, port, app)`。

    启动失败 / 超时：在函数内 reap 已起的 serve_task 与 lifespan task、并关掉
    可能已绑定的监听 socket，再把捕获到的异常抛给调用方——deadline 到期时是
    `TimeoutError`；serve_task 自己失败时是它抛的那个异常（如 `RuntimeError`）；
    取消路径是 `CancelledError`。

    已知边界（uvicorn 决定，非本模块可改）：lifespan 启动失败时 uvicorn 于
    `Server.startup` 内 `sys.exit(3)`，这个 `SystemExit(3)` 由事件循环直接抛出
    （不经本函数的 `except`），pytest 把它记在当前用例上、进程继续。所以这里的
    reap 只管 `Exception` / `CancelledError`。
    """
    import uvicorn

    if app is None:
        from agent_harness.web.app import create_app

        if model_factory is not None:
            assert monkeypatch is not None, "注入模型工厂时必须给 monkeypatch"
            monkeypatch.setattr(
                "agent_harness.assembly.create_chat_model", model_factory
            )
        app = create_app(
            make_settings(tmp_path, **(settings_kwargs or {})),
            allow_testserver=allow_testserver,
        )

    lifespan_task = None

    async def _track_lifespan_task(scope, receive, send):
        nonlocal lifespan_task
        if scope["type"] == "lifespan":
            lifespan_task = asyncio.current_task()
        await app(scope, receive, send)

    config = uvicorn.Config(
        _track_lifespan_task, host="127.0.0.1", port=0,
        log_level="error", lifespan="on",
    )
    server = uvicorn.Server(config)
    serve_task = asyncio.create_task(server.serve())
    startup_timeout = asyncio.timeout(SERVER_START_TIMEOUT_SECONDS)
    try:
        async with startup_timeout:
            while not server.started:
                if serve_task.done():
                    await serve_task
                    raise RuntimeError("Uvicorn exited before startup completed")
                await asyncio.sleep(_POLL_SECONDS)
    except (Exception, asyncio.CancelledError) as exc:
        server.should_exit = True
        if not serve_task.done():
            serve_task.cancel()
        await asyncio.gather(serve_task, return_exceptions=True)
        if lifespan_task is not None and not lifespan_task.done():
            lifespan_task.cancel()
            await asyncio.gather(lifespan_task, return_exceptions=True)
        # deadline 可能落在「已绑定、未 started」的窗口里：那时 serve_task 被 cancel
        # 掉，uvicorn 的 `serve()` 来不及关 `asyncio.Server`，端口会一直占着。
        _close_listening_sockets(server)
        if startup_timeout.expired():
            raise TimeoutError(
                f"Uvicorn did not start within {SERVER_START_TIMEOUT_SECONDS:g}s"
            ) from exc
        raise
    port = server.servers[0].sockets[0].getsockname()[1]
    return server, serve_task, port, app


async def shutdown_test_server(server, serve_task, *, grace: float = 1.0) -> None:
    """拆服务：先优雅停，退不干净再取消。

    原先 15 份 `_shutdown` 一律 `should_exit = True` 后立刻 `cancel()`：serve_task
    被取消时 uvicorn 来不及关监听 socket、也跑不到 lifespan shutdown，于是
    watchtower / ask-user ticker 这类后台任务留在事件循环里，端口在用例结束后
    仍不可重绑（#1534 AC2 的"回收"正是在这里不成立）。先给 `should_exit` 一次
    机会（无在途连接时约 0.2s，顺带跑完 lifespan shutdown）；有在途 SSE/WS
    连接不退时在 `grace` 秒后 cancel——**取消来源与旧实现相同**（uvicorn
    shutdown → `AppState.shutdown()` → `RunManager.aclose()`），只是时序推迟至多
    `grace` 秒，可观察断言不变（代价：这类用例的 teardown 多约 1s）。

    已知边界：有在途连接时走的是 cancel 分支，**只保证 serve_task 结束与监听
    socket 关闭，不保证 lifespan shutdown 跑完**（uvicorn 侧 `LifespanOn.main`
    可能仍是取消收尾）。需要精确 lifespan 收尾的用例应在调用前先关掉自己的流。
    """
    server.should_exit = True
    try:
        await asyncio.wait_for(asyncio.shield(serve_task), grace)
        return
    except TimeoutError:
        # 只有 serve_task **自己**抛的 TimeoutError 才上抛；grace 到期（`wait_for`
        # 抛的）走下面的 cancel 兜底。按异常种类判，不按 `done()` 判——上一版在
        # serve_task 以超时完成时也会错误地上抛。
        if serve_task.done() and not serve_task.cancelled():
            exc = serve_task.exception()
            if isinstance(exc, TimeoutError):
                # 上抛前同样补关：serve_task 以超时结束不等于监听 socket 已关。
                _close_listening_sockets(server)
                raise
    except asyncio.CancelledError:
        # 调用方自己被取消：仍要收掉 serve_task，再把取消传出去。
        serve_task.cancel()
        await asyncio.gather(serve_task, return_exceptions=True)
        _close_listening_sockets(server)
        raise
    serve_task.cancel()
    await asyncio.gather(serve_task, return_exceptions=True)
    _close_listening_sockets(server)


def _close_listening_sockets(server) -> None:
    """取消路径上补关监听 socket。

    `uvicorn.Server.serve()` 的 `finally` 只在 `shutdown()` 跑过时关 socket；在
    `main_loop()` 里被 cancel 时它来不及关，端口就一直占着（旧 15 份 `_shutdown`
    的"端口不可重绑"正是这个）。这里同步关——不 await，所以在被取消的上下文里
    也能执行。uvicorn 自己关的也是 `asyncio.Server.close()`（不是 socket 对象）。
    """
    for srv in getattr(server, "servers", None) or []:
        try:
            srv.close()
        except (AttributeError, OSError):
            pass


def session_id_from_sse(resp) -> str:
    """从完整 SSE 响应体里取第一个带 session_id 的帧。"""
    frames = [
        json.loads(line[len(DATA_PREFIX):].strip())
        for line in resp.text.splitlines()
        if line.startswith(DATA_PREFIX)
    ]
    session_id = next((f["session_id"] for f in frames if f.get("session_id")), None)
    assert session_id, f"SSE 流里没有 session_id：{frames[:3]}"
    return str(session_id)


async def iter_sse_lines(
    response,
    wait_point: str,
    *,
    timeout: float = SSE_LINE_TIMEOUT_SECONDS,
) -> AsyncIterator[str]:
    """逐行读 SSE 流；**单次 `anext` 在 deadline 内**，超时抛带等待点的 AssertionError。

    形状借 #1514 `_recv_until(partial_ok=False)`（`tests/web/test_web_ws_relay.py::_recv_until`）：
    deadline 必须包住**单次读**、超时**失败**而不是返回半截结果，并在错误里点名等待点。
    这里每次 `anext(lines)` 各自 `async with asyncio.timeout(timeout)`——不是整条流的
    总 deadline：合法长流（follow=1 / 慢模型）只要每行间隔小于 `timeout` 就照常继续，
    只有连续 `timeout` 秒**没有任何字节**才判挂死（httpx2/httpx 的 `aiter_lines`
    都不接受 timeout 参数，逐次等下一行即逐次等一次读）。

    落点 `tests/web/_harness.py`：本 helper 收容基线（迁移前）32 个读点
    （`tests/web` 30 处 + 仓根 `tests/test_sse_disconnect.py`、
    `tests/recovery/test_approval_http_ack_kill.py` 2 处）；两处外部文件都经
    `tests.web._harness` 复用同一份（`pyproject.toml` 的
    `pythonpath = ["."]` 保证可导入），不逐文件复制。不进 `tests/conftest.py`：
    它不是 fixture/钩子，是测试侧显式调用的读辅助器（#1534 的 `_harness.py` 同属
    测试接缝层）。

    `response` 只要求有 `aiter_lines()`，且其返回值须是带 `aclose()` 的异步生成器
    （httpx 与 httpx2 的流式 `Response` 均满足）。
    """
    _validate_timeout(timeout)
    lines = response.aiter_lines()
    read_count = 0
    try:
        while True:
            try:
                async with asyncio.timeout(timeout):
                    line = await anext(lines)
            except StopAsyncIteration:
                return
            except TimeoutError:
                raise AssertionError(
                    f"SSE 读超时（{timeout:g}s 无新字节）：等待点「{wait_point}」"
                    f"未到达（已读 {read_count} 行）"
                ) from None
            read_count += 1
            yield line
    finally:
        await lines.aclose()


@lru_cache(maxsize=1)
def _timeout_exception_types() -> tuple[type[BaseException], ...]:
    """`asyncio.timeout` 的 `TimeoutError` + httpx/httpx2 的 `TimeoutException`。

    `httpx2.ReadTimeout`/`httpx.ReadTimeout` 既不继承内建 `TimeoutError` 也不继承
    `AssertionError`（#1761）；若某个调用点辅以有限 client timeout，bounded_* 也必须
    把它转成带等待点的 `AssertionError`。
    """
    import importlib

    types: list[type[BaseException]] = [TimeoutError]
    for module_name in ("httpx", "httpx2"):
        try:
            module = importlib.import_module(module_name)
        except ImportError:  # pragma: no cover - 两个库都是依赖
            continue
        exc = getattr(module, "TimeoutException", None)
        if isinstance(exc, type) and issubclass(exc, BaseException):
            types.append(exc)
    return tuple(types)


def _validate_timeout(timeout: float) -> None:
    if not math.isfinite(timeout) or timeout <= 0:
        raise ValueError("timeout must be a positive finite number")


@asynccontextmanager
async def bounded_stream(
    client,
    method: str,
    url: str,
    wait_point: str,
    *,
    timeout: float = SSE_LINE_TIMEOUT_SECONDS,
    **kwargs: Any,
):
    """`client.stream(...)` 的**入口**（等响应头 `__aenter__`）包单次 deadline。

    #1761：`AsyncClient(timeout=None)` 的 27 个 client（12 文件；`client.stream(...)`
    调用点共 31 处）在服务端不回响应头时永久阻塞；本 helper 只包入口，不包整条流
    （流内逐行读由 `iter_sse_lines` 的 per-read deadline 负责，合法长流不受影响）。
    超时抛带等待点的 `AssertionError` 而不是等 300s 看门狗。

    超时路径不调 `ctx.__aexit__`：生成器在 `__aenter__` 里被取消后再 `athrow` 会抛
    `RuntimeError: generator didn't stop after athrow()`（httpx2 实测）；被取消的
    stream 连接由 httpx/httpx2 的 transport 自己关闭（两库实测：超时后连接在 client
    上下文内关闭），调用方 `client.aclose()` 兜底。正常路径的 `finally` 传
    `__aexit__(None, None, None)`：stream 的 `__aexit__` 只负责关连接，不看异常类型。
    """
    _validate_timeout(timeout)
    context = client.stream(method, url, **kwargs)
    try:
        async with asyncio.timeout(timeout):
            response = await context.__aenter__()
    except _timeout_exception_types():
        raise AssertionError(
            f"SSE 入口超时（{timeout:g}s 未收到响应头）：等待点「{wait_point}」未到达"
        ) from None
    try:
        yield response
    finally:
        await context.__aexit__(None, None, None)


async def bounded_post(
    client,
    url: str,
    wait_point: str,
    *,
    timeout: float = SSE_LINE_TIMEOUT_SECONDS,
    **kwargs: Any,
):
    """`client.post(...)` 包单次 deadline；超时抛带等待点的 `AssertionError`（#1761）。"""
    _validate_timeout(timeout)
    try:
        async with asyncio.timeout(timeout):
            return await client.post(url, **kwargs)
    except _timeout_exception_types():
        raise AssertionError(
            f"POST 响应超时（{timeout:g}s 未收到响应）：等待点「{wait_point}」未到达"
        ) from None


async def bounded_aread(
    response,
    wait_point: str,
    *,
    timeout: float = SSE_LINE_TIMEOUT_SECONDS,
):
    """`response.aread()` 包单次 deadline；超时抛带等待点的 `AssertionError`（#1761）。"""
    _validate_timeout(timeout)
    try:
        async with asyncio.timeout(timeout):
            return await response.aread()
    except _timeout_exception_types():
        raise AssertionError(
            f"响应体读超时（{timeout:g}s 无新字节）：等待点「{wait_point}」未到达"
        ) from None


def _receive_text_in_portal(ws, timeout: float, wait_point: str) -> str:
    """Apply an async timeout while the TestClient portal is responsive."""
    portal = getattr(ws, "portal", None)
    if portal is None:
        raise AssertionError("WebSocket test session has no portal")
    send_rx = getattr(ws, "_send_rx", None)
    if send_rx is None:
        raise AssertionError("WebSocket test session has no receive stream")

    async def bounded_receive() -> str:
        message = await asyncio.wait_for(send_rx.receive(), timeout)
        ws._raise_on_close(message)
        return message["text"]

    try:
        return portal.call(bounded_receive)
    except TimeoutError:
        raise AssertionError(
            f"WebSocket receive timed out（{timeout:g}s async receive deadline，"
            f"内层 0.8× 预算）：等待点「{wait_point}」未到达"
        ) from None


def bounded_ws_receive(
    ws,
    *,
    timeout: float = WS_RECEIVE_TIMEOUT_SECONDS,
    wait_point: str,
) -> str:
    """同步 Starlette `TestClient` WS 的单次收帧 deadline（#1766）。

    Starlette 1.6.0 的 `WebSocketTestSession.receive_text()` 没有 timeout 形参
    （`portal.call(self._send_rx.receive)` 同步阻塞在 portal 线程）。两层 deadline：
    内层在 portal loop 里 `asyncio.wait_for(send_rx.receive(), timeout * 0.8)` ——
    正常路径的接收 deadline（有效 deadline = 0.8×timeout，如默认 10s→8s）；
    外层 daemon worker 线程 + `queue.Queue.get(timeout=timeout)` 是 portal 卡死时
    无法取消 `portal.call` 时的墙钟兜底。超时抛带 `wait_point` 的 `AssertionError`，
    而不是等 300s 看门狗；`_validate_timeout` 对非法 timeout 抛 `ValueError`。

    上移自 `test_board_broadcaster.py`（#1305 的 `_receive_text_within` /
    `_receive_text_in_portal`）：worker 线程名 `"board-receive"` 是该文件外部契约
    （test_board_broadcaster.py:174 / :267 / :332 按名判存活），不得改名。

    Starlette's private ``portal``, ``_send_rx`` and ``_raise_on_close`` members are
    used here; re-check this helper when upgrading Starlette. A permanently blocked
    portal cannot cancel the daemon worker's synchronous ``portal.call``. Tests that
    exercise that case must run in a child process supervised and terminated by the
    pytest parent.
    """
    _validate_timeout(timeout)

    result: queue.Queue[str | Exception] = queue.Queue(maxsize=1)

    def receive() -> None:
        try:
            result.put(_receive_text_in_portal(ws, timeout * 0.8, wait_point))
        except Exception as exc:  # noqa: BLE001 - propagate receive failures
            result.put(exc)

    worker = threading.Thread(target=receive, daemon=True, name="board-receive")
    worker.start()
    try:
        outcome = result.get(timeout=timeout)
    except queue.Empty:
        raise AssertionError(
            f"WebSocket receive exceeded its {timeout:g}s wall-clock deadline："
            f"等待点「{wait_point}」未到达"
        ) from None
    if isinstance(outcome, Exception):
        raise outcome
    return outcome


def create_session(
    client,
    *,
    task: str = "hi",
    model: str | None = None,
    extra: dict[str, Any] | None = None,
) -> str:
    """真 runtime + 替身模型建会话（跑完一轮），返回 session_id。

    `extra` 并入请求体（cwd / workspace / sandbox_backend / permission_mode 等）。
    """
    from unittest.mock import patch

    from langchain_core.messages import AIMessage

    from tests.scripted_model import ScriptedModel

    body: dict[str, Any] = {"task": task, "budget": {"local": {"max_agent_turns": 1}}}
    if model is not None:
        body["model"] = model
    if extra:
        body.update(extra)
    with patch(
        "agent_harness.assembly.create_chat_model",
        return_value=ScriptedModel(responses=[AIMessage(content="ok")]),
    ):
        resp = client.post("/api/sessions", json=body)
    assert resp.status_code == 200, resp.text
    return session_id_from_sse(resp)


def create_session_no_launch(client, payload: dict[str, Any] | None = None) -> str:
    """只建会话记录、不启动 run（`?launch=false`）。"""
    resp = client.post("/api/sessions?launch=false", json=payload or {})
    assert resp.status_code == 200, resp.text
    return resp.json()["session_id"]
