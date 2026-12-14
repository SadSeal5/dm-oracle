"""Generate a doc-derived retrieval gold set from an indexed repository.

Each question is the first sentence of a proc's doc comment, and the expected
answer is that proc. This tests natural-language retrieval without anyone
hand-writing questions, but it is biased toward the doc's own vocabulary, so
treat it as a complement to the hand-written set, not a replacement.

    python evals/make_doc_eval.py /path/to/indexed/.oracle/oracle.db evals/ss13_docs.json

The held-out set (see the `eval` section of README.md) uses another seed and excludes every
path already in the set it must not overlap with:

    python evals/make_doc_eval.py DB evals/ss13_docs_heldout.json \
        --seed 11 --exclude evals/ss13_docs.json

The output is deterministic for a given index, seed and exclude file.
"""

from __future__ import annotations

import argparse
import json
import random
import re
import sqlite3
from pathlib import Path

SEED = 7
SAMPLE = 60
EXCLUDED_NAMES = {"New", "Destroy", "Initialize", "Del", "Topic"}


def first_sentence(doc: str) -> str:
    head = re.split(r"\s{2,}|\n|(?<=[a-z])\. ", doc.strip())[0]
    return re.sub(r"^[\*\s/]+", "", head).strip().rstrip(".")


def main(db_path: str, out_path: str, seed: int = SEED, exclude: set[str] | None = None) -> None:
    conn = sqlite3.connect(db_path)
    rows = conn.execute(
        "SELECT path, name, doc FROM symbols WHERE kind = 'proc' AND doc IS NOT NULL "
        "AND length(doc) BETWEEN 40 AND 200 ORDER BY path"
    ).fetchall()
    candidates: list[tuple[str, str]] = []
    for path, name, doc in rows:
        question = first_sentence(doc)
        words = question.split()
        if not 5 <= len(words) <= 16 or name in EXCLUDED_NAMES:
            continue
        if re.search(r"COMSIG|TODO|FIXME|\bhack\b", question, re.I):
            continue
        if exclude and path in exclude:
            continue
        candidates.append((path, question))
    picked = random.Random(seed).sample(candidates, min(SAMPLE, len(candidates)))
    data = [{"query": question, "expect": [path], "mode": "text"} for path, question in picked]
    Path(out_path).write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(f"wrote {len(data)} questions from {len(candidates)} candidates to {out_path}")


def _excluded_paths(path: str) -> set[str]:
    return {entry["expect"][0] for entry in json.loads(Path(path).read_text(encoding="utf-8"))}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("db")
    parser.add_argument("out")
    parser.add_argument("--seed", type=int, default=SEED)
    parser.add_argument(
        "--exclude", action="append", default=[],
        help="gold set whose expected paths must not appear here (repeatable)",
    )
    args = parser.parse_args()
    excluded: set[str] = set()
    for gold in args.exclude:
        excluded |= _excluded_paths(gold)
    main(args.db, args.out, seed=args.seed, exclude=excluded or None)
