"""What `ci` reports: one class for each list, and `CIReport` with all of them."""

from __future__ import annotations

from dataclasses import dataclass, field

from .. import query
from ..findings import Finding
from .diff import FileDiff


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
    # The mistakes in the change, and those it leaves behind in other code.
    findings: list[Finding] = field(default_factory=list)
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
            "findings": [item.to_dict() for item in self.findings],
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
