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
from dataclasses import dataclass

from .signatures import Checker, FileCode

_DIRECTIVE = re.compile(r"\s*#\s*(if|ifdef|ifndef|elif|else|endif)\b")
_PARENT_CALL = re.compile(r"(?<!\.)\.\.\s*\(")
_DECLARES = re.compile(r"\s*(?:\S*/)?(?:proc|verb)/")
# `src.balance` and `balance` are the same var.
_OWN = re.compile(r"(?<![\w.])src\.(?=\w)")
# A body of only these does nothing that could be missed.
_TRIVIAL = re.compile(
    r"\s*(?:|\.\s*=\s*\.\.\s*\(\s*\)|(?:return\s*)?\.\.\s*\(\s*\)|return(?:\s+(?:null|TRUE|FALSE|NONE|\d+))?"
    r"|set\s.*|SIGNAL_HANDLER|(?:CRASH|stack_trace|SHOULD_\w+|PROTECTED_PROC|PRIVATE_PROC|RETURN_TYPE)\s*\(.*)\s*"
)


@dataclass(frozen=True)
class Replaced:
    """The definition of *path* at *line* is lost to the one at *by_line*."""

    path: str
    file: str
    line: int
    by_line: int
    # It has no body, and the later one's `..()` ends in it instead of the parent.
    hides_parent: bool = False

    @property
    def problem(self) -> str:
        if self.hides_parent:
            return f"empty, so ..() of line {self.by_line} never reaches the parent"
        return f"never runs, replaced by line {self.by_line}"

    def to_dict(self) -> dict:
        return {
            "path": self.path,
            "file": self.file,
            "line": self.line,
            "by_line": self.by_line,
            "hides_parent": self.hides_parent,
        }


def _branches(text: str) -> list[dict[int, int]]:
    """For each line, the branch it is in of every `#if` around it."""
    stack: list[tuple[int, int]] = []
    out = []
    for number, line in enumerate(text.split("\n")):
        match = _DIRECTIVE.match(line)
        if match:
            word = match.group(1)
            if word.startswith("if"):
                stack.append((number, 0))
            elif stack:
                start, branch = stack.pop()
                if word != "endif":
                    stack.append((start, branch + 1))
        out.append(dict(stack))
    return out


def find_replaced(checker: Checker) -> list[Replaced]:
    """Lost definitions, when the diff touched them or the ones that replace them."""
    found = []
    for file, ranges in sorted(checker.touched.items()):
        code = checker._code_of(file) if ranges else None
        if code is None:
            continue
        branches: list[dict[int, int]] | None = None
        exact: FileCode | None = None
        for first, last in _pairs(checker.conn, file):
            if not any(checker._is_touched(file, row["start_line"], row["end_line"]) for row in (first, last)):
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
            branches = branches or _branches(code.text)
            one, other = branches[first["start_line"] - 1], branches[last["start_line"] - 1]
            if any(other.get(group, branch) != branch for group, branch in one.items()):
                # `#if` and its `#else`: only one of them is compiled.
                continue
            if not hides_parent and _is_kept(exact := exact or _exact(checker, file), first, last):
                continue
            found.append(Replaced(first["path"], file, first["start_line"], last["start_line"], hides_parent))
    return found


def _exact(checker: Checker, file: str) -> FileCode:
    """The code of *file* with its strings, which `Checker` leaves out."""
    return FileCode((checker.root / file).read_text(encoding="utf-8", errors="replace"), keep_strings=True)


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
