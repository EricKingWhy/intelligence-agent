"""#1744：gate0 `--no-record` 输出自相矛盾（进度行 guards PASS / 页脚 guards 失败）。

修复口径（修法②，纯展示层）：进度行保留车道自身结论；receipt-present 折叠发生时，紧接
进度行块补一行显式更正 `[6/7] guards PASS → FAIL（receipt-present 折叠：N 笔 missing receipt）`。
不改进判定语义 / 退出码 / 收据格式。

本文件钉三类形态 + 两条不变性：
- 形态① 裸跑自举 attested：guards 进度行 PASS、无更正行、页脚 PASS；
- 形态② `--no-record` 折叠 FAIL：进度行后有含 guards/FAIL 的更正行、页脚 guards 失败；
- 形态③ guards 车道自身真红：不跑折叠、不被掩盖、不重复计数；
- 不变性① `--no-record` 页脚与 rc 在修复前后一致（只多出那行更正）；
- 不变性② 裸跑收据 JSON 除 recorded_at / wall_seconds / lanes[].seconds 外逐字段一致。
"""

from __future__ import annotations

import contextlib
import importlib.util
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parents[2]
GATE0_PATH = REPO / "scripts" / "gate0.py"
_OLD_DATE = "2026-10-01T00:00:00+00:00"


