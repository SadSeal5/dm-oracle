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

import sqlite3
from dataclasses import replace
from pathlib import Path

from .changed import changed_symbols, stale_files, type_var_changes, type_var_names, unmapped_changes
from .diff import FileDiff, Hunk, git_diff, git_has_rev, git_show, parse_unified_diff, read_old_sources
from .impact import MEMBER_LIMIT, expand, find_users, removed_impact
from .mistakes import REMOVED_LIMIT, find_mistakes
from .readers import LazyResolver, var_seed_procs
from .removed import materialized, removed_symbols
from .report import Affected, CIReport, Limit, RemovedSymbol, Unmapped
from .suggest import suggest_tests

__all__ = [
    "CIReport", "FileDiff", "Hunk", "LazyResolver", "Limit", "Unmapped",
    "analyze_diff", "changed_symbols", "expand", "find_mistakes", "find_users", "git_diff", "git_has_rev", "git_show",
    "materialized", "parse_unified_diff", "read_old_sources", "removed_impact", "removed_symbols", "stale_files",
    "suggest_tests", "type_var_changes", "type_var_names", "unmapped_changes", "var_seed_procs",
]

# How far the analysis looks past a report limit, so it can say how much the
# limit left out. Past these the count itself stops and is marked inexact.
AFFECTED_SCAN_LIMIT = 5000
TEST_SCAN_LIMIT = 200


def _cut_affected(affected: dict[str, Affected], limit: int) -> dict[str, Affected]:
    """The first *limit* affected symbols in report order (depth, then path)."""
    ordered = sorted(
        affected.items(),
        key=lambda item: (item[1].depth, item[1].symbol.path if item[1].symbol else item[0]),
    )
    return dict(ordered[: max(limit, 0)])


def _limit_notes(limits: dict[str, Limit], removed: list[RemovedSymbol]) -> list[str]:
    """One sentence for each list that a limit cut."""
    notes = []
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
    return notes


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
    resolver = LazyResolver(conn)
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

    notes += _limit_notes(limits, removed)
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
