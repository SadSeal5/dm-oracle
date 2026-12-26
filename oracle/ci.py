"""Change impact for CI.

Given a unified diff, find the symbols whose source lines changed, expand them
along the reverse call graph, and suggest unit tests that exercise them.

The index is assumed to describe the *new* side of the diff (that is what
`oracle index` produces when it runs before this command). Deleted lines are
therefore anchored at the hunk's new-side position, which maps to the symbol
that still encloses that point.

A deleted file has no new side at all, so there is nothing to anchor to.
For those the diff's removed lines are parsed back into symbols, and the call
sites that referenced them are matched by raw name — after a re-index the
resolver has already turned those edges into `unresolved` with a NULL target.

A proc removed from a file that still exists is the same problem in miniature:
`--unified=0` carries no context, so the old file cannot be rebuilt from the
hunk. `--base-rev` closes that gap by asking git for the whole old file.
"""

from __future__ import annotations

import hashlib
import re
import sqlite3
import subprocess
import sys
from dataclasses import dataclass, field, replace
from pathlib import Path

from . import query, store
from .define_users import UserFinder, Users, declared_name
from .parser import (
    MACRO_BODY_FLAG, MACRO_BODY_PREFIX, ParsedFile, ParsedSymbol, _blank_block_comments, parse_source,
)
from .resolve import MacroProcs
from .misplaced import TIMER, find_misplaced
from .needs import Needs, merge_changes
from .order import Misread, Order
from .replaced import Replaced, find_replaced
from .signatures import ChangedParams, Checker, Misfit, params_by_proc
from .slips import Slip, find_slips

_HUNK = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")
_DIFF_GIT = re.compile(r"^diff --git a/(.+?) b/(.+)$")


@dataclass
class Hunk:
    old_start: int
    old_count: int
    new_start: int
    new_count: int
    # The text of the removed lines.
    removed: list[str] = field(default_factory=list)

    @property
    def new_range(self) -> tuple[int, int]:
        if self.new_count <= 0:
            return self.new_start, self.new_start
        return self.new_start, self.new_start + self.new_count - 1


@dataclass
class FileDiff:
    path: str
    old_path: str | None = None
    hunks: list[Hunk] = field(default_factory=list)
    added: bool = False
    deleted: bool = False
    # (old line number, text) for a deleted file. The index has no rows for it,
    # so this is the only description of what the file used to declare.
    removed_lines: list[tuple[int, str]] = field(default_factory=list)


@dataclass
class RemovedSymbol:
    path: str
    kind: str
    file: str
    line: int
    callers: list[query.CallEdge] = field(default_factory=list)
    # How many call sites matched, which can exceed len(callers); not exact
    # when the scan of candidate rows itself hit its ceiling.
    callers_total: int = 0
    callers_total_exact: bool = True


USERS_SHOWN = 50  # users of one define or global listed in the JSON report


@dataclass
class Unmapped:
    """Changed code that belongs to no indexed symbol.

    ``context`` is the first line of the top-level construct the code is in, such
    as ``GLOBAL_LIST_INIT(phobia_types, list(``. ``users`` are the procs and vars
    that use the define or global it declares (see `define_users`), or None when
    the code declares no name to look for.
    """

    file: str
    start_line: int
    end_line: int
    context: str
    removed: bool = False  # the code is gone; the lines are where it was
    users: list[str] | None = None
    users_exact: bool = True  # False when the search for users stopped early

    def to_dict(self) -> dict:
        return {
            "file": self.file,
            "line": self.start_line,
            "end_line": self.end_line,
            "context": self.context,
            "removed": self.removed,
            "users": None if self.users is None else self.users[:USERS_SHOWN],
            "users_total": None if self.users is None else len(self.users),
            "users_total_exact": self.users_exact,
        }


@dataclass
class Affected:
    symbol: query.SymbolHit | None
    depth: int
    roots: set[str] = field(default_factory=set)


@dataclass
class TestSuggestion:
    path: str
    reason: str


@dataclass
class Limit:
    """How much of one list a report shows, out of how much the analysis found.

    ``total_exact`` is false when the count itself stopped at a scan ceiling,
    so the real number is at least ``total``.
    """

    limit: int
    shown: int = 0
    total: int = 0
    total_exact: bool = True

    @property
    def truncated(self) -> bool:
        return self.total > self.shown or not self.total_exact

    def add(self, shown: int, total: int, exact: bool = True) -> None:
        self.shown += shown
        self.total += total
        self.total_exact = self.total_exact and exact

    def to_dict(self) -> dict:
        return {
            "truncated": self.truncated,
            "shown": self.shown,
            "total": self.total,
            "total_exact": self.total_exact,
            "limit": self.limit,
        }


@dataclass
class CIReport:
    base_rev: str | None = None
    stale_files: list[str] = field(default_factory=list)
    diffs: list[FileDiff] = field(default_factory=list)
    changed: list[query.SymbolHit] = field(default_factory=list)
    removed: list[RemovedSymbol] = field(default_factory=list)
    unmapped: list[Unmapped] = field(default_factory=list)
    # Procs whose parameters changed while some calls or overrides kept the old ones.
    parameters: list[ChangedParams] = field(default_factory=list)
    # Calls in the diff that pass arguments their callee does not take.
    misfits: list[Misfit] = field(default_factory=list)
    # Definitions that never run, because the same file defines the proc again.
    replaced: list[Replaced] = field(default_factory=list)
    # Overrides whose parameters are in another order than their callers pass them.
    misread: list[Misread] = field(default_factory=list)
    # Lines that cannot do what they were written for.
    slips: list[Slip] = field(default_factory=list)
    affected: dict[str, Affected] = field(default_factory=dict)
    tests: list[TestSuggestion] = field(default_factory=list)
    # Limits that cut the analysis short. Reported, never silent.
    notes: list[str] = field(default_factory=list)
    # Per list: how much is shown out of how much was found.
    limits: dict[str, Limit] = field(default_factory=dict)

    @property
    def truncated(self) -> bool:
        return any(item.truncated for item in self.limits.values())

    @property
    def affected_total(self) -> int:
        """Affected symbols found, including the ones the limit left out."""
        item = self.limits.get("affected")
        return max(len(self.affected), item.total if item else 0)

    def ordered_affected(self) -> list[Affected]:
        return sorted(
            (item for item in self.affected.values() if item.symbol is not None),
            key=lambda item: (item.depth, item.symbol.path),
        )

    def to_dict(self) -> dict:
        return {
            "base_rev": self.base_rev,
            "stale_files": list(self.stale_files),
            "notes": list(self.notes),
            "truncated": self.truncated,
            "limits": {name: item.to_dict() for name, item in self.limits.items()},
            "files": [
                {"path": item.path, "added": item.added, "deleted": item.deleted}
                for item in self.diffs
            ],
            "changed": [
                {
                    "path": hit.path,
                    "kind": hit.kind,
                    "file": hit.file,
                    "line": hit.start_line,
                }
                for hit in self.changed
            ],
            "removed": [
                {
                    "path": symbol.path,
                    "kind": symbol.kind,
                    "file": symbol.file,
                    "line": symbol.line,
                    "callers_total": max(symbol.callers_total, len(symbol.callers)),
                    "callers_truncated": (
                        symbol.callers_total > len(symbol.callers)
                        or not symbol.callers_total_exact
                    ),
                    "callers": [
                        {
                            "caller": edge.caller_path,
                            "file": edge.caller_file,
                            "line": edge.caller_line,
                            "raw": edge.callee_raw,
                        }
                        for edge in symbol.callers
                    ],
                }
                for symbol in self.removed
            ],
            "unmapped": [item.to_dict() for item in self.unmapped],
            "parameters": [item.to_dict() for item in self.parameters],
            "misfits": [item.to_dict() for item in self.misfits],
            "replaced": [item.to_dict() for item in self.replaced],
            "misread": [item.to_dict() for item in self.misread],
            "slips": [item.to_dict() for item in self.slips],
            "affected": [
                {
                    "path": item.symbol.path,
                    "kind": item.symbol.kind,
                    "file": item.symbol.file,
                    "line": item.symbol.start_line,
                    "depth": item.depth,
                    "roots": sorted(item.roots),
                }
                for item in self.ordered_affected()
            ],
            "tests": [
                {"path": item.path, "reason": item.reason}
                for item in self.tests
            ],
        }


