"""Pick random procs for a hand-written question set, with their names hidden.

The doc-derived sets reuse the doc comment as the question, so a ranker that
reads doc comments scores 100% on them. Here the question writer sees only the
owner type, the parameters and the code: comments are stripped and the proc's
own name is replaced by HIDDEN, so neither can leak into the question.

    python evals/sample_blind.py REPO DB --count 320 --seed 2112 \
        --exclude evals/ss13.json ... --key key.json > procs.txt

``procs.txt`` is what the writer reads. ``key.json`` maps each number to the
proc path and is joined to the questions only after they are all written.
"""

from __future__ import annotations

import argparse
import json
import random
import re
import sqlite3
from pathlib import Path

EXCLUDED_NAMES = {"New", "Destroy", "Initialize", "Del", "Topic", "LateInitialize"}
MIN_LINES, MAX_LINES = 4, 26  # code lines, declaration included


def strip_comments(code: str) -> str:
    """Drop // and /* */ comments, leaving string literals alone."""
    pattern = re.compile(r'"(?:\\.|[^"\\\n])*"|\'[^\'\n]*\'|//[^\n]*|/\*.*?\*/', re.S)
    code = pattern.sub(lambda m: "" if m.group(0).startswith(("//", "/*")) else m.group(0), code)
    return "\n".join(line.rstrip() for line in code.splitlines() if line.strip())


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("repo", type=Path)
    parser.add_argument("db", type=Path)
    parser.add_argument("--count", type=int, default=320)
    parser.add_argument("--seed", type=int, default=2112)
    parser.add_argument("--exclude", action="append", default=[])
    parser.add_argument("--key", type=Path, required=True)
    args = parser.parse_args()

    taken = {
        path for name in args.exclude
        for entry in json.loads(Path(name).read_text(encoding="utf-8")) for path in entry["expect"]
    }
    conn = sqlite3.connect(f"file:{args.db}?mode=ro", uri=True)
    rows = conn.execute(
        "SELECT s.path, s.name, s.parent, s.start_byte, s.end_byte, f.path FROM symbols s "
        "JOIN files f ON f.id = s.file_id WHERE s.kind = 'proc' AND s.flags = '' ORDER BY s.path, s.id"
    ).fetchall()
    random.Random(args.seed).shuffle(rows)
    seen_files: set[str] = set()
    seen_names: set[str] = set()
    key: dict[str, str] = {}
    for path, name, parent, start, end, file in rows:
        if len(key) >= args.count:
            break
        if path in taken or name in EXCLUDED_NAMES or name in seen_names or file in seen_files:
            continue
        if "unit_test" in file or "unit_test" in path:
            continue
        code = (args.repo / file).read_bytes()[start:end].decode("utf-8", "replace")
        # Only the proc that introduces the name: an override shares its name
        # with dozens of others and no question can single it out.
        if not re.match(r"[\w/\s]*\bproc/", code.split("(")[0]):
            continue
        body = strip_comments(code)
        if not MIN_LINES <= body.count("\n") + 1 <= MAX_LINES:
            continue
        seen_files.add(file)
        seen_names.add(name)
        number = str(len(key) + 1)
        key[number] = path
        hidden = re.sub(rf"\b{re.escape(name)}\b", "HIDDEN", body)
        print(f"#{number} [{parent or 'global'}] {hidden}\n")
    args.key.write_text(json.dumps(key, indent=1) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
