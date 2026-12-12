"""一次性工作区（`#307` R4 / AC「一次性工作区销毁后开发仓库没有副作用」）。

判据的重点是 **`deleted` 必须是核实过的结论**：`LocalSubprocessSandbox.delete()` 在
Windows 上会因 `.git/objects` 只读而静默失败（`rmtree(ignore_errors=True)`），原型实测
留下过整棵 `.git`。所以本文件既测"删干净了"，也测"删不掉时必须如实报 False"。
"""

from __future__ import annotations

import asyncio
import os
import threading
from pathlib import Path
from typing import Self

import pytest

from agent_harness.sandbox.local import LocalSubprocessSandbox
from evaluation.live_gate import repo
from evaluation.live_gate.workspace import (
    SUPPORTED_BACKENDS,
    _assert_env_allowlisted,
    _force_remove,
    create_workspace,
)


def test_workspace_is_created_outside_the_repo_and_supports_production_sandbox() -> None:
    workspace = create_workspace()
    try:
        root = workspace.root.resolve()
        assert root.exists()
        assert repo.REPO_ROOT not in root.parents, "工作区必须在仓库之外"
        assert isinstance(workspace.sandbox, LocalSubprocessSandbox)
        assert workspace.sandbox.workspace_root == root / "workspace"
        assert workspace.record.backend in SUPPORTED_BACKENDS
        assert workspace.record.disposable is True
        assert workspace.record.env_allowlisted is True
        assert workspace.record.deleted is False, "销毁前不得声称已删"
    finally:
        workspace.teardown()


def test_teardown_deletes_and_verifies() -> None:
    workspace = create_workspace()
    root = workspace.root
    # 造一个真实产物，并**在 sandbox 子目录之外**放一个会话轨迹目录（`ScenarioContext.session_root`
    # 就落在那里）：sandbox 的 `delete()` 管不到它，销毁必须由 `teardown()` 收口。
    (root / "workspace" / "notes.txt").write_text("live-gate-ok", encoding="utf-8")
    (root / "sessions" / "s").mkdir(parents=True)
    (root / "sessions" / "s" / "events.jsonl").write_text('{"type": "run/started"}\n', encoding="utf-8")
    record = workspace.teardown()
    assert record.deleted is True
    assert record.teardown == "sandbox.delete+force-remove", "刻意记下真走过的两步"
    assert not root.exists()


def test_teardown_falls_back_to_force_remove(monkeypatch: pytest.MonkeyPatch) -> None:
    """`sandbox.delete()` 抛错 ⇒ 走清只读位的兜底，并**如实记下**用了哪条路径。"""
    workspace = create_workspace()
    root = workspace.root

    def _boom() -> None:
        raise OSError("simulated")

    monkeypatch.setattr(workspace.sandbox, "delete", _boom)
    record = workspace.teardown()
    assert record.teardown == "sandbox.delete+force-remove(OSError)", "异常类型如实记进记录"
    assert record.deleted is True
    assert not root.exists()


def test_teardown_reports_failure_instead_of_pretending(monkeypatch: pytest.MonkeyPatch) -> None:
    """删不掉时 `deleted` 必须是 False —— 证据里的这条结论不允许是"我调用过删除"。"""
    workspace = create_workspace()
    root = workspace.root

    def _boom() -> None:
        raise OSError("simulated")

    monkeypatch.setattr(workspace.sandbox, "delete", _boom)
    monkeypatch.setattr("evaluation.live_gate.workspace._force_remove", lambda path: None)
    record = workspace.teardown()
    assert record.deleted is False
    assert record.teardown == "sandbox.delete+force-remove(OSError)"
    assert root.exists()
    assert record.workspace_ids, "身份仍要在场，便于人工清场"
    _force_remove(root)  # 人工清场，避免临时目录残留


def test_workspace_identity_is_a_hash_not_a_host_path() -> None:
    workspace = create_workspace()
    try:
        identity = workspace.record.workspace_ids[0]
        assert len(identity) == 16
        assert identity.isalnum()
        assert str(workspace.root) not in identity
        assert Path.home().name not in identity
    finally:
        workspace.teardown()


def test_env_passthrough_sandbox_is_rejected(tmp_path: Path) -> None:
    """`passthrough_env=True` 等于把 `.env` 交给模型可执行命令 —— Live Gate 拒绝在此取证。

    ⚠ 工作区必须落在 `tmp_path`：`LocalSubprocessSandbox.delete()` 是 `rmtree`，
    传仓库根进去会真删开发仓库（本用例只关心白名单判据，不该开这个面）。
    """
    sandbox = LocalSubprocessSandbox(workspace_root=tmp_path / "workspace", passthrough_env=True)
    with pytest.raises(RuntimeError, match="env 白名单"):
        _assert_env_allowlisted(sandbox)


