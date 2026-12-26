"""`agent_harness.json_depth`（#1745）：解析前深度计数的非递归形状与 100 层配额。"""

from __future__ import annotations

from pathlib import Path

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
        (b'{"a":{"b":"[x]"}}', 2),
    ],
)
def test_json_container_depth_counts_only_real_containers(raw: bytes, expected: int) -> None:
    assert json_container_depth(raw) == expected


def test_json_container_depth_accepts_str_and_is_never_recursive() -> None:
    deep = '{"a":' + "[" * 20_000 + "0" + "]" * 20_000 + "}"
    assert json_container_depth(deep) == 20_001
    assert json_container_depth(deep) > MAX_JSON_DEPTH


def _nested_package_json(depth: int) -> str:
    """精确构造容器深度 == ``depth`` 的 package.json（外层对象 1 + dependencies 1 + 链）。"""
    assert depth >= 2
    return '{"dependencies":{"a":' + '{"b":' * (depth - 2) + "1" + "}" * (depth - 2) + "}}"


def test_json_container_depth_boundary_at_max_json_depth() -> None:
    """边界：深度恰 100 不超限、101 超限（四个解析点都用 ``> MAX_JSON_DEPTH``）。"""
    at_limit = _nested_package_json(MAX_JSON_DEPTH)
    over_limit = _nested_package_json(MAX_JSON_DEPTH + 1)
    assert MAX_JSON_DEPTH == 100
    assert json_container_depth(at_limit) == MAX_JSON_DEPTH
    assert json_container_depth(over_limit) == MAX_JSON_DEPTH + 1
    assert not json_container_depth(at_limit) > MAX_JSON_DEPTH
    assert json_container_depth(over_limit) > MAX_JSON_DEPTH


def test_skill_package_json_depth_boundary_100_passes_101_rejected(tmp_path: Path) -> None:
    """解析点集成边界（`skills/inspection.py`）：100 层不触发深度拒绝（目录与 Skill 同名，不落 unsupported）、101 层落 DEPENDENCY_FILE_TOO_DEEP。"""
    from agent_harness.skills.inspection import inspect_skill_package

    reports = {}
    for depth in (MAX_JSON_DEPTH, MAX_JSON_DEPTH + 1):
        source = tmp_path / str(depth) / "depth-skill"
        source.mkdir(parents=True)
        (source / "SKILL.md").write_text(
            "---\nname: depth-skill\ndescription: Depth boundary.\n---\n", encoding="utf-8"
        )
        # 目录名与 Skill name 一致，排除 DIRECTORY_NAME_MISMATCH 对 status 的干扰。
        (source / "package.json").write_text(_nested_package_json(depth), encoding="utf-8")
        reports[depth] = inspect_skill_package(source, scope="project")

    at_limit = reports[MAX_JSON_DEPTH]
    over_limit = reports[MAX_JSON_DEPTH + 1]
    at_limit_codes = {error["code"] for error in at_limit["errors"]}
    over_limit_codes = {error["code"] for error in over_limit["errors"]}
    assert "DIRECTORY_NAME_MISMATCH" not in at_limit_codes, at_limit_codes
    assert "DEPENDENCY_FILE_TOO_DEEP" not in at_limit_codes, at_limit_codes
    assert at_limit["status"] != "unsupported", at_limit
    assert "DEPENDENCY_FILE_TOO_DEEP" in over_limit_codes, over_limit_codes
    assert over_limit["status"] == "unsupported"
