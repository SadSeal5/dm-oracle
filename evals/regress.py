"""Fail when retrieval or context recall drops below the recorded baseline.

Builds nothing itself: point it at an index built from the tgstation corpus
the baseline was measured on (tgstation 76d15a30, `oracle index --force`):

    python evals/regress.py --repo /path/to/tgstation --db /path/to/oracle.db

Every set must keep at least the hits in ``evals/baseline.json``, both for
top-5 retrieval and for the 12,000-token context bundle. Raise a baseline only
when a change has earned it, and say so in the PR.

``ss13_fresh`` is a control set: it was written after the ranking and glossary
work, from procs nobody had looked at, so a change that helps only the tuned
sets shows up as a drop here or as no gain.
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from oracle import eval as eval_mod  # noqa: E402
from oracle import store  # noqa: E402

BASELINE = ROOT / "evals" / "baseline.json"
CONTEXT_BUDGET = 12000


def measure(conn: sqlite3.Connection, repo: Path, sets: list[str]) -> dict[str, dict[str, int]]:
    out: dict[str, dict[str, int]] = {}
    for name in sets:
        questions = eval_mod.load_questions(ROOT / "evals" / f"{name}.json")
        report = eval_mod.run_eval(conn, questions, k=5)
        context = eval_mod.run_context_eval(conn, repo, questions, CONTEXT_BUDGET)
        out[name] = {
            "recall_at_5": report.hits,
            "total": report.total,
            "context_found": context.found,
            "context_expected": context.expected,
        }
    return out


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--repo", type=Path, required=True, help="The indexed repository root.")
    parser.add_argument("--db", type=Path, required=True, help="The index database.")
    parser.add_argument("--json", action="store_true", help="Print the measured numbers as JSON.")
    args = parser.parse_args()

    baseline = json.loads(BASELINE.read_text(encoding="utf-8"))
    conn = store.connect_readonly(args.db)
    try:
        measured = measure(conn, args.repo, list(baseline))
    finally:
        conn.close()

    failures = []
    for name, floor in baseline.items():
        got = measured[name]
        if got["recall_at_5"] < floor["recall_at_5"]:
            failures.append(f"{name}: recall@5 {got['recall_at_5']} < {floor['recall_at_5']}")
        if got["context_found"] < floor["context_found"]:
            failures.append(f"{name}: context {got['context_found']} < {floor['context_found']}")

    if args.json:
        print(json.dumps(measured, indent=2))
    else:
        for name, got in measured.items():
            print(
                f"{name}: recall@5 {got['recall_at_5']}/{got['total']}  "
                f"context {got['context_found']}/{got['context_expected']}"
            )
    for line in failures:
        print("REGRESSION", line, file=sys.stderr)
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