def _load_gate0():
    spec = importlib.util.spec_from_file_location("_gate0_i1744", GATE0_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


gate0 = _load_gate0()


def _env() -> dict:
    # CI 一并剥离：GitHub Actions 恒设 CI=true，而 main() 的 record_here 看 CI；
    # 否则本文件在 CI 上会走局部/不落盘路径（#1744 两轴审查 Spec P3-1）。
    env = {k: v for k, v in os.environ.items()
           if not k.startswith("GIT_") and k != "CI"}
    env.update({
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_SYSTEM": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1",
    })
    return env


@contextlib.contextmanager
def _clean_env():
    with mock.patch.dict(os.environ, _env(), clear=True):
        yield


class _Repo:
    def __init__(self, root: Path):
        self.root = root
        root.mkdir(parents=True, exist_ok=True)
        self.git("init", "-q", "-b", "main")
        self.git("config", "user.email", "t@example.com")
        self.git("config", "user.name", "t")
        self.git("config", "commit.gpgsign", "false")

    def git(self, *args: str) -> str:
        env = _env()
        env.update({"GIT_AUTHOR_DATE": _OLD_DATE, "GIT_COMMITTER_DATE": _OLD_DATE})
        proc = subprocess.run(["git", *args], cwd=self.root, env=env,
                              capture_output=True, text=True, check=False)
        assert proc.returncode == 0, f"git {args} rc={proc.returncode}: {proc.stderr}"
        return proc.stdout.strip()

    def commit(self, files: dict[str, str], msg: str) -> str:
        for rel, content in files.items():
            p = self.root / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(content, encoding="utf-8")
        self.git("add", "-A")
        self.git("commit", "-q", "-m", msg)
        return self.git("rev-parse", "HEAD")


def _base_with_origin(repo: _Repo) -> str:
    base = repo.commit({
        "README.md": "base\n",
        "scripts/gate0.py": f"GATE0_LANE_IDS = {gate0.GATE0_LANE_IDS!r}\n",
    }, "base")
    repo.git("update-ref", "refs/remotes/origin/main", base)
    return base


def _missing_receipt_branch(tmp_path: Path) -> tuple[_Repo, str, str]:
    repo = _Repo(tmp_path / "r")
    base = _base_with_origin(repo)
    head = repo.commit({"src/a.py": "a = 1\n"}, "code 1 without receipt")
    return repo, base, head


def _stub_lanes(names: tuple[str, ...]):
    return [gate0.Lane(n, f"{n} 车道（桩）", [sys.executable, "-c", "pass"], gate0.REPO_ROOT)
            for n in names]


def _patch_main(monkeypatch, repo: _Repo, base: str, *, outcomes: dict[str, tuple[int, str]]) -> None:
    """把 main() 的 I/O 面收束到 tmp 仓库：车道桩 + 真 git（tmp 仓库）+ 真 receipt_present_check。"""
    def fake_git(*args):
        return subprocess.run(["git", *args], cwd=repo.root, env=_env(),
                              capture_output=True, text=True, encoding="utf-8",
                              errors="replace", check=False)

    def fake_run_lane(lane):
        rc, out = outcomes.get(lane.name, (0, ""))
        return rc, 0.1, out

    monkeypatch.setattr(gate0, "REPO_ROOT", str(repo.root))
    monkeypatch.setattr(gate0, "git", fake_git)
    monkeypatch.setattr(gate0, "build_lanes", lambda since="": _stub_lanes(gate0.GATE0_LANE_IDS))
    monkeypatch.setattr(gate0, "run_lane", fake_run_lane)
    monkeypatch.setattr(gate0, "surface_report", lambda since: "改动面：0 文件（工作树（未提交））")
    monkeypatch.setattr(gate0, "_utf8_stdio", lambda: None)
    monkeypatch.setattr(gate0, "receipt_bootstrap_sha", lambda repo_root=None: base)
    monkeypatch.setattr(gate0, "worktree_divergence", lambda: {
        "tracked": [], "hidden": [], "untracked": [], "risky": [],
    })


def _coverage_output(base: str) -> str:
    return f"覆盖区间: {base}..HEAD\n提交总数 1 / 已审查 1 / 待判定 0\n"


def _run_main(monkeypatch, argv: list[str], times: list[float]):
    """固定墙钟（footer 墙钟读数稳定）；返回 rc（stdout 由 capsys 读取）。"""
    it = iter(times)
    monkeypatch.setattr(gate0.time, "time", lambda: next(it))
    with _clean_env():
        rc = gate0.main(argv)
    return rc


def _progress_lines(out: str) -> list[str]:
    return [ln for ln in out.splitlines()
            if re.match(r"^\[\d+/\d+\] ", ln) and "→" not in ln]


def _footer_lines(out: str) -> list[str]:
    return [ln for ln in out.splitlines()
            if ln.startswith(("Gate-0 ", "失败车道：", "增量验证："))]


# ── 形态②：--no-record + missing receipt ⇒ 折叠 + 更正行 ──


def test_norecord_fold_prints_correction_line_after_progress_rows(tmp_path, monkeypatch, capsys):
    repo, base, _ = _missing_receipt_branch(tmp_path)
    _patch_main(monkeypatch, repo, base, outcomes={})
    rc = _run_main(monkeypatch, ["--no-record"], [100.0, 101.0])
    out = capsys.readouterr().out

    assert rc == 1
    progress = _progress_lines(out)
    assert len(progress) == 7
    guards_idx = next(i for i, ln in enumerate(progress) if " guards " in ln)
    assert "PASS" in progress[guards_idx], progress
    # 更正行紧接进度行块（最后一条进度行之后、失败块/页脚之前）
    last_progress = progress[-1]
    lines = out.splitlines()
    last_idx = lines.index(last_progress)
    correction = lines[last_idx + 1]
    assert correction == (
        f"[{guards_idx + 1}/7] guards PASS → FAIL（receipt-present 折叠：1 笔 missing receipt）"
    ), out
    assert "missing receipt for" in out
    assert "Gate-0 FAIL：6/7 通过" in out
    assert "失败车道：guards" in out


# ── 形态①：裸跑自举 attested ⇒ guards PASS、无更正行、页脚 PASS ──


def test_bare_full_run_self_cover_attested_no_correction_line(tmp_path, monkeypatch, capsys):
    repo, base, head = _missing_receipt_branch(tmp_path)
    _patch_main(monkeypatch, repo, base,
                outcomes={"coverage": (0, _coverage_output(base))})
    rc = _run_main(monkeypatch, [], [100.0, 101.0])
    out = capsys.readouterr().out

    assert rc == 0, out
    assert "self-cover receipt-present (#1602 attested" in out
    assert "PASS → FAIL" not in out
    progress = _progress_lines(out)
    assert len(progress) == 7
    assert any(" guards " in ln and "PASS" in ln for ln in progress), progress
    assert "Gate-0 PASS：7/7 通过" in out
    receipt = json.loads((repo.root / "docs" / "gate" / f"{head}.json").read_text(encoding="utf-8"))
    assert receipt["result"] == "PASS"
    assert receipt["passed"] == receipt["total"] == 7
    guard = next(lane for lane in receipt["lanes"] if lane["name"] == "guards")
    assert guard["status"] == "PASS" and guard["rc"] == 0


# ── 形态③：guards 车道自身真红 ⇒ 不被折叠掩盖 / 不重复计数 ──


def test_guards_real_red_is_not_masked_or_double_counted(tmp_path, monkeypatch, capsys):
    repo, base, _ = _missing_receipt_branch(tmp_path)
    _patch_main(monkeypatch, repo, base, outcomes={"guards": (1, "assert real red\n")})

    def _must_not_run(**_kwargs):
        raise AssertionError("guards 自身非绿时不应调用 receipt_present_check")

    monkeypatch.setattr(gate0, "receipt_present_check", _must_not_run)
    rc = _run_main(monkeypatch, ["--no-record"], [100.0, 101.0])
    out = capsys.readouterr().out

    assert rc == 1
    progress = _progress_lines(out)
    guards_rows = [ln for ln in progress if " guards " in ln]
    assert len(guards_rows) == 1 and "FAIL" in guards_rows[0], progress
    assert "PASS → FAIL" not in out
    assert "▼ guards 失败" in out
    assert "assert real red" in out
    assert "Gate-0 FAIL：6/7 通过" in out
    assert "失败车道：guards" in out


def test_guards_real_red_fold_is_not_duplicated(tmp_path, monkeypatch):
    repo, base, _ = _missing_receipt_branch(tmp_path)
    _patch_main(monkeypatch, repo, base, outcomes={})
    names = gate0.GATE0_LANE_IDS
    results = [(gate0.Lane(n, "", [], str(repo.root)), 1 if n == "guards" else 0, 0.1,
                "real red" if n == "guards" else "") for n in names]
    with _clean_env():
        note = gate0._apply_receipt_check(results, will_record_receipt=False)
    assert note is None
    guards = [r for r in results if r[0].name == "guards"]
    assert len(guards) == 1
    assert guards[0][1] == 1 and guards[0][3] == "real red"


# ── 不变性①：--no-record 页脚与 rc 修复前后一致，只多一行更正 ──


def test_norecord_footer_and_rc_unchanged_only_correction_line_added(
    tmp_path, monkeypatch, capsys,
):
    repo, base, _ = _missing_receipt_branch(tmp_path)
    _patch_main(monkeypatch, repo, base, outcomes={})
    original = gate0._apply_receipt_check

    def legacy_display(results, *, will_record_receipt=False):
        # 修复前：折叠只改 results，不补更正行
        original(results, will_record_receipt=will_record_receipt)

    monkeypatch.setattr(gate0, "_apply_receipt_check", legacy_display)
    rc_pre = _run_main(monkeypatch, ["--no-record"], [100.0, 101.0])
    out_pre = capsys.readouterr().out

    monkeypatch.setattr(gate0, "_apply_receipt_check", original)
    rc_post = _run_main(monkeypatch, ["--no-record"], [100.0, 101.0])
    out_post = capsys.readouterr().out

    assert rc_pre == rc_post == 1
    assert _footer_lines(out_pre) == _footer_lines(out_post)
    assert "失败车道：guards" in out_post
    additions = [ln for ln in out_post.splitlines() if ln not in out_pre.splitlines()]
    assert len(additions) == 1
    assert "receipt-present 折叠" in additions[0] and "guards" in additions[0] and "FAIL" in additions[0]
    assert [ln for ln in out_post.splitlines() if ln != additions[0]] == out_pre.splitlines()


# ── 不变性②：裸跑收据 JSON 除时间字段外逐字段一致 ──


def _strip_time_fields(doc: dict) -> dict:
    clone = json.loads(json.dumps(doc))
    clone.pop("recorded_at", None)
    clone.pop("wall_seconds", None)
    for lane in clone.get("lanes", []):
        lane.pop("seconds", None)
    return clone


def test_bare_receipt_json_unchanged_except_time_fields(
    tmp_path, monkeypatch, capsys,
):
    repo, base, head = _missing_receipt_branch(tmp_path)
    _patch_main(monkeypatch, repo, base,
                outcomes={"coverage": (0, _coverage_output(base))})
    original = gate0._apply_receipt_check

    def legacy_display(results, *, will_record_receipt=False):
        original(results, will_record_receipt=will_record_receipt)

    path = repo.root / "docs" / "gate" / f"{head}.json"

    monkeypatch.setattr(gate0, "_apply_receipt_check", legacy_display)
    assert _run_main(monkeypatch, [], [100.0, 101.0]) == 0
    capsys.readouterr()
    pre = json.loads(path.read_text(encoding="utf-8"))

    monkeypatch.setattr(gate0, "_apply_receipt_check", original)
    assert _run_main(monkeypatch, [], [100.0, 101.0]) == 0
    capsys.readouterr()
    post = json.loads(path.read_text(encoding="utf-8"))

    assert _strip_time_fields(pre) == _strip_time_fields(post)
    # 判定字段逐项点名（P3-3 口径）
    assert (post["result"], post["passed"], post["total"], post["failed"]) == (
        pre["result"], pre["passed"], pre["total"], pre["failed"],
    )
    assert (post["sha"], post["tree"], post["argv"]) == (pre["sha"], pre["tree"], pre["argv"])
    assert [(l["name"], l["status"], l["rc"]) for l in post["lanes"]] == [
        (l["name"], l["status"], l["rc"]) for l in pre["lanes"]
    ]


# ── 折叠原因解析（_receipt_fold_cause 各分支直接钉住）──


def test_receipt_fold_cause_branches():
    header = ("receipt-present（#1338 改动 3 / #1553 形状④）：base=9353e1d2112f "
              "bootstrap=d97b00f26a43 范围 3 笔 / 被查 3 笔 / 违规 {n} 笔")

    def cause(detail: str, status: str = "violations") -> str:
        check = gate0.ReceiptCheckResult(False, detail, False, status)
        return gate0._receipt_fold_cause(check)

    assert cause(header.format(n=2) + "\nmissing receipt for aaa x\nmissing receipt for bbb y") == (
        "2 笔 missing receipt"
    )
    assert cause(header.format(n=3) + "\nmissing receipt for aaa x\n"
                  "stale ledger fingerprint for bbb y\n"
                  "receipt changed after first landing for ccc z") == (
        "3 笔违规（其中 missing receipt 1 笔）"
    )
    assert cause(header.format(n=2) + "\nstale ledger fingerprint for bbb y\n"
                  "receipt changed after first landing for ccc z") == "2 笔违规"
    assert cause("cannot list commits: boom", "error") == "收据检查未通过"
