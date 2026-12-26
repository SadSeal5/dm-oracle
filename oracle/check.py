"""One check for any DM codebase: `oracle check`, and the GitHub Action in `action.yml`.

It has two modes. "interaction" looks at the places where a change meets the rest of the
code: a new call that does not fit an old proc, an old call left behind by a changed or
removed proc, a proc that replaces one that was there. "all" lists every mistake
in the whole code, those of the change first.
"""

from __future__ import annotations

import sqlite3
import subprocess
from dataclasses import dataclass, field, replace
from pathlib import Path

from . import ci, store
from .config import RepoPaths
from .findings import EXTRA, OLD_PARAMETERS, REMOVED, Finding, findings_of, grouped
from .flow import never_run
from .indexer import run_index
from .misplaced import CHECKED
from .parser import MACRO_BODY_FLAG, parse_source
from .resolve import MacroProcs
from .signatures import Checker

INTERACTION, ALL = "interaction", "all"
MODES = (INTERACTION, ALL)

Groups = list[tuple[Finding, list[Finding]]]


@dataclass
class Checked:
    """The findings of one run. Each list holds a finding with the others that say the same."""

    mode: str
    # Changed `.dm` files.
    files: int = 0
    change: Groups = field(default_factory=list)
    harmless: Groups = field(default_factory=list)
    old: Groups = field(default_factory=list)
    old_harmless: Groups = field(default_factory=list)
    # Mistakes of the change that "interaction" leaves out, since no other code has a part in them.
    inside: int = 0
    notes: list[str] = field(default_factory=list)

    @property
    def headline(self) -> str:
        count = len(self.change)
        if not self.files:
            return "no changed .dm files"
        what = "mistake" if count == 1 else "mistakes"
        where = "in this change" if self.mode == ALL else "where this change meets the rest of the code"
        return f"{count:,} possible {what} {where}" if count else f"nothing found {where}"

    def to_dict(self) -> dict:
        lists = {name: getattr(self, name) for name in ("change", "harmless", "old", "old_harmless")}
        return {
            "mode": self.mode,
            "changed_files": self.files,
            **{name: [as_row(item, others) for item, others in groups] for name, groups in lists.items()},
            "inside_new_code": self.inside,
            "notes": self.notes,
        }


def as_row(item: Finding, others: list[Finding]) -> dict:
    return {
        "kind": item.kind,
        "file": item.file,
        "line": item.line,
        "subject": item.subject,
        "problem": item.problem,
        "also_at": [f"{other.file}:{other.line}" for other in others],
    }


def _git(root: Path, *args: str) -> str | None:
    result = subprocess.run(
        ["git", "-C", str(root), *args], capture_output=True, text=True, encoding="utf-8", errors="replace"
    )
    return result.stdout.strip("\n") if result.returncode == 0 else None


def find_changes(root: Path, base: str) -> tuple[str, list[ci.FileDiff]]:
    """The commit the work in *root* started from, and what is different since.

    When *base* is a branch that went on in the meantime, its newer commits are not part of
    the change. A new file counts before it is added to git.
    """
    if not ci.git_has_rev(root, base):
        raise ValueError(f"unknown git revision: {base}")
    if _git(root, "rev-parse", "--show-prefix"):
        raise ValueError(f"not the top folder of its git repository: {root}")
    # A shallow clone can lack the common commit. The base itself is the best answer then.
    start = _git(root, "merge-base", "--end-of-options", base, "HEAD") or base
    diffs = ci.parse_unified_diff(ci.git_diff(root, base=start))
    for path in (_git(root, "ls-files", "-z", "--others", "--exclude-standard", "--", "*.dm") or "").split("\0"):
        if path:
            count = len((root / path).read_bytes().splitlines())
            diffs.append(ci.FileDiff(path, added=True, hunks=[ci.Hunk(0, 0, 1, count)]))
    return start, diffs


