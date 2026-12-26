"""Find procs whose code never runs, because the same file defines them again.

DM takes a second `/obj/gun/fire()` for the same type without a word, and only
the last one runs. The first is reached when the last calls `..()`. Without that
its code is lost, often because a copied proc kept the path of the original.

A header with no body, left above the real definition, does harm the other way
round: the last one's `..()` stops there, gets null, and the parent never runs.
"""

from __future__ import annotations

import re
import sqlite3
from typing import Iterator

from ..codebase import Codebase, FileCode
from ..findings import REPLACED, Finding

_PARENT_CALL = re.compile(r"(?<!\.)\.\.\s*\(")
_DECLARES = re.compile(r"\s*(?:\S*/)?(?:proc|verb)/")
# `src.balance` and `balance` are the same var.
_OWN = re.compile(r"(?<![\w.])src\.(?=\w)")
# A body of only these does nothing that could be missed.
_TRIVIAL = re.compile(
    r"\s*(?:|\.\s*=\s*\.\.\s*\(\s*\)|(?:return\s*)?\.\.\s*\(\s*\)|return(?:\s+(?:null|TRUE|FALSE|NONE|\d+))?"
    r"|set\s.*|SIGNAL_HANDLER|(?:CRASH|stack_trace|SHOULD_\w+|PROTECTED_PROC|PRIVATE_PROC|RETURN_TYPE)\s*\(.*)\s*"
)


def find(codebase: Codebase) -> Iterator[Finding]:
    """Lost definitions, when the diff touched them or the ones that replace them."""
    for file, code in codebase.touched_code():
        branches: list[dict[int, int]] | None = None
        exact: FileCode | None = None
        for first, last in _pairs(codebase.conn, file):
            if not any(codebase.is_touched(file, row["start_line"], row["end_line"]) for row in (first, last)):
                continue
            (header, *body), (_, *replacement) = (
                code.lines(row["start_line"], row["end_line"]).split("\n") for row in (first, last)
            )
            hides_parent = False
            if any(map(_PARENT_CALL.search, replacement)):
                # `/obj/proc/fire()` declares the proc: there is no parent to reach.
                hides_parent = (
                    header.rstrip().endswith(")") and not any(map(str.strip, body)) and not _DECLARES.match(header)
                )
                if not hides_parent:
                    continue
            elif all(map(_TRIVIAL.fullmatch, body)):
                continue
            branches = branches or code.branches()
            one, other = branches[first["start_line"] - 1], branches[last["start_line"] - 1]
            if any(other.get(group, branch) != branch for group, branch in one.items()):
                # `#if` and its `#else`: only one of them is compiled.
                continue
            if not hides_parent and _is_kept(exact := exact or codebase.exact_code_of(file), first, last):
                continue
            path, later = first["path"], last["start_line"]
            problem = (
                f"empty, so ..() of line {later} never reaches the parent"
                if hides_parent
                else f"never runs, replaced by line {later}"
            )
            yield Finding(REPLACED, file, first["start_line"], path, problem, proc=path, against=path)


def _is_kept(code: FileCode, first: sqlite3.Row, last: sqlite3.Row) -> bool:
    """Whether the later definition has every line of the first one in the same order."""
    old, new = (
        [
            _OWN.sub("", line).strip()
            for line in code.lines(row["start_line"], row["end_line"]).split("\n")[1:]
            if line.strip()
        ]
        for row in (first, last)
    )
    later = iter(new)
    return all(line in later for line in old)


def _pairs(conn: sqlite3.Connection, file: str) -> list[tuple[sqlite3.Row, sqlite3.Row]]:
    """Each definition in *file* with the next one of the same proc."""
    rows = conn.execute(
        """
        SELECT s.path, s.start_line, s.end_line FROM symbols s JOIN files f ON f.id = s.file_id
        WHERE f.path = ? AND s.kind IN ('proc', 'verb') AND COALESCE(s.flags, '') != 'macro'
        ORDER BY s.path, s.start_line
        """,
        (file,),
    ).fetchall()
    return [(one, other) for one, other in zip(rows, rows[1:]) if one["path"] == other["path"]]
