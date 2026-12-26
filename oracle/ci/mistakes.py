"""The mistakes in a diff, or left behind by it, without the walk that finds what it affects."""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Iterator

from ..checks import find_all
from ..codebase import Codebase, params_by_proc
from ..findings import REMOVED, Finding, in_order
from ..indexer import stored_defines
from ..parser import parse_source
from .diff import FileDiff
from .removed import removed_symbols
from .report import CIReport, Limit, RemovedSymbol


def changed_codebase(
    conn: sqlite3.Connection,
    root: Path,
    diffs: list[FileDiff],
    old_sources: dict[str, str] | None = None,
) -> Codebase:
    """The indexed code with the lines the diff touched, and the parameters its procs had before.

    Without *old_sources* the old parameters come from the removed lines, so
    only a header with its whole path on one line is seen.
    """
    sources = old_sources or {}
    defines = stored_defines(conn)
    before: dict[str, tuple[str, ...]] = {}
    touched: dict[str, list[tuple[int, int]]] = {}
    for file_diff in diffs:
        if file_diff.deleted:
            continue
        # A pure deletion sits between two lines, so only a call around it is touched.
        touched.setdefault(file_diff.path, []).extend(
            hunk.new_range if hunk.new_count > 0 else (hunk.new_start + 1, hunk.new_start)
            for hunk in file_diff.hunks
        )
        text = sources.get(file_diff.path)
        if text is None:
            text = "\n".join(
                line
                for hunk in file_diff.hunks
                for line in hunk.removed
                if line.startswith("/") and "(" in line
            )
        if text.strip():
            old_path = file_diff.old_path or file_diff.path
            parsed = parse_source(text.encode("utf-8"), old_path, defines)
            before.update(params_by_proc(parsed.params))
    return Codebase(conn, root, before, touched)


def _calls_left(removed: list[RemovedSymbol]) -> Iterator[Finding]:
    for symbol in removed:
        for edge in symbol.callers:
            # With a `callee_path` an override is gone, and the call reaches the parent proc now. That works.
            if not edge.callee_path:
                file = edge.caller_file or symbol.file
                problem = f"called as {edge.callee_raw}"
                yield Finding(REMOVED, file, edge.line, symbol.path, problem, proc=edge.caller_path, against=symbol.path)


def find_mistakes(
    conn: sqlite3.Connection,
    root: Path,
    diffs: list[FileDiff],
    old_sources: dict[str, str] | None = None,
) -> CIReport:
    """The mistakes in a diff, or left behind by it, without the walk that finds what it affects."""
    removed = removed_symbols(conn, diffs, limit=REMOVED_LIMIT + 1, old_sources=old_sources)
    removed_limit = Limit(limit=REMOVED_LIMIT)
    removed_limit.add(min(len(removed), REMOVED_LIMIT), len(removed), exact=len(removed) <= REMOVED_LIMIT)
    removed = removed[:REMOVED_LIMIT]
    found = find_all(changed_codebase(conn, root, diffs, old_sources))
    return CIReport(
        diffs=diffs,
        removed=removed,
        findings=in_order([*found, *_calls_left(removed)]),
        limits={"removed": removed_limit},
    )


REMOVED_LIMIT = 200
