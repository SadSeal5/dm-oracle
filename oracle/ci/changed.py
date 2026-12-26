"""What the diff changed: symbols, vars of types, and code that belongs to no symbol."""

from __future__ import annotations

import hashlib
import re
import sqlite3
from pathlib import Path

from .. import query
from ..indexer import stored_defines
from ..parser import MACRO_BODY_FLAG, blank_block_comments, parse_source
from ..resolve import MacroProcs
from .diff import FileDiff, Hunk
from .removed import materialized
from .report import Unmapped


def stale_files(
    conn: sqlite3.Connection,
    root: Path,
    diffs: list[FileDiff],
) -> list[str]:
    """Changed files whose indexed SHA-1 no longer matches the working tree.

    `ci` maps hunks to symbols by line number, so it only makes sense against
    an index of the *new* side of the diff. A pipeline that forgets to re-index
    gets a plausible but wrong report — a removed proc is still in the index,
    so it is not reported as removed. This check makes that visible instead of
    silent.
    """
    stale: list[str] = []
    for file_diff in diffs:
        if file_diff.deleted:
            # A deleted file must be gone from the index; if it is still there,
            # the index predates the deletion.
            row = conn.execute(
                "SELECT 1 FROM files WHERE path = ? LIMIT 1", (file_diff.path,)
            ).fetchone()
            if row is not None:
                stale.append(file_diff.path)
            continue
        path = root / file_diff.path
        try:
            digest = hashlib.sha1(path.read_bytes()).hexdigest()
        except OSError:
            continue
        row = conn.execute(
            "SELECT sha1 FROM files WHERE path = ?", (file_diff.path,)
        ).fetchone()
        if row is None or row["sha1"] != digest:
            stale.append(file_diff.path)
    return stale


def _is_child_or_enclosed(type_hit: query.SymbolHit, other: query.SymbolHit) -> bool:
    if other.parent == type_hit.path:
        return True
    if other.path.startswith(type_hit.path.rstrip("/") + "/"):
        return True
    return type_hit.start_line <= other.start_line and other.end_line <= type_hit.end_line


def changed_symbols(
    conn: sqlite3.Connection,
    diffs: list[FileDiff],
    include_vars: bool = False,
) -> list[query.SymbolHit]:
    """Symbols whose line span intersects a changed hunk."""
    kinds = ("proc", "type", "var", "verb") if include_vars else ("proc", "type", "verb")
    placeholders = ",".join("?" for _ in kinds)
    hits: dict[str, query.SymbolHit] = {}

    for file_diff in diffs:
        if file_diff.deleted or not file_diff.hunks:
            continue
        rows = conn.execute(
            f"""
            SELECT s.id, s.kind, s.path, s.name, s.parent, s.signature,
                   s.start_line, s.end_line, s.doc, s.flags, f.path AS file
            FROM symbols s JOIN files f ON f.id = s.file_id
            WHERE f.path = ? AND s.kind IN ({placeholders})
            ORDER BY s.start_line
            """,
            [file_diff.path, *kinds],
        ).fetchall()
        file_hits = [query.row_to_hit(row) for row in rows]
        non_types = [hit for hit in file_hits if hit.kind != "type"]
        types = [hit for hit in file_hits if hit.kind == "type"]
        matched_paths: set[str] = set()
        for hunk in file_diff.hunks:
            lo, hi = hunk.new_range
            hunk_non_types = [
                hit for hit in non_types if not (hit.end_line < lo or hit.start_line > hi)
            ]
            for hit in hunk_non_types:
                matched_paths.add(hit.path)
            for hit in types:
                if hit.end_line < lo or hit.start_line > hi:
                    continue
                if any(_is_child_or_enclosed(hit, child) for child in hunk_non_types):
                    continue
                matched_paths.add(hit.path)
        for hit in file_hits:
            if hit.path in matched_paths:
                hits.setdefault(hit.path, hit)
    return list(hits.values())


# Lines that change nothing a report should trace: conflict markers left by a
# merge, the middle of a doc comment whose opening is not in the hunk, and
# `#undef`, which only ends the reach of a define.
_NOT_CODE = re.compile(r"\s*(?:$|\*|<<<<<<< |=======$|>>>>>>> |#\s*undef\b)")


def _top_level(line: str) -> bool:
    """Whether a line of code starts a construct at column 0."""
    return bool(line.strip()) and line[0] not in " \t)}]\""


def _context_of(lines: list[str], index: int) -> str:
    """The first line of the top-level construct that holds ``lines[index]``."""
    while index > 0 and (
        not _top_level(lines[index]) or lines[index - 1].rstrip().endswith("\\")
    ):
        index -= 1
    return lines[index].strip()[:120] if lines else ""


