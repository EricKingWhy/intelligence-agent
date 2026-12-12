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
from agent_harness.session import session as session_mod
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
    assert record.teardown == "sidecar-seal+sandbox.delete+force-remove", (
        "刻意记下真走过的步骤（封闸 + 两步删除）"
    )
    assert not root.exists()


def test_teardown_falls_back_to_force_remove(monkeypatch: pytest.MonkeyPatch) -> None:
    """`sandbox.delete()` 抛错 ⇒ 走清只读位的兜底，并**如实记下**用了哪条路径。"""
    workspace = create_workspace()
    root = workspace.root

    def _boom() -> None:
        raise OSError("simulated")

    monkeypatch.setattr(workspace.sandbox, "delete", _boom)
    record = workspace.teardown()
    assert record.teardown == "sidecar-seal+sandbox.delete+force-remove(OSError)", (
        "异常类型如实记进记录"
    )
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
    assert record.teardown == "sidecar-seal+sandbox.delete+force-remove(OSError)"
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
    """把 sidecar 写者停在某个窗口上，用事件闸（不是 sleep）观测删除与排空的先后。

    `park` 决定停在哪：
    - `"mkstemp"`：`is_dir()` 已通过、`mkstemp` 之前 —— CI 上重建进已删目录的窗口；
    - `"before-store"`：写者线程已开始、`get_board_projection_store` **尚未调用**
      之前（停 `Session._update_board_projection` 入口）—— 这就是 S-1 的"已派发、
      store 未建"窗口。⚠ 停这里必须**不**预先构造 store（否则停的不是这个窗口，
      见 #1713 复审 N-1）。

    放行点是**两个 rendezvous 之一**：`drain` 进入等待前，或会话目录的 `rmdir`
    被调用时（先到先放行）。后者会**等写者真的落盘**再放行 `rmdir`，于是"没有排空"
    的实现会如实留下残留（票面同族签名），而不是靠代理断言变红。

    ⚠ 爆炸半径：patch 的是**进程级名字**（`bp.tempfile.mkstemp`、`os.rmdir`、
    `os.walk`、`BoardProjectionStore.*`），标准库模块对象是共享的。这里用 `armed`
    门控把所有钩子限制在 `watch()` 之后，`rmdir`/`walk` 钩子还按路径比对只认本
    工作区。仍然是全局观测，故本文件不应与同进程内其它需要观测 `rmdir`/`mkstemp`
    的用例并行（pytest 默认同进程串行，满足）。
    """

    def __init__(self, monkeypatch: pytest.MonkeyPatch, *, park: str = "mkstemp") -> None:
        from agent_harness.session import board_projection as bp

        self.park = park
        self.armed = False
        self.entered = threading.Event()
        self.released = threading.Event()
        self.writer_finished = threading.Event()
        #: `_end_sidecar_write` 入口即置位 ⇒ "写者已落定"与 `drain` 谓词同刻。
        self.write_released = threading.Event()
        self.released_by = ""
        self._session_dir: str | None = None
        original_mkstemp = bp.tempfile.mkstemp
        original_drain = bp.BoardProjectionStore.drain
        original_write_sidecar = bp.BoardProjectionStore._write_sidecar
        original_end_sidecar = bp.BoardProjectionStore._end_sidecar_write
        original_update_projection = session_mod.Session._update_board_projection
        original_rmdir = os.rmdir

        def observed_write_sidecar(store_self, *args, **kwargs):
            try:
                return original_write_sidecar(store_self, *args, **kwargs)
            finally:
                if self.armed:
                    self.writer_finished.set()

        def observed_end_sidecar(store_self, *args, **kwargs):
            # 置位**先于**原始的 `_end_sidecar_write`：`drain` 的谓词
            # `_sidecar_inflight == 0` 只可能在原始 `_end` 之后成立，于是
            # `write_released.is_set()` ⇒ 该谓词已满足，观测与谓词严格同刻
            # （#1713 复审 N-2：置位晚于 `_end` 会有假红窗口）。
            if self.armed:
                self.write_released.set()
            return original_end_sidecar(store_self, *args, **kwargs)

        def held_update_projection(session_self, event, events):
            # 停在 `_update_board_projection` 入口 ⇒ 此时 `get_board_projection_store`
            # 还没被调用，store **确实尚未创建**（#1713 复审 N-1）。
            if self.armed and self.park == "before-store":
                self.entered.set()
                if not self.released.wait(timeout=10):
                    raise TimeoutError("test never released the sidecar writer")
            return original_update_projection(session_self, event, events)

        def held_mkstemp(*args, **kwargs):
            if self.armed:
                self.entered.set()
                if not self.released.wait(timeout=10):
                    raise TimeoutError("test never released the sidecar writer")
            return original_mkstemp(*args, **kwargs)

        def observing_drain(store_self, timeout: float = 5.0):
            self._release("drain")
            return original_drain(store_self, timeout=timeout)

        def observing_rmdir(path, *args, **kwargs):
            if self._session_dir is not None and str(path) == self._session_dir:
                self._release("rmdir")
                # 放行后**等写者落盘**再真的 rmdir：没排空的实现因此留下残留。
                self.writer_finished.wait(timeout=10)
            return original_rmdir(path, *args, **kwargs)

        monkeypatch.setattr(bp.tempfile, "mkstemp", held_mkstemp)
        monkeypatch.setattr(
            bp.BoardProjectionStore, "_write_sidecar", observed_write_sidecar,
        )
        monkeypatch.setattr(
            bp.BoardProjectionStore, "_end_sidecar_write", observed_end_sidecar,
        )
        monkeypatch.setattr(
            session_mod.Session, "_update_board_projection", held_update_projection,
        )
        monkeypatch.setattr(bp.BoardProjectionStore, "drain", observing_drain)
        monkeypatch.setattr(os, "rmdir", observing_rmdir)

    def _release(self, where: str) -> None:
        if not self.released_by:
            self.released_by = where
        self.released.set()

    def watch(self, session_id: str, workspace) -> None:
        self._session_dir = str(workspace.root / "sessions" / session_id)
        self.armed = True

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exc_info) -> None:
        self.released.set()