class _Before:
    """Tells what was in the code before the change from what the change brought."""

    def __init__(
        self, conn: sqlite3.Connection, root: Path, diffs: list[ci.FileDiff], start: str, texts: dict[str, str]
    ) -> None:
        self.conn = conn
        self.root = root
        self.start = start
        self.changed = {item.path: item for item in diffs}
        # The old text of the files that lost lines. The others are read when needed.
        self.texts = dict(texts)
        self._symbols: dict[str, set[str]] = {}

    def had(self, path: str) -> bool:
        """Whether the symbol *path* is older than the change, wherever it stood."""
        files = [
            row["path"]
            for row in self.conn.execute(
                "SELECT DISTINCT f.path FROM symbols s JOIN files f ON f.id = s.file_id WHERE s.path = ?", (path,)
            )
        ]
        if not files or any(file not in self.changed for file in files):
            return True
        for file in files:
            if file not in self.texts and not self.changed[file].added:
                self.texts[file] = ci.git_show(self.root, self.start, self.changed[file].old_path or file) or ""
        name = path.rpartition("/")[2]
        return any(name in text and path in self._declared(file, text) for file, text in self.texts.items())

    def _declared(self, file: str, text: str) -> set[str]:
        if file not in self._symbols:
            parsed = parse_source(text.encode("utf-8"), file, ci._index_defines(self.conn))
            macros = any(symbol.flags == MACRO_BODY_FLAG for symbol in parsed.symbols)
            symbols = ci._materialized(parsed, MacroProcs.from_index(self.conn) if macros else None)
            self._symbols[file] = {symbol.path for symbol in symbols}
        return self._symbols[file]


def interactions(report: ci.CIReport, before: _Before) -> ci.CIReport:
    """*report* without the mistakes that new code makes all by itself.

    What is left behind by a changed or removed proc is always between new and old code. For
    the rest it depends on the other side: the callee, the parent or the replaced proc.
    A misplaced parenthesis and a line that cannot do what it says have no other side.
    """
    return replace(
        report,
        misfits=[item for item in report.misfits if item.callee not in CHECKED and before.had(item.callee)],
        replaced=[item for item in report.replaced if before.had(item.path)],
        misread=[item for item in report.misread if before.had(item.base)],
        slips=[],
    )


def _split(conn: sqlite3.Connection, root: Path, found: list[Finding], written: bool) -> tuple[Groups, Groups]:
    """The likely mistakes, and those that are often harmless: arguments too many, and code that never runs.

    What the change itself has *written* counts though nothing uses it yet: it is there to be used.
    """
    likely = [item for item in found if item.kind != EXTRA]
    unused = {(item.file, item.line) for item in likely if not written or item.kind in (OLD_PARAMETERS, REMOVED)}
    idle = never_run(Checker(conn, root, {}, {}), unused) if unused else set()
    likely = [item for item in likely if (item.file, item.line) not in idle]
    kept = set(likely)
    return grouped(likely), grouped([item for item in found if item not in kept])


def _is_cut(report: ci.CIReport) -> bool:
    return report.limits["removed"].truncated or any(
        symbol.callers_total > len(symbol.callers) and any(edge.callee_path is None for edge in symbol.callers)
        for symbol in report.removed
    )


def run(paths: RepoPaths, mode: str = INTERACTION, base: str = "HEAD", quiet: bool = True) -> Checked:
    """Index the code in *paths* and check what changed since *base*, or everything."""
    root = paths.root
    if mode == ALL and _git(root, "rev-parse", "HEAD") is None:
        # Without git there is no change to tell apart, but still code to check.
        start, diffs = "", []
    else:
        start, diffs = find_changes(root, base)
    result = Checked(mode, files=len(diffs))
    if mode == INTERACTION and not diffs:
        return result

    index = run_index(paths, quiet=quiet)
    if index.files_failed:
        result.notes.append(f"{index.files_failed:,} file(s) could not be read and were left out.")
    conn = store.connect(paths.db_path)
    try:
        store.begin_read(conn)
        found: list[Finding] = []
        if diffs:
            old_sources = ci.read_old_sources(root, diffs, start)
            report = ci.find_mistakes(conn, root, diffs, old_sources)
            found = findings_of(report)
            if mode == INTERACTION:
                every, found = found, findings_of(interactions(report, _Before(conn, root, diffs, start, old_sources)))
                between = set(found)
                result.inside = len(grouped([item for item in every if item not in between and item.kind != EXTRA]))
            if _is_cut(report):
                result.notes.append("The change removes so much that not every call left behind is listed.")
        result.change, result.harmless = _split(conn, root, found, written=True)
        if mode == ALL:
            # The change can put the same mistake in other words, such as "still fits the old parameters".
            known = {(item.file, item.line, item.subject) for item in found}
            rest = [
                item for item in findings_of(ci.audit(conn, root)) if (item.file, item.line, item.subject) not in known
            ]
            result.old, result.old_harmless = _split(conn, root, rest, written=False)
    finally:
        conn.close()
    if result.inside:
        one = result.inside == 1
        result.notes.append(
            f"{result.inside:,} more possible mistake{' is' if one else 's are'} inside the new code itself. "
            f"The mode `all` lists {'it' if one else 'them'}."
        )
    return result
