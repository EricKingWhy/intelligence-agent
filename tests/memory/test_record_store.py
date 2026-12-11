"""Memory 领域值契约（V1 记录存储退役后的残余面）。

#1719：`SqliteMemoryRecordStore` / `FakeMemoryRecordStore` / `MemoryOperation` /
`PendingMemory` 已随 #1491 退役删除，它们那 400 行归属/事务/namespace 验收随之无
被测对象。`MemoryNamespace` 自身的形状/授权用例仍在 `test_namespace.py`；这里只保留
`memory/types.py` 里仍被其使用者（测试与 API 形状）引用的领域值的最小契约。
"""

import pytest
from pydantic import ValidationError

from agent_harness.memory.types import MemoryEntry, MemoryScope


def entry(memory_id="m1"):
    return MemoryEntry(id=memory_id, content="I prefer TypeScript", metadata={"importance": 0.8},
                       created_at="2026-09-04T00:00:00+00:00", scope=MemoryScope.USER)


def test_memory_id_cannot_be_empty():
    with pytest.raises(ValidationError):
        entry("")
