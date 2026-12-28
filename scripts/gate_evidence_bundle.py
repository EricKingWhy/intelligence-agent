"""Create and receive offline evidence bundles for historical Gate receipts (#1759).

The receipt commits that are not on a branch/tag need `refs/gate-evidence/*` anchors, and
the bundle must name its refs explicitly. `git bundle create --all` is unsafe here because
a maintainer clone can have local refs reaching the archived exception object, which makes
the receipt test fail with "marked unverifiable although its source object is available".
"""

from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from scripts._gate_receipts import receipt_shas

EVIDENCE_PREFIX = "refs/gate-evidence/"


def git(*args: str, cwd: Path | None = None, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args], cwd=cwd, capture_output=True, encoding="utf-8", errors="replace", check=check
    )


def git_lines(*args: str, cwd: Path | None = None) -> list[str]:
    return [line for line in git(*args, cwd=cwd).stdout.splitlines() if line]


def reaches_any(ref: str, archived: set[str], cwd: Path) -> set[str]:
    return {sha for sha in archived if git(
        "merge-base", "--is-ancestor", sha, ref, cwd=cwd, check=False
    ).returncode == 0}


def object_present(sha: str, cwd: Path) -> bool:
    return git("cat-file", "-e", f"{sha}^{{commit}}", cwd=cwd, check=False).returncode == 0


def _reject_option_like(value: str, label: str) -> None:
    if value.startswith("-"):
        raise ValueError(f"{label} must not start with '-': {value}")


def create(bundle: str) -> int:
    _reject_option_like(bundle, "bundle path")
    repo = Path(".")
    shas, archived = receipt_shas(repo)
    fetch = subprocess.run(
        [sys.executable, str(Path(__file__).with_name("fetch_gate_receipts.py"))],
        cwd=repo,
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    if fetch.returncode != 0:
        raise ValueError(f"fetch_gate_receipts.py failed: {fetch.stderr.strip()}")

    refs = ["HEAD"]
    head_unsafe = reaches_any("HEAD", archived, repo)
    if head_unsafe:
        raise ValueError(
            f"HEAD reaches archived receipt object(s) {', '.join(sorted(head_unsafe))}; "
            "check out a safe branch"
        )
    current = git("symbolic-ref", "--quiet", "HEAD", cwd=repo, check=False).stdout.strip()
    candidates = ([current] if current else []) + git_lines(
        "for-each-ref", "--format=%(refname)", "refs/remotes/origin/main", cwd=repo
    )
    for name in candidates:
        unsafe = reaches_any(name, archived, repo)
        if unsafe:
            print(f"Excluding ref reaching archived receipt: {name}", file=sys.stderr)
            continue
        if name not in refs:
            refs.append(name)

    reachable = set(git_lines("rev-list", *refs, cwd=repo)) if refs else set()
    for sha in sorted(shas):
        if sha in reachable:
            continue
        if not object_present(sha, repo):
            raise ValueError(f"receipt object {sha} is absent; run python scripts/fetch_gate_receipts.py first")
        ref = f"{EVIDENCE_PREFIX}{sha}"
        existing = git("rev-parse", "--verify", "--quiet", ref, cwd=repo, check=False).stdout.strip()
        if existing and existing != sha:
            raise ValueError(f"{ref} does not point at {sha}")
        if not existing:
            git("update-ref", ref, sha, "0" * 40, cwd=repo)
        refs.append(ref)
    for name in git_lines("for-each-ref", "--format=%(refname)", EVIDENCE_PREFIX, cwd=repo):
        if name not in refs and not reaches_any(name, archived, repo):
            refs.append(name)

    git("bundle", "create", bundle, *sorted(set(refs)), cwd=repo)
    git("bundle", "verify", bundle, cwd=repo)
    print(git("bundle", "list-heads", bundle, cwd=repo).stdout.rstrip())
    return 0


def receive(bundle: str, target: str | None) -> int:
    _reject_option_like(bundle, "bundle path")
    if target is not None:
        _reject_option_like(target, "target")
    bundle_path = Path(bundle).resolve()
    if not bundle_path.is_file():
        raise ValueError(f"bundle not found: {bundle_path}")
    cloned = False
    if target:
        if Path(target).exists():
            raise ValueError(f"target already exists: {target}")
        git("clone", "--quiet", str(bundle_path), target)
        cloned = True
        repo = Path(target)
    else:
        repo = Path(".")
        if not (repo / ".git").exists():
            raise ValueError("run receive inside a clone or pass a new target directory")
    try:
        shas, archived = receipt_shas(repo)
        verified = git("bundle", "verify", str(bundle_path), cwd=repo)
        print(verified.stdout.rstrip())
        # The clone drops non-branch/tag refs, so import the evidence anchors explicitly.
        git("fetch", "--quiet", str(bundle_path), f"{EVIDENCE_PREFIX}*:{EVIDENCE_PREFIX}*", cwd=repo)
        git(
            "fetch", "--quiet", str(bundle_path),
            "refs/remotes/origin/main:refs/remotes/origin/main", cwd=repo, check=False,
        )
        missing = sorted(sha for sha in shas if not object_present(sha, repo))
        if missing:
            raise ValueError("bundle does not contain receipt objects: " + ", ".join(missing))
        present_archived = sorted(sha for sha in archived if object_present(sha, repo))
        if present_archived:
            raise ValueError("archived receipt object present in clone: " + ", ".join(present_archived))
    except BaseException:
        if cloned:
            shutil.rmtree(target, ignore_errors=True)
        raise
    print(f"Receipt objects present: {len(shas)}; archived exception absent")
    return 0


def main(argv: list[str]) -> int:
    if len(argv) == 2 and argv[0] == "create":
        return create(argv[1])
    if len(argv) in {2, 3} and argv[0] == "receive":
        return receive(argv[1], argv[2] if len(argv) == 3 else None)
    print("usage: gate_evidence_bundle.py create <bundle> | receive <bundle> [target]", file=sys.stderr)
    return 2


if __name__ == "__main__":
    try:
        raise SystemExit(main(sys.argv[1:]))
    except subprocess.CalledProcessError as exc:
        detail = (exc.stderr or "").strip()
        print(f"Gate evidence bundle failed: {exc}" + (f"\n{detail}" if detail else ""), file=sys.stderr)
        raise SystemExit(1) from exc
    except (OSError, ValueError, KeyError) as exc:
        print(f"Gate evidence bundle failed: {exc}", file=sys.stderr)
        raise SystemExit(1) from exc
