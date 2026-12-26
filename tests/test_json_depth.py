"""`agent_harness.json_depth`（#1745）：解析前深度计数的非递归形状与 100 层配额。"""

from __future__ import annotations

import pytest

from agent_harness.json_depth import MAX_JSON_DEPTH, json_container_depth


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (b"", 0),
        (b"1", 0),
        (b'"text"', 0),
        (b'{"a":1}', 1),
        (b'{"a":{"b":1}}', 2),
        (b'{"n":[[0]]}', 3),
        (b'{"a":"[{["}', 1),
        (b'{"a":"\\"[[["}', 1),
        (b"[[[", 3),
        (b"}}}", 0),
        ('{"a":{"b":"[x]"}}'.encode(), 2),
    ],
)
def test_json_container_depth_counts_only_real_containers(raw: bytes, expected: int) -> None:
    assert json_container_depth(raw) == expected


def test_json_container_depth_accepts_str_and_is_never_recursive() -> None:
    deep = '{"a":' + "[" * 20_000 + "0" + "]" * 20_000 + "}"
    assert json_container_depth(deep) == 20_001
    assert json_container_depth(deep) > MAX_JSON_DEPTH
