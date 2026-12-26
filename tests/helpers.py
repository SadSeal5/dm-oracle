"""What many test files need: DM files on disk, an index of them, git commits and `ci` reports."""

from __future__ import annotations

import sqlite3
import subprocess
from pathlib import Path

from oracle import ci, store
from oracle.config import RepoPaths
from oracle.findings import EXTRA, MISORDERED, MISPLACED, MISSING, OLD_PARAMETERS
from oracle.indexer import run_index

# The macros that the checks know from the game's code.
MACROS = """\
#define PROC_REF(X) (nameof(.proc/##X))
#define CALLBACK new /datum/callback
#define AddComponent(arguments...) _AddComponent(list(##arguments))
#define AddElement(arguments...) _AddElement(list(##arguments))
"""


def write(root: Path, name: str, text: str) -> Path:
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def build_index(root: Path, files: dict[str, str] | None = None, **options) -> RepoPaths:
    """Write *files* below *root* and index everything there."""
    for name, text in (files or {}).items():
        write(root, name, text)
    paths = RepoPaths.discover(root)
    run_index(paths, quiet=True, **options)
    return paths


def rows(paths: RepoPaths, sql: str, params: tuple = ()) -> list[tuple]:
    conn = store.connect(paths.db_path)
    try:
        return [tuple(row) for row in conn.execute(sql, params)]
    finally:
        conn.close()


def resolution(paths: RepoPaths, raw: str) -> list[tuple[str | None, str]]:
    """Where the calls written as *raw* lead, and how that was found."""
    return rows(paths, "SELECT callee_path, resolution FROM calls WHERE callee_raw = ?", (raw,))


def git(root: Path, *args: str) -> str:
    identity = ("-c", "user.name=t", "-c", "user.email=t@example.com")
    return subprocess.run(["git", "-C", str(root), *identity, *args], check=True, capture_output=True, text=True).stdout


def commit(root: Path, files: dict[str, str]) -> str:
    """Write *files*, commit everything and return the commit."""
    for name, text in files.items():
        write(root, name, text)
    git(root, "add", "-A")
    git(root, "commit", "-qm", "x")
    return git(root, "rev-parse", "HEAD").strip()


def ci_report(
    root: Path, old: dict[str, str], new: dict[str, str], base_rev: str | None = "HEAD", **options
) -> ci.CIReport:
    """What `ci` says about changing the committed files *old* to *new*."""
    git(root, "init", "-q")
    commit(root, {"helpers.dm": MACROS, ".gitignore": ".oracle\n", **old})
    paths = build_index(root, new)
    conn = store.connect(paths.db_path)
    try:
        return ci.analyze_diff(conn, root, ci.parse_unified_diff(ci.git_diff(root)), base_rev=base_rev, **options)
    finally:
        conn.close()


def left_behind(report: ci.CIReport, overrides: bool) -> list[tuple[str | None, int, tuple[str, ...]]]:
    """The overrides, or the calls, that still fit a proc's old parameters."""
    return [
        (item.proc, item.line, tuple(item.problem.split("; ")))
        for item in report.findings
        if item.kind == OLD_PARAMETERS and (" reads " in f" {item.problem}") == overrides
    ]


def old_calls(report: ci.CIReport) -> list[tuple[str | None, int, tuple[str, ...]]]:
    return left_behind(report, overrides=False)


def misfits(report: ci.CIReport) -> list[tuple[str, str | None, int, tuple[str, ...]]]:
    """The calls whose arguments do not fit, by line."""
    found = [item for item in report.findings if item.kind in (EXTRA, MISSING, MISPLACED, MISORDERED)]
    return [
        (item.subject, item.proc, item.line, tuple(item.problem.split("; ")))
        for item in sorted(found, key=lambda item: item.line)
    ]


def add_symbol(
    conn: sqlite3.Connection,
    file_id: int,
    kind: str,
    path: str,
    name: str | None = None,
    parent: str | None = None,
    signature: str | None = None,
    start_line: int = 1,
    end_line: int = 1,
) -> int:
    rows = [
        store.SymbolRow(
            file_id=file_id,
            kind=kind,
            path=path,
            name=name or path.rsplit("/", 1)[-1],
            parent=parent,
            signature=signature,
            start_line=start_line,
            end_line=end_line,
            start_byte=0,
            end_byte=0,
        )
    ]
    return store.insert_symbols(conn, rows)[0]


def add_call(
    conn: sqlite3.Connection,
    file_id: int,
    caller_id: int | None,
    raw: str,
    line: int = 1,
) -> None:
    store.insert_calls(
        conn,
        [
            store.CallRow(
                caller_symbol_id=caller_id,
                file_id=file_id,
                callee_raw=raw,
                callee_path=None,
                resolution="unresolved",
                kind="call",
                line=line,
                col=1,
            )
        ],
    )