def _jsonl_store(workspace):
    """本工作区 root 的 JSONL store；**不**预先创建看板投影实例（#1713 复审 N-1）。"""
    from agent_harness.session import JsonlSessionStore

    return JsonlSessionStore(root=workspace.root / "sessions")


def _store_for(workspace) -> tuple[object, object]:
    """本工作区 root 对应的 store 与看板投影实例（**只**这一对，不碰全局表其余条目）。"""
    from agent_harness.session.board_projection import get_board_projection_store

    store = _jsonl_store(workspace)
    return store, get_board_projection_store(store)


async def _append_then_teardown(session, workspace, held):
    # 协程内同步 append ⇒ `_defer_board_projection` 转交 executor（fire-and-forget）
    session.append("run/started", {"agent_id": "default"}, run_id="r")
    assert await asyncio.to_thread(held.entered.wait, 10), (
        "sidecar 写者必须已进入被顶住的窗口"
    )
    return workspace.teardown()


def _residue(root: Path) -> list[str]:
    return sorted(str(path.relative_to(root)) for path in root.rglob("*"))


def test_teardown_waits_for_inflight_board_sidecar_write(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#1713：删除动作必须在在途 sidecar 写落定**之后**才开始（钉住"等待"这一半）。

    观测点：`sandbox.delete()` 被调用时写者是否已落定。变异 M2（封闸但不等待）下
    删除会先于写者完成 ⇒ 红；变异 M1（完全不封闸不等待）下放行改由 `rmdir` 触发的
    "放行→等落盘→再 rmdir" ⇒ 残留 + `deleted=False`（票面同族签名），也红。
    """
    from agent_harness.session import Session

    workspace = create_workspace()
    with _HeldSidecarWrite(monkeypatch) as held:
        session = Session.start(
            _store_for(workspace)[0], session_id="s", cwd=workspace.root / "workspace",
        )
        held.watch("s", workspace)
        writer_settled_at_delete: list[bool] = []
        original_delete = workspace.sandbox.delete

        def observing_delete() -> None:
            # `write_released` 在 `_end_sidecar_write` 入口置位，与 `drain` 的谓词
            # `_sidecar_inflight == 0` 严格同刻（#1713 复审 N-2）。
            writer_settled_at_delete.append(held.write_released.is_set())
            return original_delete()

        monkeypatch.setattr(workspace.sandbox, "delete", observing_delete)
        record = asyncio.run(_append_then_teardown(session, workspace, held))

    assert writer_settled_at_delete == [True], (
        "删除开始时在途写者仍未落定——teardown 必须先排空 sidecar 写（#1713）"
    )
    assert held.released_by == "drain", "排空必须发生在删除之前（而不是 rmdir 撞上写者）"
    assert record.deleted is True, record.teardown
    assert not workspace.root.exists()
    assert record.teardown == "sidecar-seal+sandbox.delete+force-remove"


def test_teardown_covers_a_writer_dispatched_before_its_store_existed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#1713 审查 S-1：store 在 executor 线程上**惰性创建**，按实例快照的排空抓不到它。

    本用例**不预先构造**看板投影实例（#1713 复审 N-1）：`Session.start` 在运行中的
    loop 内 ⇒ 看板写经 `run_in_executor` 派发；写者线程停在
    `Session._update_board_projection` **入口**，即在 `get_board_projection_store`
    之前 —— 此刻进程级表里本根确实没有实例（用例内直接断言）。
    释放点是 `_force_remove` 取完会话目录列表之后（此时 `board_state.json` 不在
    列表里）——写者在那一刻创建 store 并落盘就会把目录重建回来。
    修复前（按实例快照）：`deleted=False` + 残留（票面同族）；修复后：按根封闸，
    写者出生即封、拒绝落盘，目录干净。

    鉴别力：变异 **M0**（= 上一版实现：按实例快照 + 等待，无按根表、构造期不继承）
    与 **M5**（只去掉构造期继承）、**M3**（等待但不封闸）下本用例都红在
    `deleted=False` + `sessions/s/board_state.json` 残留（票面同族签名）；修复树绿。
    """
    from agent_harness.session import Session
    from agent_harness.session import board_projection as bp

    workspace = create_workspace()
    held = _HeldSidecarWrite(monkeypatch, park="before-store")
    original_walk = os.walk
    released = threading.Event()
    store_key = str((workspace.root / "sessions").resolve())

    def releasing_walk(top, *args, **kwargs):
        for root, dirs, files in original_walk(top, *args, **kwargs):
            session_dir_parts = os.path.relpath(root, workspace.root).split(os.sep)
            if (
                not released.is_set()
                and len(session_dir_parts) == 2
                and session_dir_parts[0] == "sessions"
            ):
                assert "board_state.json" not in files, (
                    "释放点必须在会话目录被列出之前——否则写者的落盘对象不在本次删除视野里"
                )
                released.set()
                held._release("force-remove")   # 写者此刻才被允许创建 store 并落盘
                held.writer_finished.wait(timeout=10)
            yield root, dirs, files

    monkeypatch.setattr(os, "walk", releasing_walk)

    async def start_and_teardown():
        held.armed = True
        held.watch("s", workspace)
        Session.start(
            _jsonl_store(workspace), session_id="s", cwd=workspace.root / "workspace",
        )
        assert await asyncio.to_thread(held.entered.wait, 10), (
            "写者必须已停在 `_update_board_projection` 入口（store 尚未创建）"
        )
        assert bp._STORES.get(store_key) is None, (
            "本根此刻不得已有看板投影实例——否则停的不是 S-1 的惰性创建窗口"
        )
        return workspace.teardown()

    with held:
        record = asyncio.run(start_and_teardown())

    assert record.deleted is True, f"{record.teardown} residue={_residue(workspace.root)}"
    assert not workspace.root.exists(), _residue(workspace.root)
    assert released.is_set(), "释放点必须真的被走到（否则用例没覆盖删除窗口）"


def test_sidecar_writes_are_rejected_after_seal_including_late_stores(
    tmp_path: Path,
) -> None:
    """封闸按**根**生效：封闸后才惰性创建的 store 也不得写 sidecar（钉住"封闸"这一半）。

    变异 M3（只等待、不封闸）下 `_sidecar_closed`/`_begin_sidecar_write` 仍是"可写"
    ⇒ 本用例红。同时覆盖两条分支：已存在实例的拒绝、以及构造时即带封闸的实例。
    """
    from agent_harness.session import JsonlSessionStore
    from agent_harness.session import board_projection as bp

    root = tmp_path / "ws"
    (root / "sessions" / "s").mkdir(parents=True)
    (root / "sessions" / "s" / "events.jsonl").write_text(
        '{"type": "run/started"}\n', encoding="utf-8",
    )

    assert bp.seal_board_projection_writes(root) is True
    # 封闸之后才创建的实例：构造即封（store 惰性创建窗口的落点）
    late = bp.get_board_projection_store(JsonlSessionStore(root=root / "sessions"))
    assert late._sidecar_closed is True, "封闸后创建的 store 必须继承本根的封闸状态"
    assert late._begin_sidecar_write() is False, "封闸后不得再登记在途写"
    late._write_sidecar(
        "s", bp.derive_board_projection([]), (1, 1),
    )
    assert not (root / "sessions" / "s" / "board_state.json").exists()
    _force_remove(root)


def test_drain_reports_timeout_while_a_writer_is_still_in_flight(
    tmp_path: Path,
) -> None:
    """真超时臂：在途写者持续超过 `timeout` ⇒ `drain` 返回 False（不是"已排空"）。"""
    from agent_harness.session import JsonlSessionStore
    from agent_harness.session import board_projection as bp

    store = JsonlSessionStore(root=tmp_path / "sessions")
    (tmp_path / "sessions" / "s").mkdir(parents=True)
    projection_store = bp.BoardProjectionStore(store, root_key=str(tmp_path))
    assert projection_store._begin_sidecar_write() is True   # 模拟在途写者
    try:
        assert projection_store.drain(timeout=0.05) is False, (
            "在途写未落定时 drain 不得报已排空"
        )
    finally:
        projection_store._end_sidecar_write()
    assert projection_store.drain(timeout=0.5) is True


def test_teardown_still_reports_failure_when_the_seal_times_out(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """封闸超时**不改判据**：目录还在就仍是 `deleted=False`（不允许把卫生判据改弱）。"""
    workspace = create_workspace()
    monkeypatch.setattr(
        "evaluation.live_gate.workspace.seal_board_projection_writes",
        lambda root, timeout=5.0: False,
    )
    monkeypatch.setattr("evaluation.live_gate.workspace._force_remove", lambda path: None)
    (workspace.root / "leftover.txt").write_text("x", encoding="utf-8")
    record = workspace.teardown()
    assert record.deleted is False
    assert record.teardown == "sidecar-seal(timeout)+sandbox.delete+force-remove"
    assert workspace.root.exists()
    _force_remove(workspace.root)  # 人工清场
