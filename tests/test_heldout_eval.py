"""The held-out doc set must stay apart from the baseline it is compared with."""

from __future__ import annotations

import json
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BASELINE = ROOT / "evals" / "ss13_docs.json"
HELDOUT = ROOT / "evals" / "ss13_docs_heldout.json"


def _load(path: Path) -> list[dict]:
    return json.loads(path.read_text(encoding="utf-8"))


def test_heldout_set_shares_no_path_or_query_with_baseline() -> None:
    base, held = _load(BASELINE), _load(HELDOUT)
    assert {e["expect"][0] for e in base}.isdisjoint({e["expect"][0] for e in held})
    assert {e["query"] for e in base}.isdisjoint({e["query"] for e in held})


def test_heldout_entries_are_well_formed() -> None:
    held = _load(HELDOUT)
    assert len(held) == 60
    for entry in held:
        assert entry["mode"] == "text"
        assert len(entry["expect"]) == 1
        assert entry["expect"][0].startswith("/") and "/proc/" in entry["expect"][0]
        assert entry["query"].strip()
