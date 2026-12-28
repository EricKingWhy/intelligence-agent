"""Shared Gate receipt discovery for the evidence-bundle and fetch scripts (#1759)."""

from __future__ import annotations

import json
import re
from pathlib import Path

SHA40 = re.compile(r"[0-9a-f]{40}")


def receipt_shas(root: Path) -> tuple[set[str], set[str]]:
    """Return (verifiable, archived) receipt SHAs declared under docs/gate/*.json."""
    shas: set[str] = set()
    archived: set[str] = set()
    for path in (root / "docs" / "gate").glob("*.json"):
        receipt = json.loads(path.read_text(encoding="utf-8"))
        sha = receipt["sha"]
        if not isinstance(sha, str) or not SHA40.fullmatch(sha) or path.stem != sha:
            raise ValueError(f"Invalid receipt SHA: {path}")
        if receipt.get("source_object_verification") is None:
            shas.add(sha)
        else:
            archived.add(sha)
    if not shas:
        raise ValueError("No verifiable gate receipts found")
    return shas, archived