def _strip_prefix(path: str) -> str:
    path = path.strip().strip('"')
    if path.startswith("a/") or path.startswith("b/"):
        return path[2:]
    return path


def parse_unified_diff(text: str) -> list[FileDiff]:
    """Parse ``git diff`` output into per-file hunks, keeping only ``.dm``.

    For a deleted file the removed lines are kept: they are the old side of the
    diff, and the only way to know which symbols the file used to declare.
    """
    files: list[FileDiff] = []
    current: FileDiff | None = None
    in_hunk = False
    old_line = 0

    for line in text.splitlines():
        match = _DIFF_GIT.match(line)
        if match:
            current = FileDiff(path=match.group(2), old_path=match.group(1))
            files.append(current)
            in_hunk = False
            continue

        # `--- ` and `+++ ` are headers only before the first hunk; inside a
        # hunk they are ordinary removed/added source lines.
        if not in_hunk and line.startswith("--- "):
            if current is None:
                current = FileDiff(path="")
                files.append(current)
            old = line[4:].strip()
            if old == "/dev/null":
                current.added = True
            else:
                current.old_path = _strip_prefix(old)
            continue

        if not in_hunk and line.startswith("+++ "):
            if current is None:
                current = FileDiff(path="")
                files.append(current)
            new = line[4:].strip()
            if new == "/dev/null":
                current.deleted = True
                if current.old_path:
                    current.path = current.old_path
            else:
                current.path = _strip_prefix(new)
            continue

        match = _HUNK.match(line)
        if match and current is not None:
            in_hunk = True
            old_line = int(match.group(1))
            current.hunks.append(
                Hunk(
                    old_start=int(match.group(1)),
                    old_count=int(match.group(2)) if match.group(2) is not None else 1,
                    new_start=int(match.group(3)),
                    new_count=int(match.group(4)) if match.group(4) is not None else 1,
                )
            )
            continue

        if not in_hunk or current is None:
            continue
        if line.startswith("\\"):
            continue  # "\ No newline at end of file"
        if line.startswith("-"):
            current.hunks[-1].removed.append(line[1:])
            if current.deleted:
                current.removed_lines.append((old_line, line[1:]))
            old_line += 1
        elif line.startswith("+"):
            continue
        else:
            old_line += 1  # context line

    return [
        item
        for item in files
        if item.path.endswith(".dm") and (item.hunks or item.deleted)
    ]


def _old_text(lines: list[tuple[int, str]]) -> str:
    """Rebuild the old file from removed lines, padding so line numbers match.

    `git diff --unified=0` emits no context lines, so the reconstruction is
    only complete for a whole-file deletion. For anything else use
    :func:`read_old_sources`, which reads the real old file from git.
    """
    if not lines:
        return ""
    first = lines[0][0]
    out: list[str] = [""] * max(0, first - 1)
    expected = first
    for line_number, text in lines:
        while expected < line_number:
            out.append("")
            expected += 1
        out.append(text)
        expected = line_number + 1
    return "\n".join(out)


def _validate_git_ref(ref: str) -> str:
    if not ref or ref.startswith("-") or any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in ref):
        raise ValueError(f"invalid git ref: {ref!r}")
    return ref