def unmapped_changes(
    conn: sqlite3.Connection,
    root: Path,
    diffs: list[FileDiff],
    skip: set[str],
    old_sources: dict[str, str] | None = None,
) -> list[Unmapped]:
    """Changed code that no indexed symbol covers.

    `changed_symbols` has nothing to return for a `#define`, a `GLOBAL_LIST_INIT`
    or a declaration the parser lost, and a report without them reads as "this
    change affects nothing". Blank lines, comments and `#undef` are left out.
    *skip* names files whose index rows do not describe the working tree.

    A removed line has no place in the index. One that was at column 0 did not
    belong to the symbol around the gap; an indented one did, when there is one.
    With *old_sources* the old file says so instead, and a removed declaration is
    already reported by `removed_symbols`.
    """
    found: list[Unmapped] = []
    macro_procs: MacroProcs | None = None
    for file_diff in diffs:
        if file_diff.deleted or file_diff.path in skip:
            continue
        try:
            text = (root / file_diff.path).read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        spans = [
            (row["start_line"], row["end_line"])
            for row in conn.execute(
                """
                SELECT s.start_line, s.end_line
                FROM symbols s JOIN files f ON f.id = s.file_id
                WHERE f.path = ?
                """,
                (file_diff.path,),
            )
        ]
        lines = blank_block_comments(text)
        covered = {number for first, last in spans for number in range(first, last + 1)}
        old_text = (old_sources or {}).get(file_diff.path)
        old_spans: list[tuple[int, int]] | None = None
        if old_text is not None:
            old = parse_source(old_text.encode("utf-8"), file_diff.path, stored_defines(conn))
            if any(item.flags == MACRO_BODY_FLAG for item in old.symbols):
                macro_procs = macro_procs or MacroProcs.from_index(conn)
            old_spans = [
                (item.start_line, item.end_line) for item in materialized(old, macro_procs)
            ]
        for hunk in file_diff.hunks:
            entry: Unmapped | None = None
            changed_code = False
            lo, hi = hunk.new_range
            if hunk.new_count > 0:
                for number in range(max(lo, 1), min(hi, len(lines)) + 1):
                    if _NOT_CODE.match(lines[number - 1]):
                        continue
                    changed_code = True
                    if number in covered:
                        entry = None
                        continue
                    context = _context_of(lines, number - 1)
                    if entry is not None and entry.context == context:
                        entry.end_line = number
                        continue
                    entry = Unmapped(file_diff.path, number, number, context)
                    found.append(entry)
            if changed_code:
                continue
            context = _removed_context(hunk, spans, old_spans)
            if context is not None:
                found.append(Unmapped(file_diff.path, lo, lo, context, removed=True))
    return found


def _covers(spans: list[tuple[int, int]], first: int, last: int) -> bool:
    return any(start <= first and last <= end for start, end in spans)


def _removed_context(
    hunk: Hunk, spans: list[tuple[int, int]], old_spans: list[tuple[int, int]] | None
) -> str | None:
    """The first removed line of code that belonged to no symbol, if any."""
    # The gap is inside a symbol when the lines on both sides are.
    within = _covers(spans, hunk.new_start, hunk.new_start + 1)
    inside = within or _covers(spans, hunk.new_start, hunk.new_start)
    for offset, line in enumerate(blank_block_comments("\n".join(hunk.removed))):
        if _NOT_CODE.match(line):
            continue
        if old_spans is not None:
            number = hunk.old_start + offset
            inside = _covers(old_spans, number, number)
        elif _top_level(line) and not within:
            inside = False
        if not inside:
            return line.strip()[:120]
    return None


def type_var_names(conn: sqlite3.Connection, diffs: list[FileDiff]) -> dict[str, set[str]]:
    """Types whose own `var` lines were touched, with the names of those vars.

    A type's span covers its member procs, so a hunk inside a proc also falls
    inside the type. Only a hunk on one of the type's direct var lines can
    change what its procs read, so only those types should pull in their
    members (see `expand`). The names tell `expand` which subtype procs can
    read the changed default.

    Vars are matched by their own line span, not through the type row of the
    same file: a type declared in several files keeps one row (the winner of
    dedupe), and a var in another declaration would otherwise be invisible.
    """
    touched: dict[str, set[str]] = {}
    for file_diff in diffs:
        if file_diff.deleted or not file_diff.hunks:
            continue
        rows = conn.execute(
            """
            SELECT s.name, s.parent, s.start_line, s.end_line
            FROM symbols s JOIN files f ON f.id = s.file_id
            WHERE f.path = ? AND s.kind = 'var' AND s.parent IS NOT NULL
            """,
            (file_diff.path,),
        ).fetchall()
        for hunk in file_diff.hunks:
            lo, hi = hunk.new_range
            for row in rows:
                if not (row["end_line"] < lo or row["start_line"] > hi):
                    touched.setdefault(row["parent"], set()).add(row["name"])
    return touched


def type_var_changes(conn: sqlite3.Connection, diffs: list[FileDiff]) -> set[str]:
    """The types from `type_var_names` (kept for callers that need only the set)."""
    return set(type_var_names(conn, diffs))