class _HeldSidecarWrite:
    """把一次看板 sidecar 写停在 `is_dir()` 通过之后、`mkstemp` 之前。

    这是 CI 上 `board_state.json` 被重建进已删目录的窗口（票面 §7 第 4 条）。
    放行点是**两个 rendezvous 之一**（不用 sleep 赌时序）：
    - `drain` 已开始 ⇒ 修复后世界：排空会等写者，写者放行后落定，删除才继续；
    - 会话目录的 `rmdir` 被调用 ⇒ 修复前世界：删除已到门口，写者此时落盘即把
      目录重建回来。两者都先到先放行，事件驱动。
    """

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from agent_harness.session import board_projection as bp

        self.armed = False
        self.entered = threading.Event()
        self.released = threading.Event()
        self.released_by = ""
        self._session_dir: str | None = None
        original_mkstemp = bp.tempfile.mkstemp
        original_drain = bp.BoardProjectionStore.drain
        original_rmdir = os.rmdir

        def held_mkstemp(*args, **kwargs):
            if not self.armed:  # `Session.start` 的同步写先正常落地
                return original_mkstemp(*args, **kwargs)
            self.entered.set()
            if not self.released.wait(timeout=10):
                raise TimeoutError("test never released the sidecar writer")
            return original_mkstemp(*args, **kwargs)

        def observing_drain(store_self, timeout: float = 5.0):
            self.released_by = self.released_by or "drain"
            self.released.set()
            return original_drain(store_self, timeout=timeout)

        def observing_rmdir(path, *args, **kwargs):
            if self._session_dir is not None and str(path) == self._session_dir:
                self.released_by = self.released_by or "rmdir"
                self.released.set()
            return original_rmdir(path, *args, **kwargs)

        monkeypatch.setattr(bp.tempfile, "mkstemp", held_mkstemp)
        monkeypatch.setattr(bp.BoardProjectionStore, "drain", observing_drain)
        monkeypatch.setattr(os, "rmdir", observing_rmdir)

    def watch(self, session_id: str, workspace) -> None:
        self._session_dir = str(workspace.root / "sessions" / session_id)
        self.armed = True

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exc_info) -> None:
        self.released.set()


def _start_session_under(workspace, held: _HeldSidecarWrite):
    """建会话；钩子在 `Session.start` 之后才武装（它的同步写要先正常落地）。"""
    from agent_harness.session import JsonlSessionStore, Session

    store = JsonlSessionStore(root=workspace.root / "sessions")
    session = Session.start(store, session_id="s", cwd=workspace.root / "workspace")
    held.watch("s", workspace)
    return session


async def _append_then_teardown(session, workspace, held):
    # 协程内同步 append ⇒ `_defer_board_projection` 转交 executor（fire-and-forget）
    session.append("run/started", {"agent_id": "default"}, run_id="r")
    # 写者在 executor 线程上：等它到达窗口（有界 rendezvous，不是 sleep 赌时序）。
    assert await asyncio.to_thread(held.entered.wait, 10), (
        "看板写者必须已进入 is_dir() 与 mkstemp 之间的窗口"
    )
    return workspace.teardown()


def test_teardown_waits_for_inflight_board_sidecar_write(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#1713：teardown 必须在在途看板 sidecar 写落定**之后**才删目录。

    修复前的形状：`_defer_board_projection` 把写者丢给 executor 就不管了，teardown
    立刻删；写者在 `is_dir()` 通过之后、`mkstemp` 之前撞上删除，再把
    `board_state.json` 重建回来 ⇒ `deleted=False` ⇒ runner 判 hygiene FAIL
    （CI 签名：attempt 列表某项 FAIL / `sandbox_deleted` FAIL）。
    """
    workspace = create_workspace()
    with _HeldSidecarWrite(monkeypatch) as held:
        session = _start_session_under(workspace, held)
        record = asyncio.run(_append_then_teardown(session, workspace, held))
        from agent_harness.session import board_projection as bp

        assert all(
            store._sidecar_inflight == 0 for store in bp._STORES.values()
        ), "排空后不得有在途写"

    assert held.released_by == "drain", "删除必须发生在排空之后（而不是 rmdir 撞上写者）"
    assert record.deleted is True
    assert not workspace.root.exists(), "迟到的 sidecar 写不得把已删目录重建回来"
    _force_remove(workspace.root)


def test_teardown_still_reports_failure_when_the_drain_times_out(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """排空超时**不改判据**：目录还在就仍是 `deleted=False`（不允许把卫生判据改弱）。"""
    workspace = create_workspace()
    monkeypatch.setattr(
        "evaluation.live_gate.workspace.drain_board_projection_writes",
        lambda root, timeout=5.0: False,
    )
    monkeypatch.setattr("evaluation.live_gate.workspace._force_remove", lambda path: None)
    (workspace.root / "leftover.txt").write_text("x", encoding="utf-8")
    record = workspace.teardown()
    assert record.deleted is False
    assert record.teardown == "sidecar-drain(timeout)+sandbox.delete+force-remove"
    assert workspace.root.exists()
    _force_remove(workspace.root)  # 人工清场