def git_diff(root: Path, base: str | None = "HEAD", staged: bool = False) -> str:
    """Run ``git diff`` in *root* and return unified output."""
    command = [
        "git",
        "-C",
        str(root),
        "diff",
        "--unified=0",
        "--no-color",
        "--no-ext-diff",
        "--find-renames",
    ]
    if staged:
        command.append("--cached")
    if base:
        _validate_git_ref(base)
        command.extend(["--end-of-options", base])
    # The rest is dropped later anyway, and a partial clone would download every changed icon for it.
    command.extend(["--", "*.dm"])
    result = subprocess.run(
        command,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if result.returncode != 0:
        raise RuntimeError(result.stderr.strip() or "git diff failed")
    return result.stdout


def git_has_rev(root: Path, rev: str) -> bool:
    """Whether *rev* names a commit in *root*."""
    try:
        _validate_git_ref(rev)
    except ValueError:
        return False
    result = subprocess.run(
        [
            "git",
            "-C",
            str(root),
            "rev-parse",
            "--verify",
            "--quiet",
            "--end-of-options",
            f"{rev}^{{commit}}",
        ],
        capture_output=True,
        text=True,
    )
    return result.returncode == 0


def git_show(root: Path, rev: str, path: str) -> str | None:
    """Return *path* as it was at *rev*, or ``None`` when git cannot produce it.

    A file that did not exist at *rev* (an addition) and a path that is not
    tracked both return ``None``; the caller falls back to the diff text.
    """
    _validate_git_ref(rev)
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in path):
        raise ValueError(f"invalid git path: {path!r}")
    result = subprocess.run(
        ["git", "-C", str(root), "show", "--end-of-options", f"{rev}:{path}"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if result.returncode != 0:
        return None
    return result.stdout


def read_old_sources(root: Path, diffs: list[FileDiff], rev: str) -> dict[str, str]:
    """Old-side text for every diffed file that still exists at *rev*.

    Keyed by the *new* path, because that is what the rest of the report uses;
    the lookup itself uses ``old_path`` so a file renamed in the same diff is
    read under its old name. Added files are skipped: they have no old side.
    """
    sources: dict[str, str] = {}
    for file_diff in diffs:
        if file_diff.added:
            continue
        # Every hunk is a pure insertion, so nothing can have been removed.
        if file_diff.hunks and all(hunk.old_count == 0 for hunk in file_diff.hunks):
            continue
        path = file_diff.old_path or file_diff.path
        if not path:
            continue
        text = git_show(root, rev, path)
        if text is not None:
            sources[file_diff.path] = text
    return sources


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
        file_hits = [query._row_to_hit(row) for row in rows]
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
        lines = _blank_block_comments(text)
        covered = {number for first, last in spans for number in range(first, last + 1)}
        old_text = (old_sources or {}).get(file_diff.path)
        old_spans: list[tuple[int, int]] | None = None
        if old_text is not None:
            old = parse_source(old_text.encode("utf-8"), file_diff.path, _index_defines(conn))
            if any(item.flags == MACRO_BODY_FLAG for item in old.symbols):
                macro_procs = macro_procs or MacroProcs.from_index(conn)
            old_spans = [
                (item.start_line, item.end_line) for item in _materialized(old, macro_procs)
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


def find_users(
    conn: sqlite3.Connection,
    root: Path,
    unmapped: list[Unmapped],
    notes: list[str],
    limit: Limit,
) -> tuple[dict[str, set[str]], dict[str, set[str]]]:
    """Fill in ``users`` of each entry, and return what the change reaches through them.

    The first result maps a proc to the names it uses (``#define MAX_HEAT``), the
    second a type to its vars whose default uses one, as `type_var_names` does.
    """
    procs: dict[str, set[str]] = {}
    type_vars: dict[str, set[str]] = {}
    finder = UserFinder(conn, root)
    found_for: dict[tuple[str, bool, str], Users] = {}
    for item in unmapped:
        declared = declared_name(item.context)
        if declared is None:
            continue
        name, is_global_var = declared
        key = (name, is_global_var, item.file)
        found = found_for.get(key)
        if found is None:
            found = found_for[key] = finder.find(*key)
            label = f"GLOB.{name}" if is_global_var else name
            for count, kept, what in (
                (len(found.procs), sorted(found.procs)[:MEMBER_LIMIT], "procs"),
                (len(found.vars), sorted(found.vars)[:VAR_USER_LIMIT], "var defaults"),
            ):
                limit.add(len(kept), count, exact=not found.cut)
                if count > len(kept) or found.cut:
                    more = "at least " if found.cut else ""
                    notes.append(
                        f"{more}{count:,} {what} use {label}; only {len(kept):,} were expanded"
                    )
                for user in kept:
                    if isinstance(user, str):
                        procs.setdefault(user, set()).add(label)
                    else:
                        type_vars.setdefault(user[0], set()).add(user[1])
        item.users = found.paths()
        item.users_exact = not found.cut
    return procs, type_vars


def _covers(spans: list[tuple[int, int]], first: int, last: int) -> bool:
    return any(start <= first and last <= end for start, end in spans)


def _removed_context(
    hunk: Hunk, spans: list[tuple[int, int]], old_spans: list[tuple[int, int]] | None
) -> str | None:
    """The first removed line of code that belonged to no symbol, if any."""
    # The gap is inside a symbol when the lines on both sides are.
    within = _covers(spans, hunk.new_start, hunk.new_start + 1)
    inside = within or _covers(spans, hunk.new_start, hunk.new_start)
    for offset, line in enumerate(_blank_block_comments("\n".join(hunk.removed))):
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


_REMOVED_KINDS = ("proc", "type", "verb")


def _escape_like(text: str) -> str:
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _owner_of(path: str) -> str:
    """``/obj/item/proc/foo`` → ``/obj/item``; ``/proc/foo`` → ``/``."""
    for marker in ("/proc/", "/var/", "/verb/"):
        if marker in path:
            return path.split(marker, 1)[0] or "/"
    return path


CALLER_SCAN_LIMIT = 2000


def _calls_of_removed(
    conn: sqlite3.Connection, path: str, test_prefix: str | None = None, limit: int = -1
) -> tuple[list[sqlite3.Row], bool]:
    """Calls that reached *path* before it was removed, and whether that is all of them.

    A type is created by its path. A proc is matched by name, because the index
    no longer knows the target: the call is left unresolved, or fell back to the
    definition the removed proc overrode. A call that reaches any other proc,
    or a builtin such as `list.Join()`, only shares the name.
    """
    owner, name = _owner_of(path), path.rsplit("/", 1)[-1]
    if owner == path:
        where, values = "c.callee_raw = ?", [path]
    else:
        overridden = [
            f"{'' if ancestor == '/' else ancestor}{marker}{name}"
            for ancestor in store.inheritance_chain(conn, owner if owner != "/" else None)[1:]
            for marker in ("/proc/", "/verb/")
        ]
        where = f"""
            (c.callee_raw = ? OR c.callee_raw GLOB ? OR c.callee_raw = ?)
            AND (
                (c.callee_path IS NULL AND COALESCE(c.resolution, '') NOT IN ('builtin', 'macro'))
                OR c.callee_path IN ({", ".join("?" for _ in overridden)})
            )
            """
        values = [name, f"*.{name}", path, *overridden]
    if test_prefix is not None:
        where += " AND cs.path LIKE ? ESCAPE '\\'"
        values.append(f"{_escape_like(test_prefix)}%")
    rows = conn.execute(
        f"""
        SELECT cs.path AS caller_path, cs.parent AS caller_parent,
               cf.path AS caller_file, cs.start_line AS caller_line,
               c.callee_raw, c.callee_path, c.resolution, c.line
        FROM calls c
        LEFT JOIN symbols cs ON cs.id = c.caller_symbol_id
        LEFT JOIN files cf ON cf.id = cs.file_id
        WHERE {where}
        ORDER BY c.id
        LIMIT ?
        """,
        [*values, limit],
    ).fetchall()
    return rows, limit < 0 or len(rows) < limit


def _callers_by_name(
    conn: sqlite3.Connection,
    symbol: RemovedSymbol,
    family: set[str] | None = None,
    limit: int = 20,
) -> list[query.CallEdge]:
    """Call sites that could have reached a symbol that no longer exists.

    A member proc only counts callers on the owner type or one of its
    descendants, otherwise every `turn_on()` that lost its target would be
    reported.
    """
    rows, complete = _calls_of_removed(conn, symbol.path, limit=CALLER_SCAN_LIMIT)

    # A type is instantiated from anywhere, so its family says nothing about
    # who could call it; only member procs get the restriction.
    owner = _owner_of(symbol.path) if symbol.kind != "type" else "/"
    if family is None:
        family = query.type_family(conn, owner) if owner != "/" else set()

    edges: list[query.CallEdge] = []
    total = 0
    for row in rows:
        if family and not (row["caller_parent"] in family or row["caller_path"] == owner):
            continue
        # Keep counting past the limit, so the report can say how many it left out.
        total += 1
        if len(edges) >= limit:
            continue
        edges.append(
            query.CallEdge(
                caller_path=row["caller_path"],
                caller_file=row["caller_file"],
                caller_line=row["caller_line"],
                callee_raw=row["callee_raw"],
                callee_path=row["callee_path"],
                resolution=row["resolution"],
                line=int(row["line"]),
            )
        )
    symbol.callers_total = total
    symbol.callers_total_exact = complete
    return edges


def _index_defines(conn: sqlite3.Connection) -> dict[str, str] | None:
    from .indexer import _stored_defines

    return _stored_defines(conn)


def removed_symbols(
    conn: sqlite3.Connection,
    diffs: list[FileDiff],
    limit: int = 200,
    old_sources: dict[str, str] | None = None,
) -> list[RemovedSymbol]:
    """Symbols a changed file no longer declares, with their surviving call sites.

    The index describes the *new* side of the diff, so a deleted file's symbols
    are simply absent and `changed_symbols` has nothing to anchor its hunks to.
    The diff still carries the old text, so parse that and keep the paths the
    index no longer defines.

    *old_sources* maps a diffed file to its content at a base revision. That is
    what makes a proc removed from a *surviving* file visible: `--unified=0`
    hunks carry no context, so the old file cannot be rebuilt from them. When a
    file is missing from the mapping, a whole-file deletion still falls back to
    its removed lines.
    """
    removed: list[RemovedSymbol] = []
    seen: set[str] = set()
    sources = old_sources or {}
    macro_procs: MacroProcs | None = None

    for file_diff in diffs:
        text = sources.get(file_diff.path)
        if text is None:
            if not file_diff.deleted or not file_diff.removed_lines:
                continue
            text = _old_text(file_diff.removed_lines)
        if not text.strip():
            continue
        old_path = file_diff.old_path or file_diff.path
        # Parse the old side with the same build defines the index used, or the
        # two sides would disagree about which branches exist.
        parsed = parse_source(text.encode("utf-8"), old_path, _index_defines(conn))
        if any(symbol.flags == MACRO_BODY_FLAG for symbol in parsed.symbols):
            macro_procs = macro_procs or MacroProcs.from_index(conn)
        for symbol in _materialized(parsed, macro_procs):
            if symbol.kind not in _REMOVED_KINDS or symbol.path in seen:
                continue
            seen.add(symbol.path)
            # A type or proc can be declared in several files; only report the
            # ones the index really lost.
            if conn.execute(
                "SELECT 1 FROM symbols WHERE path = ? LIMIT 1", (symbol.path,)
            ).fetchone():
                continue
            removed.append(
                RemovedSymbol(
                    path=symbol.path,
                    kind=symbol.kind,
                    file=old_path,
                    line=symbol.start_line,
                )
            )
            if len(removed) >= limit:
                break
        if len(removed) >= limit:
            break

    families: dict[str, set[str]] = {}
    for symbol in removed:
        owner = _owner_of(symbol.path) if symbol.kind != "type" else "/"
        if owner != "/" and owner not in families:
            families[owner] = query.type_family(conn, owner)
        symbol.callers = _callers_by_name(
            conn, symbol, family=families.get(owner, set())
        )
    return removed


def argument_checker(
    conn: sqlite3.Connection,
    root: Path,
    diffs: list[FileDiff],
    old_sources: dict[str, str] | None = None,
) -> Checker:
    """Compares call arguments with parameters, those before the diff and those after it.

    Without *old_sources* the old parameters come from the removed lines, so
    only a header with its whole path on one line is seen.
    """
    sources = old_sources or {}
    defines = _index_defines(conn)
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
    return Checker(conn, root, before, touched)


def _all_misfits(checker: Checker, needs: Needs, order: Order) -> list[Misfit]:
    """Every call in the touched lines whose arguments are wrong, by place."""
    misplaced = find_misplaced(checker)
    # The delay is also one argument too many for the callback: say it once.
    timers = {(item.call.file, item.call.line) for item in misplaced if item.callee == TIMER}
    return sorted(
        [
            *(item for item in checker.misfits() if (item.call.file, item.call.line) not in timers),
            *needs.misfits(),
            *misplaced,
            *order.misfits(),
        ],
        key=lambda item: (item.call.file, item.call.line, item.callee),
    )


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
    arguments = argument_checker(conn, root, diffs, old_sources)
    needs, order = Needs(arguments), Order(arguments)
    return CIReport(
        diffs=diffs,
        removed=removed[:REMOVED_LIMIT],
        parameters=merge_changes(arguments.run(), needs.left_behind()),
        misfits=_all_misfits(arguments, needs, order),
        replaced=find_replaced(arguments),
        misread=order.misread(),
        slips=find_slips(arguments),
        limits={"removed": removed_limit},
    )


def audit(conn: sqlite3.Connection, root: Path, prefix: str = "") -> CIReport:
    """The checks that need no older version, run on every indexed file under *prefix*."""
    files = [row["path"] for row in conn.execute("SELECT path FROM files ORDER BY path")]
    touched = {path: [(1, sys.maxsize)] for path in files if path.startswith(prefix)}
    checker = Checker(conn, root, {}, touched)
    order = Order(checker)
    return CIReport(
        misfits=_all_misfits(checker, Needs(checker), order),
        replaced=find_replaced(checker),
        misread=order.misread(),
        slips=find_slips(checker),
    )


def _materialized(parsed: ParsedFile, macro_procs: MacroProcs | None) -> list[ParsedSymbol]:
    """The parsed symbols, with each macro body named as the index names it.

    A removed `ADMIN_VERB(...)` body is the proc its macro declares, and a
    removed `SUBSYSTEM_DEF(...)` body a type with its vars. A body whose macro
    declares neither is not a symbol (see `materialize_macro_procs`).
    """
    invocations = {line: (name, args) for name, args, line, _vars in parsed.macro_calls}
    symbols: list[ParsedSymbol] = []
    types: dict[str, str] = {}  # provisional path -> the type it turned out to be
    for symbol in parsed.symbols:
        if symbol.flags != MACRO_BODY_FLAG:
            if (symbol.parent or "").startswith(MACRO_BODY_PREFIX):
                if symbol.parent not in types:
                    continue
                symbol.parent = types[symbol.parent]
                symbol.path = f"{symbol.parent}/var/{symbol.name}"
            symbols.append(symbol)
            continue
        invocation = invocations.get(symbol.start_line)
        target = macro_procs.target(*invocation) if macro_procs and invocation else None
        if target is not None:
            if target.kind == "type":
                types[symbol.path] = target.path
            symbol.kind, symbol.path, symbol.name = target.kind, target.path, target.name
            symbols.append(symbol)
    return symbols


def removed_impact(
    conn: sqlite3.Connection,
    removed: list[RemovedSymbol],
    test_prefix: str | None = None,
) -> dict[str, Affected]:
    """Direct call sites of removed symbols, as depth-1 affected entries.

    Transitive expansion is deliberately skipped: the removed symbol is no
    longer in the graph, so every caller is a first-order breakage and the
    blast radius beyond it is the same one `expand` already reports for the
    changed symbols.
    """
    affected: dict[str, Affected] = {}
    for symbol in removed:
        for edge in symbol.callers:
            caller = edge.caller_path
            if not caller:
                continue
            if test_prefix and caller.startswith(test_prefix):
                continue
            entry = affected.get(caller)
            if entry is None:
                entry = Affected(symbol=None, depth=1, roots=set())
                affected[caller] = entry
            entry.roots.add(symbol.path)
    _fill_symbols(conn, affected)
    return affected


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


_IDENT = re.compile(r"[A-Za-z_]\w*")
_READER_KINDS = ("proc", "verb")


def _word_pattern(names: set[str]) -> re.Pattern[str]:
    """One word-bounded pattern for every name, as `context._referenced_vars` matches."""
    return re.compile(r"\b(?:" + "|".join(re.escape(name) for name in sorted(names)) + r")\b")


def _var_readers(
    conn: sqlite3.Connection,
    type_paths: set[str],
    var_names: set[str],
) -> list[str]:
    """Procs on *type_paths* whose body mentions one of *var_names* as a word.

    FTS narrows the candidates (it splits on ``_``, so ``old_value`` also finds
    a body that says ``old value``); the stored body is then checked with a
    word-bounded match, so ``cooldown`` does not match ``cooldown_time``. A
    comment or string that names the var still counts: that over-approximates,
    which is the safe direction for a gate.

    The FTS body is cut at the indexer's ``MAX_FTS_BODY``; a proc longer than
    that may mention the var past the cut, so it is kept without checking.
    """
    from .indexer import MAX_FTS_BODY

    names = {name for name in var_names if _IDENT.fullmatch(name)}
    if not type_paths or not names:
        return []
    pattern = _word_pattern(names)
    match = "body : (" + " OR ".join(f'"{name}"' for name in sorted(names)) + ")"
    kinds = ",".join("?" for _ in _READER_KINDS)
    found: set[str] = set()
    paths = sorted(type_paths)
    for start in range(0, len(paths), 400):
        chunk = paths[start : start + 400]
        placeholders = ",".join("?" for _ in chunk)
        rows = conn.execute(
            f"""
            SELECT s.path, symbols_fts.body AS body
            FROM symbols_fts
            JOIN symbols s ON s.id = symbols_fts.rowid
            WHERE symbols_fts MATCH ? AND s.kind IN ({kinds})
              AND s.parent IN ({placeholders})
            """,
            (match, *_READER_KINDS, *chunk),
        ).fetchall()
        for row in rows:
            if pattern.search(row["body"] or ""):
                found.add(row["path"])
        rows = conn.execute(
            f"""
            SELECT path FROM symbols
            WHERE kind IN ({kinds}) AND parent IN ({placeholders})
              AND end_byte - start_byte > ?
            """,
            (*_READER_KINDS, *chunk, MAX_FTS_BODY),
        ).fetchall()
        found.update(row["path"] for row in rows)
    return sorted(found)


def _ancestor_scope(
    conn: sqlite3.Connection,
    type_path: str,
    var_names: set[str],
) -> dict[str, set[str]]:
    """Ancestors of *type_path* whose procs can read each of *var_names* off it.

    A line like ``force = 20`` on ``/obj/item/hammer`` overrides a default that
    ``/obj/item`` declares, and ``/obj/item/proc/attack`` reads it whenever it
    runs on a hammer. So the ancestors up to (and including) the farthest one
    that declares the var are in scope. A var the type declares fresh, or a
    built-in var no ancestor declares, has no ancestor readers.
    """
    chain = store.inheritance_chain(conn, type_path)[1:]
    if not chain:
        return {}
    scope: dict[str, set[str]] = {}
    placeholders = ",".join("?" for _ in chain)
    for name in sorted(var_names):
        # `+kind`: there are 200,000 vars, so look the name up first.
        rows = conn.execute(
            f"SELECT DISTINCT parent FROM symbols "
            f"WHERE +kind = 'var' AND name = ? AND parent IN ({placeholders})",
            (name, *chain),
        ).fetchall()
        declared = {row["parent"] for row in rows}
        if not declared:
            continue
        farthest = max(chain.index(parent) for parent in declared)
        for ancestor in chain[: farthest + 1]:
            scope.setdefault(ancestor, set()).add(name)
    return scope


class _LazyResolver:
    """One `resolve.Resolver`, built on first use (it loads the whole index)."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self.conn = conn
        self._resolver = None
        self._children: dict[str, list[str]] | None = None

    def children(self) -> dict[str, list[str]]:
        if self._children is None:
            self._children = query.type_children(self.conn)
        return self._children

    def get(self):
        if self._resolver is None:
            from .resolve import Resolver

            self._resolver = Resolver(self.conn)
        return self._resolver


# `H.foo`, `H?.foo`, `user.mind.foo`: a chain of plain names ending in a
# member access. A chain that starts after a call, an index or a `:` cannot be
# typed, so the character before it must not continue an expression.
_RECEIVER = r"(?<![\w.\]):])((?:[A-Za-z_]\w*\??\.)*[A-Za-z_]\w*)\??\."


def _member_read_pattern(names: set[str]) -> re.Pattern[str]:
    alternatives = "|".join(re.escape(name) for name in sorted(names))
    # A following `(` makes it a proc call of the same name, not a var read;
    # a plain `=` makes it a write, which does not see the default (`+=` and
    # `==` still read it).
    return re.compile(_RECEIVER + r"(" + alternatives + r")\b(?!\s*\()(?!\s*=(?!=))")


def _typed_member_readers(
    conn: sqlite3.Connection,
    resolver,
    type_path: str,
    var_names: set[str],
    ancestor_scope: dict[str, set[str]],
    exclude: set[str],
) -> set[str]:
    """Procs anywhere that read ``x.name`` where ``x`` is typed so it can be a *type_path*.

    `var_seed_procs` finds the procs whose ``src`` can be the changed type;
    this finds the rest: ``H.foo`` where ``H`` is a typed local, argument,
    ``istype`` narrowing or typed var chain (``user.mind.foo``), typed by the
    same receiver inference the call resolver uses.

    A receiver of type ``U`` can hold a *type_path* object when ``U`` is the
    type or a subtype that does not set the var again itself (an override on
    the way down hides the changed default from every ``U``), or an ancestor
    within *ancestor_scope* for that name. An untyped receiver, a ``:``
    access or a chain through a call is skipped: a seed there would be a
    guess, and a wrong seed fails a ``--fail-on-affected`` gate.
    """
    names = {name for name in var_names if _IDENT.fullmatch(name)}
    if not names:
        return set()
    declared: dict[str, set[str]] = {}
    for name in names:
        rows = conn.execute(
            "SELECT DISTINCT parent FROM symbols WHERE +kind = 'var' AND name = ?", (name,)
        ).fetchall()
        declared[name] = {row["parent"] for row in rows if row["parent"]}

    reachable: dict[tuple[str, str], bool] = {}

    def can_hold(receiver_type: str, name: str) -> bool:
        key = (receiver_type, name)
        if key not in reachable:
            chain = resolver.ancestors(receiver_type)
            if type_path in chain:
                below = chain[: chain.index(type_path)]
                ok = not any(ancestor in declared[name] for ancestor in below)
            else:
                ok = name in ancestor_scope.get(receiver_type, ())
            reachable[key] = ok
        return reachable[key]

    pattern = _member_read_pattern(names)
    match = "body : (" + " OR ".join(f'"{name}"' for name in sorted(names)) + ")"
    kinds = ",".join("?" for _ in _READER_KINDS)
    rows = conn.execute(
        f"""
        SELECT s.path, s.start_line, symbols_fts.body AS body
        FROM symbols_fts
        JOIN symbols s ON s.id = symbols_fts.rowid
        WHERE symbols_fts MATCH ? AND s.kind IN ({kinds})
        """,
        (match, *_READER_KINDS),
    ).fetchall()
    found: set[str] = set()
    for row in rows:
        path = row["path"]
        if path in exclude or path in found:
            continue
        body = row["body"] or ""
        for hit in pattern.finditer(body):
            # The stored body starts on the proc's header line.
            line = int(row["start_line"]) + body.count("\n", 0, hit.start())
            receiver_type = resolver._infer_receiver(hit.group(1), path, line)
            if receiver_type and can_hold(receiver_type, hit.group(2)):
                found.add(path)
                break
    return found


def var_seed_procs(
    conn: sqlite3.Connection,
    type_path: str,
    var_names: set[str],
    resolver: "_LazyResolver | None" = None,
) -> list[str]:
    """Every proc whose behaviour a changed default of *var_names* on *type_path* can change.

    Those are the procs that mention one of the names (word-bounded) and run
    with ``src`` of this type: its own procs, its subtypes' procs (which
    inherit the default unless they override it), and, for a var that
    overrides an inherited one, the procs of the ancestors that declare it.
    With a *resolver*, also the procs elsewhere that read the var through a
    typed reference (``H.foo``; see `_typed_member_readers`).
    """
    family = query.type_family(
        conn, type_path, children=resolver.children() if resolver is not None else None
    )
    readers = set(_var_readers(conn, family, var_names))
    scope = _ancestor_scope(conn, type_path, var_names)
    by_names: dict[frozenset[str], set[str]] = {}
    for ancestor, names in scope.items():
        by_names.setdefault(frozenset(names), set()).add(ancestor)
    for names, ancestors in by_names.items():
        readers.update(_var_readers(conn, ancestors, set(names)))
    if resolver is not None:
        readers |= _typed_member_readers(
            conn, resolver.get(), type_path, var_names, scope, readers
        )
    return sorted(readers)


MEMBER_LIMIT = 1000
VAR_USER_LIMIT = 200  # var defaults followed per changed define; each one costs a search


def _member_procs(
    conn: sqlite3.Connection,
    type_path: str,
    limit: int | None = None,
) -> tuple[list[str], int]:
    """Direct member procs of *type_path*, cut at *limit*, and how many there are."""
    limit = MEMBER_LIMIT if limit is None else limit
    rows = conn.execute(
        "SELECT path FROM symbols WHERE parent = ? AND kind = 'proc' ORDER BY start_line",
        (type_path,),
    ).fetchall()
    paths = [row["path"] for row in rows]
    return paths[:limit], len(paths)


def expand(
    conn: sqlite3.Connection,
    seeds: list[query.SymbolHit],
    max_depth: int = 3,
    limit: int = 400,
    test_prefix: str | None = None,
    include_synthetic: bool = True,
    var_changed_types: "set[str] | dict[str, set[str]] | None" = None,
    notes: list[str] | None = None,
    seed_limit: Limit | None = None,
    seeded: set[str] | None = None,
    resolver: "_LazyResolver | None" = None,
    users: dict[str, set[str]] | None = None,
) -> dict[str, Affected]:
    """Transitive reverse dependencies of the changed symbols.

    A changed type pulls in procs first, because a var default is read by
    procs and those procs' callers are the ones that actually break. When
    *var_changed_types* is given, only types in it pull in procs, so an edit to
    a comment or a blank line inside a type does not mark anything as affected.
    ``None`` keeps the old behaviour: every member proc of a changed type.

    Given a dict (type -> changed var names), a type seeds only the procs that
    mention one of those names as a word: on the type, its subtypes, and the
    ancestors that declare an overridden var (see `var_seed_procs`). A type
    whose names are unknown (an empty set) falls back to all its member procs.
    Any limit that cuts a list short is appended to *notes* and counted in
    *seed_limit*.

    Symbols under *test_prefix* are skipped: unit tests are the verification
    step, reported separately, not part of the blast radius.

    *seeded*, when given, receives the starting points of the walk: the
    changed symbols and the procs a var change seeds. They are not in the
    result (which holds their callers), but a test that calls one of them
    directly is the most relevant test there is (see `suggest_tests`).
    *resolver* types the receivers of ``x.var`` reads; one is built on first
    use when not given.

    *users* maps a proc to the changed defines and globals it uses. No symbol
    stands for those, so the proc itself is reported, at depth 1.
    """
    lazy = resolver or _LazyResolver(conn)
    var_map: dict[str, set[str]] | None = None
    if var_changed_types is not None:
        var_map = (
            var_changed_types
            if isinstance(var_changed_types, dict)
            else {type_path: set() for type_path in var_changed_types}
        )
    roots: dict[str, set[str]] = {}

    def seed_type(type_path: str) -> None:
        names = var_map.get(type_path) if var_map else None
        if names:
            procs = var_seed_procs(conn, type_path, names, lazy)
            total = len(procs)
            kept = procs[:MEMBER_LIMIT]
            what = f"procs read the changed vars of {type_path}"
        else:
            kept, total = _member_procs(conn, type_path)
            what = f"member procs on {type_path}"
        if seed_limit is not None:
            seed_limit.add(len(kept), total)
        if total > len(kept) and notes is not None:
            notes.append(
                f"{total:,} {what}; only {len(kept):,} were expanded "
                f"(limit {MEMBER_LIMIT:,})"
            )
        for member in kept:
            roots.setdefault(member, set()).add(type_path)

    seeded_types: set[str] = set()
    for seed in seeds:
        roots.setdefault(seed.path, set()).add(seed.path)
        if seed.kind == "type" and (var_map is None or seed.path in var_map):
            seeded_types.add(seed.path)
            seed_type(seed.path)
    # A var changed in a declaration that is not the kept row leaves no type
    # seed, so the type's members must be seeded from the var map instead.
    if var_map:
        for type_path in sorted(var_map):
            if type_path not in seeded_types:
                roots.setdefault(type_path, set()).add(type_path)
                seed_type(type_path)

    if seeded is not None:
        seeded.update(roots, users or ())
    seen = set(roots)
    affected: dict[str, Affected] = {}
    frontier = set(roots)
    synthetic_clause = "" if include_synthetic else " AND c.synthetic = 0"

    for depth in range(1, max_depth + 1):
        if not (frontier or (users and depth == 1)) or len(affected) >= limit:
            break
        next_frontier: set[str] = set()
        # Sorted, so the same diff gives the same report when a limit cuts it.
        items = sorted(frontier)
        for start in range(0, len(items), 400):
            if len(affected) >= limit:
                break
            chunk = items[start : start + 400]
            # A call written against a base proc can dispatch to an override in
            # the frontier, so also query the base paths, and map each back to
            # every frontier symbol it stands for.
            stands_for: dict[str, set[str]] = {}
            for item in chunk:
                stands_for.setdefault(item, set()).add(item)
                for base in query.dispatch_base_paths(conn, item):
                    stands_for.setdefault(base, set()).add(item)
            targets = list(stands_for)
            placeholders = ",".join("?" for _ in targets)
            rows = conn.execute(
                f"""
                SELECT DISTINCT cs.path AS caller, c.callee_path AS callee
                FROM calls c JOIN symbols cs ON cs.id = c.caller_symbol_id
                WHERE c.callee_path IN ({placeholders}){synthetic_clause}
                ORDER BY cs.path, c.callee_path
                """,
                targets,
            ).fetchall()
            for row in rows:
                caller = row["caller"]
                if not caller:
                    continue
                # Roots propagate outward, so the report can say which change
                # a caller is downstream of.
                caller_roots = roots.setdefault(caller, set())
                for callee in stands_for.get(row["callee"], ()):
                    caller_roots |= roots.get(callee, set())
                if caller in seen:
                    continue
                seen.add(caller)
                if test_prefix and caller.startswith(test_prefix):
                    continue
                next_frontier.add(caller)
                affected[caller] = Affected(symbol=None, depth=depth, roots=roots[caller])
                if len(affected) >= limit:
                    break
            if len(affected) >= limit:
                break
        if depth == 1:
            for path in sorted(users or ()):
                known = path in seen
                roots.setdefault(path, set()).update(users[path])
                if known or len(affected) >= limit or (test_prefix and path.startswith(test_prefix)):
                    continue
                seen.add(path)
                next_frontier.add(path)
                affected[path] = Affected(symbol=None, depth=1, roots=roots[path])
        frontier = next_frontier

    if affected:
        _fill_symbols(conn, affected)
    return affected


def _fill_symbols(conn: sqlite3.Connection, affected: dict[str, Affected]) -> None:
    paths = list(affected)
    for start in range(0, len(paths), 400):
        chunk = paths[start : start + 400]
        placeholders = ",".join("?" for _ in chunk)
        rows = conn.execute(
            query._SYMBOL_SELECT + f" WHERE s.path IN ({placeholders})",
            chunk,
        ).fetchall()
        for row in rows:
            hit = query._row_to_hit(row)
            entry = affected.get(hit.path)
            if entry is not None:
                entry.symbol = hit

    for path, entry in list(affected.items()):
        if entry.symbol is None:
            del affected[path]


def _test_datum(path: str) -> str:
    """``/datum/unit_test/foo/proc/Run`` (or ``/var/x``) -> ``/datum/unit_test/foo``."""
    for marker in ("/proc/", "/verb/", "/var/"):
        if marker in path:
            return path.split(marker, 1)[0]
    return path


_CREATING_PROCS = ("New", "Initialize")
# A type path as the first argument of a call (`allocate(/obj/item/foo, ...)`,
# `AddComponent(/datum/component/x)`) or after `new`. A path in a later
# argument is usually a check (`istype(thing, /obj/item)`), not a creation.
_CREATED_LITERAL = re.compile(r"(?:\w\(\s*|\bnew\s+)(/[A-Za-z_][\w/]*)")


def _created_targets(seed_paths: set[str]) -> dict[str, str]:
    """Types whose creation runs a changed ``New``/``Initialize``: type -> that proc.

    A changed var default is deliberately not here: nearly every test creates
    a human, so "creates a type whose var changed" would suggest them all.
    The procs that read the var are seeds, and their tests are found by call.
    """
    targets: dict[str, str] = {}
    for path in sorted(seed_paths):
        if "/proc/" not in path:
            continue
        owner, name = path.rsplit("/proc/", 1)
        if name in _CREATING_PROCS and owner:
            targets.setdefault(owner, path)
    return targets


def _tests_creating(
    conn: sqlite3.Connection,
    ancestors,
    targets: dict[str, str],
    escaped_prefix: str,
) -> list[tuple[str, str, str]]:
    """(test proc, created type, changed proc) for test procs that create a subtype of a target."""
    rows = conn.execute(
        """
        SELECT s.path, symbols_fts.body AS body
        FROM symbols s JOIN symbols_fts ON symbols_fts.rowid = s.id
        WHERE s.kind IN ('proc', 'verb') AND s.path LIKE ? ESCAPE '\\'
        """,
        (f"{escaped_prefix}%",),
    ).fetchall()
    found: list[tuple[str, str, str]] = []
    for row in rows:
        for literal in sorted(set(_CREATED_LITERAL.findall(row["body"] or ""))):
            literal = literal.rstrip("/")
            target = next((t for t in ancestors(literal) if t in targets), None)
            if target is not None:
                found.append((row["path"], literal, targets[target]))
                break
    return found


def suggest_tests(
    conn: sqlite3.Connection,
    affected_paths: "set[str] | dict[str, int]",
    changed_files: list[str],
    test_prefix: str = "/datum/unit_test",
    limit: int = 10,
    removed_paths: set[str] | None = None,
    seed_paths: set[str] | None = None,
    resolver: "_LazyResolver | None" = None,
    changed_paths: set[str] | None = None,
) -> list[TestSuggestion]:
    """Unit tests that call a changed or affected proc, or mention a changed file.

    Suggestions are reported at the test datum level (``/datum/unit_test/foo``)
    rather than the proc that happens to make the call, because that is the
    unit the test runner knows about.

    *seed_paths* are the changed procs themselves (and, for a var change, the
    procs that read the var; *changed_paths*, when given, tells the two apart
    in the reasons). They are not in the affected list — `expand`
    reports only their callers — so without them a test that calls the
    changed proc directly would be missed. *affected_paths* may map each path
    to its depth. A call written against a base proc can dispatch to a changed
    override, so the base paths are matched too, as `expand` does — except
    when the call's receiver is typed and that type cannot hold the override
    (``baton.attack_self()`` does not reach a bible's ``attack_self``). A
    test proc that is itself a seed (changed, or reading a changed var) is
    suggested directly.

    Tests are ranked by how close the proc they call is to the change: a
    direct call of a changed proc first, then depth 1, 2, …; a call that only
    may dispatch to the target sorts after an exact one at the same depth,
    and a creation after both. File mentions come last.

    *removed_paths* are symbols the diff deleted. Their call edges are already
    unresolved, so they are matched by raw name instead of by resolved path.
    """
    # test datum -> (rank, reason)
    best: dict[str, tuple[tuple[int, int, int], str]] = {}

    def add(path: str, rank: tuple[int, int, int], reason: str) -> None:
        test_path = _test_datum(path)
        current = best.get(test_path)
        if current is None or rank < current[0]:
            best[test_path] = (rank, reason)

    # A seed type is not matched by call: its var change already seeded the
    # procs that read it, and a header-only edit has nothing for a test to run.
    depths: dict[str, int] = {
        path: 0 for path in seed_paths or () if "/proc/" in path or "/verb/" in path
    }
    if isinstance(affected_paths, dict):
        for path, depth in affected_paths.items():
            depths.setdefault(path, depth)
    else:
        for path in affected_paths:
            depths.setdefault(path, 1)

    lazy = resolver or _LazyResolver(conn)
    parents = store.parent_map(conn)
    ancestor_cache: dict[str, list[str]] = {}

    def ancestors(type_path: str) -> list[str]:
        """*type_path* and its ancestors, nearest first."""
        if type_path not in ancestor_cache:
            ancestor_cache[type_path] = store.walk_ancestors(type_path, parents)
        return ancestor_cache[type_path]

    def may_dispatch(raw: str, caller: str, line: int, target: str) -> bool:
        if "." not in raw:
            return True
        receiver_type = lazy.get()._infer_receiver(raw.rsplit(".", 1)[0], caller, line)
        if not receiver_type:
            return True
        owner = _owner_of(target)
        return receiver_type in ancestors(owner) or owner in ancestors(receiver_type)

    # Targets by proc name, for the calls that name a base proc: a call of
    # `/obj/item/proc/attack_self` may dispatch to any target override on a
    # subtype of `/obj/item` (what `query.dispatch_base_paths` finds, turned
    # around so the few test calls are walked instead of every target).
    by_name: dict[str, list[tuple[int, str, str]]] = {}
    for path, depth in depths.items():
        for marker in ("/proc/", "/verb/"):
            if marker in path:
                owner, name = path.rsplit(marker, 1)
                by_name.setdefault(name.lower(), []).append((depth, path, owner or "/"))
                break

    def seed_word(path: str) -> str:
        if changed_paths is None or path in changed_paths:
            return f"changed {path}"
        return f"{path}, which reads a changed var"

    for path in sorted(seed_paths or ()):
        if path.startswith(test_prefix) and "/proc/" in path:
            if changed_paths is None or path in changed_paths:
                add(path, (0, 0, 0), "is changed by this diff")
            else:
                add(path, (0, 0, 0), "reads a changed var")

    escaped_prefix = _escape_like(test_prefix)
    rows = conn.execute(
        """
        SELECT cs.path AS path, c.callee_path AS callee, c.callee_raw AS raw, c.line AS line
        FROM calls c JOIN symbols cs ON cs.id = c.caller_symbol_id
        WHERE c.callee_path IS NOT NULL AND cs.path LIKE ? ESCAPE '\\'
        ORDER BY c.id
        """,
        (f"{escaped_prefix}%",),
    ).fetchall()
    for row in rows:
        callee = row["callee"]
        options: list[tuple[int, int, str]] = []
        if callee in depths:
            options.append((depths[callee], 0, callee))
        for marker in ("/proc/", "/verb/"):
            if marker in callee:
                base_owner, name = callee.rsplit(marker, 1)
                if not base_owner:
                    break  # a global proc is not inherited by any type
                for depth, target, owner in by_name.get(name.lower(), ()):
                    if target != callee and base_owner in ancestors(owner)[1:]:
                        options.append((depth, 1, target))
                break
        options.sort()
        reached = next(
            (
                option
                for option in options
                if not option[1] or may_dispatch(row["raw"], row["path"], row["line"], option[2])
            ),
            None,
        )
        if reached is None:
            continue
        depth, dispatch, target = reached
        if depth == 0:
            what = f"calls {seed_word(target)}"
        else:
            what = f"calls affected {target} (depth {depth})"
        if dispatch:
            what += f" via {callee}"
        add(row["path"], (depth, dispatch, 0), what)

    created = _created_targets(seed_paths or set())
    if created:
        for path, literal, proc in _tests_creating(conn, ancestors, created, escaped_prefix):
            add(path, (0, 2, 0), f"creates {literal}, which runs {seed_word(proc)}")

    removed_rank = (0, 0, 0)
    for removed in sorted(removed_paths or ()):
        rows, _complete = _calls_of_removed(conn, removed, test_prefix)
        for row in rows:
            add(row["caller_path"], removed_rank, f"calls {removed}, which this diff removes")

    mention_rank = (1 << 30, 0, 0)
    for file_path in changed_files:
        stem = Path(file_path).stem
        if len(stem) < 4:
            continue
        # FTS splits on underscores, so search the words rather than the stem.
        for hit, _snippet in query.search_text(conn, stem.replace("_", " "), limit=30):
            if not hit.path.startswith(test_prefix):
                continue
            add(hit.path, mention_rank, f"mentions {stem}")

    ordered = sorted(best.items(), key=lambda item: (item[1][0], item[0]))
    return [
        TestSuggestion(path=path, reason=reason) for path, (_rank, reason) in ordered[:limit]
    ]


# How far the analysis looks past a report limit, so it can say how much the
# limit left out. Past these the count itself stops and is marked inexact.
AFFECTED_SCAN_LIMIT = 5000
TEST_SCAN_LIMIT = 200
REMOVED_LIMIT = 200


def _cut_affected(affected: dict[str, Affected], limit: int) -> dict[str, Affected]:
    """The first *limit* affected symbols in report order (depth, then path)."""
    ordered = sorted(
        affected.items(),
        key=lambda item: (item[1].depth, item[1].symbol.path if item[1].symbol else item[0]),
    )
    return dict(ordered[: max(limit, 0)])


def analyze_diff(
    conn: sqlite3.Connection,
    root: Path,
    diffs: list[FileDiff],
    *,
    base_rev: str | None = None,
    depth: int = 3,
    limit: int = 400,
    include_vars: bool = False,
    test_prefix: str = "/datum/unit_test",
    include_synthetic: bool = True,
    test_limit: int = 10,
) -> CIReport:
    """Run the full change-impact pipeline over parsed `.dm` diffs.

    Every list a limit can cut is counted past the limit (up to a scan
    ceiling) and recorded in ``report.limits``, with a note, so a short report
    never looks complete.
    """
    if not diffs:
        return CIReport(base_rev=base_rev)

    stale = stale_files(conn, root, diffs)

    old_sources = None
    if base_rev:
        if not git_has_rev(root, base_rev):
            raise ValueError(f"unknown git revision: {base_rev}")
        old_sources = read_old_sources(root, diffs, base_rev)

    notes: list[str] = []
    report = find_mistakes(conn, root, diffs, old_sources)
    limits = {
        "affected": Limit(limit=limit),
        "tests": Limit(limit=test_limit),
        "removed": report.limits["removed"],
        "seeds": Limit(limit=MEMBER_LIMIT),
    }

    changed = changed_symbols(conn, diffs, include_vars=include_vars)
    removed = report.removed

    unmapped = unmapped_changes(conn, root, diffs, set(stale), old_sources)
    users, user_vars = find_users(conn, root, unmapped, notes, limits["seeds"])
    changed_vars = type_var_names(conn, diffs)
    for owner, names in user_vars.items():
        # An empty set means "names unknown" and already covers every proc.
        if changed_vars.get(owner) != set():
            changed_vars.setdefault(owner, set()).update(names)

    scan_limit = max(limit, AFFECTED_SCAN_LIMIT)
    # The walk runs even at `--depth 0`: with no expansion it still finds the
    # seeds (a var change seeds its readers), which is what tests are matched
    # against first.
    seeds: set[str] = set()
    resolver = _LazyResolver(conn)
    affected = expand(
        conn,
        changed,
        max_depth=max(depth, 0),
        limit=scan_limit,
        test_prefix=test_prefix,
        include_synthetic=include_synthetic,
        var_changed_types=changed_vars,
        notes=notes,
        seed_limit=limits["seeds"],
        seeded=seeds,
        resolver=resolver,
        users=users,
    )
    # `expand` stops adding at the scan limit, so the count is a lower bound.
    affected_exact = len(affected) < scan_limit
    # A call site of a deleted symbol is broken now, not downstream: it belongs
    # at depth 1 no matter how deep the walk goes. `--depth 0` still means "no
    # expansion", so the removed table stays the only report of them.
    if depth > 0:
        for path, entry in removed_impact(
            conn, removed, test_prefix=test_prefix
        ).items():
            existing = affected.get(path)
            if existing is None:
                affected[path] = entry
            else:
                existing.roots |= entry.roots
                existing.depth = min(existing.depth, entry.depth)

    # Tests are looked up from everything found, not only the part that is
    # shown, so a cut affected list does not also hide the tests to run.
    tests = suggest_tests(
        conn,
        {path: entry.depth for path, entry in affected.items()},
        [item.path for item in diffs],
        test_prefix=test_prefix,
        limit=max(test_limit, TEST_SCAN_LIMIT),
        removed_paths={symbol.path for symbol in removed},
        seed_paths=seeds,
        resolver=resolver,
        changed_paths={hit.path for hit in changed},
    )
    limits["tests"].add(
        min(len(tests), test_limit),
        len(tests),
        exact=len(tests) < max(test_limit, TEST_SCAN_LIMIT),
    )
    tests = tests[: max(test_limit, 0)]

    shown = _cut_affected(affected, limit)
    limits["affected"].add(len(shown), len(affected), exact=affected_exact)

    for name, item in limits.items():
        if not item.truncated:
            continue
        total = f"{item.total:,}" if item.total_exact else f"at least {item.total:,}"
        if name == "affected":
            notes.append(
                f"affected downstream: showing {item.shown:,} of {total} "
                "(raise --limit to see more)"
            )
        elif name == "tests":
            notes.append(f"suggested tests: showing {item.shown:,} of {total}")
        elif name == "removed":
            notes.append(
                f"removed symbols: showing {item.shown:,} of {total} "
                f"(limit {REMOVED_LIMIT:,})"
            )
        # Seed cuts are noted per type by `expand`.
    for symbol in removed:
        if symbol.callers_total > len(symbol.callers) or not symbol.callers_total_exact:
            more = "" if symbol.callers_total_exact else "at least "
            notes.append(
                f"{symbol.path}: showing {len(symbol.callers):,} of "
                f"{more}{symbol.callers_total:,} call sites"
            )

    return replace(
        report,
        base_rev=base_rev,
        stale_files=stale,
        changed=changed,
        unmapped=unmapped,
        affected=shown,
        tests=tests,
        notes=notes,
        limits=limits,
    )
