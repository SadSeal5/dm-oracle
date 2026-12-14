"""The hand-written developer question set stays well formed and apart from the others."""

from __future__ import annotations

import json
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DEV = ROOT / "evals" / "ss13_dev.json"
OTHERS = ["ss13.json", "ss13_docs.json", "ss13_docs_heldout.json", "ss13_docs_holdout2.json"]


def _load(path: Path) -> list[dict]:
    return json.loads(path.read_text(encoding="utf-8"))


def test_dev_entries_are_well_formed() -> None:
    entries = _load(DEV)
    assert len(entries) >= 100
    queries = [entry["query"] for entry in entries]
    assert len(set(queries)) == len(queries)
    for entry in entries:
        assert entry["mode"] == "text"
        assert entry["query"].strip()
        assert entry["expect"]
        for path in entry["expect"]:
            assert path.startswith("/") and "/proc/" in path


def test_dev_queries_are_new() -> None:
    queries = {entry["query"] for entry in _load(DEV)}
    for name in OTHERS:
        assert queries.isdisjoint({entry["query"] for entry in _load(ROOT / "evals" / name)}), name
