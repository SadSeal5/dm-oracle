"""Cross-repo comparison for multi-fork workspaces.

DreamMaker paths are repo-global identifiers: ``/obj/item/proc/attack_self``
exists in every fork, and a dozen forks may each define their own version. That
makes a single merged index a bad idea — every symbol would become ambiguous
and every query would need a repo prefix.

So each fork keeps its own database (``<repo>/.oracle/oracle.db``) and this
module compares two of them: which symbols exist on one side only, which ones
diverged, and which ones moved to another path.
"""

from __future__ import annotations

import hashlib
import sqlite3
from dataclasses import dataclass, field


DEFAULT_KINDS = ("proc", "type")


@dataclass(frozen=True)
class SymbolRecord:
    path: str
    kind: str
    signature: str | None
    body_hash: str | None
    file: str
    start_line: int
    end_line: int
    # How many declarations share this path. A proc can be declared more than
    # once (one per `#if` branch, or in several files); the record then covers
    # all of them, not one arbitrary declaration.
    declarations: int = 1


@dataclass(frozen=True)
class Rename:
    """The same body under a new path — a rename, not a missing symbol."""

    left: SymbolRecord
    right: SymbolRecord


@dataclass
class DiffReport:
    left_name: str
    right_name: str
    only_left: list[SymbolRecord] = field(default_factory=list)
    only_right: list[SymbolRecord] = field(default_factory=list)
    changed: list[tuple[SymbolRecord, SymbolRecord]] = field(default_factory=list)
    renamed: list[Rename] = field(default_factory=list)
    counts: dict[str, dict[str, int]] = field(default_factory=dict)

    @property
    def shared(self) -> int:
        return sum(row["shared"] for row in self.counts.values())


def load_records(conn: sqlite3.Connection, kinds: tuple[str, ...] = DEFAULT_KINDS) -> dict[str, SymbolRecord]:
    """Map canonical path → record, for the requested kinds.

    A path with one declaration keeps that declaration's signature and body
    hash. A path with several (see ``SymbolRecord.declarations``) gets a body
    hash over all of them and a signature set, so two forks that differ in any
    declaration compare as different, and the comparison does not depend on
    which row happened to be first.
    """
    placeholders = ",".join("?" for _ in kinds)
    rows = conn.execute(
        f"""
        SELECT s.path, s.kind, s.signature, s.body_hash,
               s.start_line, s.end_line, f.path AS file
        FROM symbols s JOIN files f ON f.id = s.file_id
        WHERE s.kind IN ({placeholders})
        ORDER BY s.path, s.id
        """,
        list(kinds),
    )
    grouped: dict[str, list] = {}
    for row in rows:
        grouped.setdefault(row["path"], []).append(row)
    records: dict[str, SymbolRecord] = {}
    for path, group in grouped.items():
        first = group[0]
        if len(group) == 1:
            signature, body_hash = first["signature"], first["body_hash"]
        else:
            signatures = sorted({row["signature"] or "" for row in group})
            body_hashes = sorted(row["body_hash"] or "" for row in group)
            signature = " | ".join(signatures)
            body_hash = hashlib.sha1("\n".join(body_hashes).encode("utf-8")).hexdigest()
        records[path] = SymbolRecord(
            path=path,
            kind=first["kind"],
            signature=signature,
            body_hash=body_hash,
            file=first["file"],
            start_line=int(first["start_line"]),
            end_line=int(first["end_line"]),
            declarations=len(group),
        )
    return records


def _empty_counts() -> dict[str, int]:
    return {
        "left": 0,
        "right": 0,
        "shared": 0,
        "only_left": 0,
        "only_right": 0,
        "changed": 0,
        "renamed": 0,
    }


# A rename keeps the body and changes the name, so the signature cannot be the
# key. A body of at least three lines keeps trivial `return` procs from pairing
# with each other; a unique match on both sides does the rest.
_RENAME_MIN_SPAN = 2


def _rename_key(record: SymbolRecord) -> tuple[str, str] | None:
    if not record.body_hash:
        return None
    if record.end_line - record.start_line < _RENAME_MIN_SPAN:
        return None
    return record.kind, record.body_hash


def _detect_renames(report: DiffReport, counts: dict[str, dict[str, int]]) -> None:
    """Move same-body pairs out of ``only_left``/``only_right`` into ``renamed``."""
    left: dict[tuple[str, str], list[SymbolRecord]] = {}
    for record in report.only_left:
        key = _rename_key(record)
        if key is not None:
            left.setdefault(key, []).append(record)
    right: dict[tuple[str, str], list[SymbolRecord]] = {}
    for record in report.only_right:
        key = _rename_key(record)
        if key is not None:
            right.setdefault(key, []).append(record)

    paired_left: set[str] = set()
    paired_right: set[str] = set()
    for key, left_records in left.items():
        right_records = right.get(key)
        # Two candidates on either side means the body is not distinctive
        # enough to claim a rename.
        if not right_records or len(left_records) != 1 or len(right_records) != 1:
            continue
        pair = Rename(left=left_records[0], right=right_records[0])
        report.renamed.append(pair)
        paired_left.add(pair.left.path)
        paired_right.add(pair.right.path)
        row = counts.setdefault(pair.left.kind, _empty_counts())
        row["renamed"] += 1
        row["only_left"] -= 1
        row["only_right"] -= 1

    if not report.renamed:
        return
    report.only_left = [record for record in report.only_left if record.path not in paired_left]
    report.only_right = [record for record in report.only_right if record.path not in paired_right]
    report.renamed.sort(key=lambda pair: pair.left.path)


def diff(
    left_conn: sqlite3.Connection,
    right_conn: sqlite3.Connection,
    left_name: str,
    right_name: str,
    kinds: tuple[str, ...] = DEFAULT_KINDS,
) -> DiffReport:
    """Compare two indexes by canonical path.

    ``only_right`` lists the symbols that exist in the other fork but not here.
    ``changed`` means both sides define the path, but the body hash or the
    signature differs. ``renamed`` pairs a path that only exists on one side
    with a path that only exists on the other when the body is identical, so a
    moved proc is not reported as missing on both sides.
    """
    left = load_records(left_conn, kinds)
    right = load_records(right_conn, kinds)
    report = DiffReport(left_name=left_name, right_name=right_name)

    counts = {kind: _empty_counts() for kind in kinds}
    for record in left.values():
        counts.setdefault(record.kind, _empty_counts())["left"] += 1
    for record in right.values():
        counts.setdefault(record.kind, _empty_counts())["right"] += 1

    for path, record in left.items():
        other = right.get(path)
        if other is None:
            report.only_left.append(record)
            counts[record.kind]["only_left"] += 1
            continue
        counts[record.kind]["shared"] += 1
        if record.body_hash != other.body_hash or record.signature != other.signature:
            report.changed.append((record, other))
            counts[record.kind]["changed"] += 1

    for path, record in right.items():
        if path not in left:
            report.only_right.append(record)
            counts[record.kind]["only_right"] += 1

    report.only_left.sort(key=lambda record: record.path)
    report.only_right.sort(key=lambda record: record.path)
    report.changed.sort(key=lambda pair: pair[0].path)
    _detect_renames(report, counts)
    report.counts = counts
    return report
