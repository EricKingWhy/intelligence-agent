"""Gate evidence bundles must carry explicit refs and no stale archive object."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
SCRIPT = REPO / "scripts" / "gate_evidence_bundle.py"


def run_git(repo: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", *args], cwd=repo, capture_output=True, encoding="utf-8", errors="replace", check=True
    )
    return result.stdout.strip()


def object_present(repo: Path, sha: str) -> bool:
    return subprocess.run(
        ["git", "cat-file", "-e", f"{sha}^{{commit}}"],
        cwd=repo,
        check=False,
        capture_output=True,
    ).returncode == 0


def run_script(cwd: Path, *args: object) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(SCRIPT), *map(str, args)],
        cwd=cwd,
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )


def write_receipt(repo: Path, sha: str, tree: str, *, archived: bool = False) -> None:
    path = repo / "docs" / "gate" / f"{sha}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    payload: dict[str, object] = {"sha": sha, "tree": tree}
    if archived:
        payload["source_object_verification"] = {
            "status": "UNVERIFIABLE_HISTORICAL",
            "checked_at": "2026-10-27",
            "reason_code": "source_absent_in_checked_local_and_github_repositories",
        }
    path.write_text(json.dumps(payload), encoding="utf-8")


def make_source(tmp_path: Path) -> tuple[Path, str, str, str]:
    source = tmp_path / "source"
    source.mkdir()
    run_git(source, "init", "-q", "-b", "main")
    run_git(source, "config", "user.name", "Tester")
    run_git(source, "config", "user.email", "test@example.com")
    (source / "payload").write_text("base", encoding="utf-8")
    run_git(source, "add", "payload")
    run_git(source, "commit", "-qm", "base")
    base = run_git(source, "rev-parse", "HEAD")

    # A receipt commit that is not on any branch/tag after its temporary branch is deleted.
    run_git(source, "checkout", "-qb", "receipt-tmp")
    (source / "receipt-source").write_text("dangling", encoding="utf-8")
    run_git(source, "add", "receipt-source")
    run_git(source, "commit", "-qm", "dangling receipt")
    dangling = run_git(source, "rev-parse", "HEAD")
    dangling_tree = run_git(source, "rev-parse", "HEAD^{tree}")
    run_git(source, "checkout", "-q", "main")
    run_git(source, "branch", "-D", "receipt-tmp")

    # The archived historical receipt commit is reachable only from a stale local branch.
    run_git(source, "checkout", "-qb", "stale-archive")
    (source / "stale-file").write_text("archive", encoding="utf-8")
    run_git(source, "add", "stale-file")
    run_git(source, "commit", "-qm", "archived receipt")
    archived = run_git(source, "rev-parse", "HEAD")
    archived_tree = run_git(source, "rev-parse", "HEAD^{tree}")
    run_git(source, "checkout", "-q", "main")

    run_git(source, "checkout", "-qb", "feature")
    (source / "feature").write_text("work", encoding="utf-8")
    run_git(source, "add", "feature")
    run_git(source, "commit", "-qm", "feature")
    write_receipt(source, dangling, dangling_tree)
    write_receipt(source, archived, archived_tree, archived=True)
    run_git(source, "add", "docs/gate")
    run_git(source, "commit", "-qm", "receipts")
    run_git(source, "update-ref", "refs/remotes/origin/main", base)
    return source, dangling, archived, base


def test_create_excludes_stale_refs_and_receive_imports_evidence_refs(tmp_path: Path) -> None:
    source, dangling, archived, base = make_source(tmp_path)
    bundle = tmp_path / "evidence.bundle"

    created = run_script(source, "create", bundle)
    assert created.returncode == 0, created.stderr
    heads = run_git(source, "bundle", "list-heads", bundle)
    assert f"refs/gate-evidence/{dangling}" in heads
    assert "refs/heads/feature" in heads
    assert "refs/heads/stale-archive" not in heads
    assert run_git(source, "rev-parse", "HEAD") in heads

    clone = tmp_path / "clone"
    received = run_script(tmp_path, "receive", bundle, clone)
    assert received.returncode == 0, received.stderr
    assert "records a complete history" in received.stdout
    assert run_git(clone, "symbolic-ref", "--short", "HEAD") == "feature"
    assert run_git(clone, "rev-parse", "HEAD") == run_git(source, "rev-parse", "HEAD")
    assert object_present(clone, dangling)
    assert run_git(clone, "rev-parse", f"refs/gate-evidence/{dangling}") == dangling
    assert f"refs/remotes/origin/main {base}" in run_git(clone, "for-each-ref", "--format=%(refname) %(objectname)")
    assert not object_present(clone, archived)
    assert "stale-archive" not in run_git(clone, "for-each-ref", "--format=%(refname)")


def test_receive_rejects_all_bundle_that_reintroduces_archived_object(tmp_path: Path) -> None:
    source, _, archived, _ = make_source(tmp_path)
    # Seed the evidence anchors first, then pack --all: that is the old handoff pose and
    # carries the stale-archive branch into the bundle.
    run_script(source, "create", tmp_path / "seeded.bundle")
    heads = run_git(source, "bundle", "list-heads", tmp_path / "seeded.bundle")
    assert "refs/gate-evidence/" in heads
    unsafe = tmp_path / "unsafe.bundle"
    run_git(source, "bundle", "create", str(unsafe), "--all")

    clone = tmp_path / "unsafe-clone"
    received = run_script(tmp_path, "receive", unsafe, clone)
    assert received.returncode != 0
    assert archived in received.stderr
    assert not clone.exists()


def test_receive_rejects_old_pose_bundle_without_evidence_refs(tmp_path: Path) -> None:
    source, dangling, _, _ = make_source(tmp_path)
    old = tmp_path / "old.bundle"
    run_git(source, "bundle", "create", str(old), "HEAD", "refs/heads/feature")

    clone = tmp_path / "old-clone"
    run_git(tmp_path, "clone", "--quiet", str(old), str(clone))
    received = run_script(clone, "receive", old)
    assert received.returncode != 0
    assert dangling in received.stderr


def test_receive_in_place_without_target_succeeds(tmp_path: Path) -> None:
    source, dangling, _, _ = make_source(tmp_path)
    bundle = tmp_path / "evidence.bundle"
    assert run_script(source, "create", bundle).returncode == 0
    clone = tmp_path / "in-place"
    run_git(tmp_path, "clone", "--quiet", str(bundle), str(clone))
    received = run_script(clone, "receive", bundle)
    assert received.returncode == 0, received.stderr
    assert "Receipt objects present:" in received.stdout
    assert run_git(clone, "rev-parse", f"refs/gate-evidence/{dangling}") == dangling


def test_create_excludes_selected_branch_that_reaches_archived_receipt(tmp_path: Path) -> None:
    source, dangling, archived, _ = make_source(tmp_path)
    run_git(source, "checkout", "-q", "-b", "bad", "feature")
    run_git(source, "merge", "--no-edit", "stale-archive")
    (source / "more").write_text("more", encoding="utf-8")
    run_git(source, "add", "more")
    run_git(source, "commit", "-qm", "bad tip")

    refused = run_script(source, "create", tmp_path / "bad.bundle")
    assert refused.returncode != 0
    assert archived in refused.stderr

    # With HEAD back on a safe branch, only the explicit ref list is packed and the
    # receiver refuses a clone that later picks up a stale branch.
    run_git(source, "checkout", "-q", "feature")
    good = tmp_path / "good.bundle"
    created = run_script(source, "create", good)
    assert created.returncode == 0, created.stderr
    heads = run_git(source, "bundle", "list-heads", good)
    head_refs = {line.split()[1] for line in heads.splitlines()}
    assert head_refs == {
        "HEAD",
        "refs/heads/feature",
        "refs/remotes/origin/main",
        f"refs/gate-evidence/{dangling}",
    }
    clone = tmp_path / "good-clone"
    assert run_script(tmp_path, "receive", good, clone).returncode == 0
    run_git(clone, "fetch", "-q", str(source), "refs/heads/bad:refs/remotes/origin/bad")
    stale_check = run_script(clone, "receive", good)
    assert stale_check.returncode != 0
    assert archived in stale_check.stderr


def test_option_like_paths_are_rejected(tmp_path: Path) -> None:
    source, _, _, _ = make_source(tmp_path)
    for args in (("create", "--all"), ("receive", "-bundle")):
        result = run_script(source, *args)
        assert result.returncode != 0
        assert "must not start with '-'" in result.stderr
    result = run_script(source, "receive", tmp_path / "missing.bundle", "-target")
    assert result.returncode != 0
    assert "must not start with '-'" in result.stderr


def test_git_failure_reports_stderr(tmp_path: Path) -> None:
    source, _, _, _ = make_source(tmp_path)
    bundle = tmp_path / "evidence.bundle"
    assert run_script(source, "create", bundle).returncode == 0
    bundle.write_bytes(b"not a git bundle")
    received = run_script(tmp_path, "receive", bundle, tmp_path / "broken-clone")
    assert received.returncode != 0
    assert "fatal:" in received.stderr or "not a git bundle" in received.stderr
    assert not (tmp_path / "broken-clone").exists()
