"""Generate a doc-derived retrieval gold set from an indexed repository.

Each question is the first sentence of a proc's doc comment, and the expected
answer is that proc. This tests natural-language retrieval without anyone
hand-writing questions, but it is biased toward the doc's own vocabulary, so
treat it as a complement to the hand-written set, not a replacement.

    python evals/make_doc_eval.py /path/to/indexed/.oracle/oracle.db evals/ss13_docs.json

The output is deterministic for a given index and seed.
"""

from __future__ import annotations

import json
import random
import re
import sqlite3
import sys
from pathlib import Path

SEED = 7
SAMPLE = 60
EXCLUDED_NAMES = {"New", "Destroy", "Initialize", "Del", "Topic"}


def first_sentence(doc: str) -> str:
    head = re.split(r"\s{2,}|\n|(?<=[a-z])\. ", doc.strip())[0]
    return re.sub(r"^[\*\s/]+", "", head).strip().rstrip(".")


def main(db_path: str, out_path: str) -> None:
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
        candidates.append((path, question))
    picked = random.Random(SEED).sample(candidates, min(SAMPLE, len(candidates)))
    data = [{"query": question, "expect": [path], "mode": "text"} for path, question in picked]
    Path(out_path).write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(f"wrote {len(data)} questions from {len(candidates)} candidates to {out_path}")


if __name__ == "__main__":
    if len(sys.argv) != 3:
        sys.exit(__doc__)
    main(sys.argv[1], sys.argv[2])
