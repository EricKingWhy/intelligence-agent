"""迟到的写回不得把**已硬删**的会话重建出来（#232 / ADR-0036）。

真机证据：docs/LIVE_BROWSER_TEST_20260917.md §9.4 F13（三轮独立复现）——DELETE 回执
`events: N` 已承诺删净，20–30s 后会话带着 1 条 `memory/degraded` 自己回到列表。
机制、边界与取舍单点在 ADR-0036。V1 的 `MemoryWriteback` 已随 #1491 退役删除，
但它只是那个迟到写者的一种实现——**store 层的拒写**才是这条契约的落点，本文件
继续钉 store 一侧。

（原来那批写回降级可观测性用例随 `memory/writeback.py` 一并退役。）
"""

import pytest

from agent_harness.session import Session, SessionEvent
from agent_harness.session.errors import SessionNotFound
from agent_harness.session.store import JsonlSessionStore


def test_append_after_delete_is_refused_and_creates_nothing(tmp_path):
    """store 层直锁：删除之后任何 append 都拒写，且不在磁盘上留任何痕迹。

    会话 id 复用是**迟到写者**的特征（生产 id 是 uuid4），所以已删 id 集合不清除；
    这条同时钉住"拒写而不是静默丢"——静默丢会让写者以为事实已落盘。
    """
    store = JsonlSessionStore(root=tmp_path)
    session = Session.start(store)
    session_id = session.session_id
    assert store.delete_session(session_id) is True

    with pytest.raises(SessionNotFound):
        store.append_event(
            session_id,
            SessionEvent(
                type="memory/degraded",
                data={"operation": "writeback", "reason": "unavailable: TimeoutError"},
                seq=session.next_seq,
                session_id=session_id,
            ),
        )

    assert not (tmp_path / session_id).exists()  # 连空目录都没有
    assert store.list_session_ids() == []
    # 读回同样不复活：本实现返回空列表（不是抛 SessionNotFound），一并钉住。
    assert store.read_events(session_id) == []
    # 幂等仍成立：再删一次是 False（目录本就不在），不是异常
    assert store.delete_session(session_id) is False
