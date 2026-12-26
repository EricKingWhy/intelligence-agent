"""CI 的 Python 3.14 验证车道守卫（#1745）。

`pyproject.toml` 声明 `requires-python = ">=3.11"`（无上界）；CI 原先只有 3.13。
本票裁决选 A：新增 3.14 验证，不改分支保护必需检查。

钉三件事：
1. gate1.yml 有独立的 `backend-py314` job 钉 Python 3.14，用同一锁文件
   `uv sync --locked --all-extras --python 3.14` 跑全量 pytest（不是矩阵、不改 gate0）。
2. gate0.yml 的 job 仍只有 `gate0`、`name: gate0`、无 `strategy.matrix`
   —— 分支保护必需检查名不能被矩阵后缀打散。
3. 3.11/3.12 仍是声明范围但 CI 未验证（口径如实留下，不假装覆盖）。
"""

from __future__ import annotations

from pathlib import Path

import yaml

_ROOT = Path(__file__).resolve().parents[2]
_WORKFLOWS = _ROOT / ".github" / "workflows"


def _load(name: str) -> dict:
    return yaml.safe_load((_WORKFLOWS / name).read_text(encoding="utf-8"))


def test_gate0_required_check_name_and_single_job_stay_unchanged() -> None:
    workflow = _load("gate0.yml")
    jobs = workflow["jobs"]
    assert list(jobs) == ["gate0"], f"gate0.yml jobs 变了：{list(jobs)}"
    assert jobs["gate0"]["name"] == "gate0", jobs["gate0"]["name"]
    assert "strategy" not in jobs["gate0"], "gate0 不得改成矩阵（必需检查名会变）"


def test_gate1_has_independent_python314_full_pytest_job() -> None:
    workflow = _load("gate1.yml")
    jobs = workflow["jobs"]
    assert "backend-py314" in jobs, f"缺独立 3.14 作业：{list(jobs)}"
    job = jobs["backend-py314"]
    steps = job["steps"]
    pythons = [
        step["with"]["python-version"]
        for step in steps
        if step.get("uses", "").startswith("actions/setup-python@")
    ]
    assert pythons == ["3.14"], pythons
    runs = "\n".join(step.get("run", "") for step in steps)
    assert "uv sync --locked --all-extras --python 3.14" in runs, runs
    assert "pytest tests" in runs, runs
    # 3.13 的既有后端作业不能被动到：仍钉 3.13 + 原有依赖同步与覆盖率命令。
    assert "backend" in jobs, list(jobs)
    backend_steps = jobs["backend"]["steps"]
    backend_pythons = [
        step["with"]["python-version"]
        for step in backend_steps
        if step.get("uses", "").startswith("actions/setup-python@")
    ]
    assert backend_pythons == ["3.13"], backend_pythons
    backend_runs = "\n".join(step.get("run", "") for step in backend_steps)
    assert "uv sync --locked --all-extras" in backend_runs, backend_runs
    assert "pytest tests" in backend_runs, backend_runs
    assert "--cov=src/agent_harness" in backend_runs, backend_runs
