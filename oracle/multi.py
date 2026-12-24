"""Cross-repo comparison for multi-fork workspaces.

DreamMaker paths are repo-global identifiers: ``/obj/item/proc/attack_self``
exists in every fork, and a dozen forks may each define their own version. That
makes a single merged index a bad idea — every symbol would become ambiguous
and every query would need a repo prefix.

So each fork keeps its own database (``<repo>/.oracle/oracle.db``) and this
module compares two of them. That is what porting between forks actually needs:
which procs exist only upstream, which ones diverged, and where a ported proc
would be called from in the target tree.
"""

from __future__ import annotations

import hashlib
import sqlite3
from dataclasses import dataclass, field
from pathlib import Path

from . import port_chain, port_deps, port_files, query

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
    """The same body under a new path — a rename, not a port candidate."""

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


def record_dict(record: SymbolRecord) -> dict:
    return {
        "path": record.path,
        "kind": record.kind,
        "signature": record.signature,
        "file": record.file,
        "line": record.start_line,
    }


def _callee_dict(callee: port_deps.ChangedCallee) -> dict:
    return {
        "callee": callee.path,
        "target": callee.target,
        "source_params": list(callee.source_params),
        "target_params": list(callee.target_params),
        "problems": list(callee.problems),
    }


def _file_dict(file: port_files.MissingFile) -> dict:
    return {"path": file.path, "here": file.here, "identical": file.identical}


def _window_dict(window: port_files.Window) -> dict:
    return {"name": window.name, "file": window.file, "differs": window.differs}


def _chain_dict(chain: port_chain.Chain, target_files: set[str]) -> dict:
    return {
        "files": [
            {
                "file": file,
                "in_target": file in target_files,
                "pieces": [
                    {
                        "name": piece.name,
                        "kind": piece.kind,
                        "line": piece.line,
                        "needed_by": piece.needed_by,
                        "depth": piece.depth,
                        "also_in": list(piece.also_in),
                    }
                    for piece in pieces
                ],
            }
            for file, pieces in chain.by_file()
        ],
        "renamed": [
            {"name": item.name, "target": item.here, "needed_by": item.needed_by} for item in chain.renamed
        ],
        "missing_files": [_file_dict(file) for file in chain.files],
        "tgui_windows": [_window_dict(window) for window in chain.windows],
        "not_followed": chain.not_followed,
    }


@dataclass
class PortReport:
    symbol: str
    source_name: str
    target_name: str
    status: str
    source: SymbolRecord | None = None
    target: SymbolRecord | None = None
    renamed_to: SymbolRecord | None = None
    source_code: str = ""
    target_code: str = ""
    signature_changed: bool = False
    body_changed: bool = False
    owner: str | None = None
    owner_missing: bool = False
    target_callers: list[query.CallEdge] = field(default_factory=list)
    source_callees: list[query.CallEdge] = field(default_factory=list)
    # Procs, verbs and registered handlers the source symbol uses and the target
    # has no answer for. Porting the symbol alone leaves these references
    # dangling. For a type, those of all its members.
    missing_callees: list[str] = field(default_factory=list)
    # (source path, target path) of callees the target does not define there but
    # answers from elsewhere, usually a parent type. The call compiles, and it
    # may run different code than upstream.
    substituted_callees: list[tuple[str, str]] = field(default_factory=list)
    # Callees that exist here but read the ported call's arguments differently.
    changed_callees: list[port_deps.ChangedCallee] = field(default_factory=list)
    # Callees that take the call as it is, but may read a value of it differently.
    suspect_callees: list[port_deps.ChangedCallee] = field(default_factory=list)
    # Ported overrides whose parent proc has other parameters here.
    changed_parents: list[port_deps.ChangedParent] = field(default_factory=list)
    # Signals the source symbol uses that the target does not define or never sends.
    missing_signals: list[port_deps.MissingSignal] = field(default_factory=list)
    # Macros, types and vars it uses that the target does not have either.
    missing_defines: list[port_deps.MissingDefine] = field(default_factory=list)
    missing_types: list[str] = field(default_factory=list)
    missing_vars: list[str] = field(default_factory=list)
    # Files it names that the target lacks, and tgui windows to bring along.
    missing_files: list[port_files.MissingFile] = field(default_factory=list)
    tgui_windows: list[port_files.Window] = field(default_factory=list)
    # The missing pieces, what those need in turn, and so on. Only on request.
    chain: port_chain.Chain | None = None
    # Source files of the chain that the target has under the same path.
    chain_target_files: set[str] = field(default_factory=set)
    source_members: int = 0
    target_members: int = 0

    def to_dict(self, include_source: bool = True) -> dict:
        out = {
            "symbol": self.symbol,
            "status": self.status,
            "source": record_dict(self.source) if self.source else None,
            "target": record_dict(self.target) if self.target else None,
            "renamed_to": record_dict(self.renamed_to) if self.renamed_to else None,
            "signature_changed": self.signature_changed,
            "body_changed": self.body_changed,
            "owner": self.owner,
            "owner_missing": self.owner_missing,
            "source_members": self.source_members,
            "target_members": self.target_members,
            "target_callers": [
                {
                    "caller": edge.caller_path,
                    "file": edge.caller_file,
                    "line": edge.caller_line,
                    "resolution": edge.resolution,
                }
                for edge in self.target_callers
            ],
            "source_callees": [
                {
                    "callee": edge.callee_path or edge.callee_raw,
                    "resolution": edge.resolution,
                }
                for edge in self.source_callees
            ],
            "missing_callees": list(self.missing_callees),
            "substituted_callees": [
                {"callee": callee, "target": found} for callee, found in self.substituted_callees
            ],
            "changed_callees": [_callee_dict(callee) for callee in self.changed_callees],
            "suspect_callees": [_callee_dict(callee) for callee in self.suspect_callees],
            "changed_parents": [
                {
                    "override": override.path,
                    "parent": override.parent,
                    "params": list(override.params),
                    "parent_params": list(override.parent_params),
                    "problems": list(override.problems),
                }
                for override in self.changed_parents
            ],
            "missing_signals": [
                {
                    "signal": signal.name,
                    "defined": signal.defined,
                    "sends": signal.sends,
                    "registers": signal.registers,
                    "senders": list(signal.senders),
                }
                for signal in self.missing_signals
            ],
            "missing_defines": [
                {
                    "name": define.name, "file": define.file, "line": define.line, "used_by": define.used_by,
                    "only_in": define.only_in,
                }
                for define in self.missing_defines
            ],
            "missing_types": list(self.missing_types),
            "missing_vars": list(self.missing_vars),
            "missing_files": [_file_dict(file) for file in self.missing_files],
            "tgui_windows": [_window_dict(window) for window in self.tgui_windows],
            "source_code": self.source_code if include_source else "",
        }
        if self.chain is not None:
            out["chain"] = _chain_dict(self.chain, self.chain_target_files)
        return out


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

    ``only_right`` is the porting list: symbols that exist in the other fork but
    not here. ``changed`` means both sides define the path, but the body hash or
    the signature differs. ``renamed`` pairs a path that only exists on one side
    with a path that only exists on the other when the body is identical, so a
    moved proc is not reported as a port candidate twice.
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


def _record_for(conn: sqlite3.Connection, symbol: str) -> tuple[SymbolRecord | None, query.SymbolHit | None]:
    hits = query.get_symbol(conn, symbol)
    if not hits:
        return None, None
    hit = hits[0]
    row = conn.execute(
        """
        SELECT s.path, s.kind, s.signature, s.body_hash,
               s.start_line, s.end_line, f.path AS file
        FROM symbols s JOIN files f ON f.id = s.file_id
        WHERE s.path = ? ORDER BY s.id LIMIT 1
        """,
        (hit.path,),
    ).fetchone()
    if row is None:
        return None, hit
    return (
        SymbolRecord(
            path=row["path"],
            kind=row["kind"],
            signature=row["signature"],
            body_hash=row["body_hash"],
            file=row["file"],
            start_line=int(row["start_line"]),
            end_line=int(row["end_line"]),
        ),
        hit,
    )


def _owner(path: str) -> str:
    """``/obj/item/proc/foo`` → ``/obj/item``; a type path is its own owner."""
    for marker in ("/proc/", "/var/", "/verb/"):
        if marker in path:
            # A global proc has no owner type; `/` is the global root.
            return path.split(marker, 1)[0] or "/"
    return path


def _call_sites(
    conn: sqlite3.Connection,
    path: str,
    name: str,
    owner: str,
    limit: int = 50,
) -> list[query.CallEdge]:
    """Call sites that could reach this symbol once it is ported.

    A bare name match is not enough — every `turn_on()` in the tree would
    qualify. So matches are restricted to callers whose owner type is the
    symbol's owner or a descendant of it, which is the set that would actually
    dispatch to the ported proc.
    """
    family = query.type_family(conn, owner)
    escaped_name = name.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    rows = conn.execute(
        """
        SELECT cs.path AS caller_path, cs.parent AS caller_parent,
               cf.path AS caller_file, cs.start_line AS caller_line,
               c.callee_raw, c.callee_path, c.resolution, c.line
        FROM calls c
        LEFT JOIN symbols cs ON cs.id = c.caller_symbol_id
        LEFT JOIN files cf ON cf.id = cs.file_id
        WHERE c.callee_path = ? OR c.callee_raw = ? OR c.callee_raw LIKE ? ESCAPE '\\'
        ORDER BY c.id
        LIMIT 4000
        """,
        (path, name, f"%.{escaped_name}"),
    ).fetchall()

    edges: list[query.CallEdge] = []
    for row in rows:
        if row["callee_path"] == path:
            keep = True
        else:
            keep = row["caller_parent"] in family or row["caller_path"] == owner
        if not keep:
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
        if len(edges) >= limit:
            break
    return edges


def _member_count(conn: sqlite3.Connection, type_path: str) -> int:
    row = conn.execute("SELECT COUNT(*) AS n FROM symbols WHERE parent = ? AND kind != 'type'", (type_path,)).fetchone()
    return int(row["n"]) if row else 0


def _find_rename(conn: sqlite3.Connection, record: SymbolRecord) -> SymbolRecord | None:
    """The same body under a different path in *conn*, if the match is unique.

    This is the single-symbol form of `_detect_renames`: a proc that was moved
    or renamed in the other fork is not missing, it just lives elsewhere.
    """
    if _rename_key(record) is None:
        return None
    rows = conn.execute(
        """
        SELECT s.path, s.kind, s.signature, s.body_hash,
               s.start_line, s.end_line, f.path AS file
        FROM symbols s JOIN files f ON f.id = s.file_id
        WHERE s.kind = ? AND s.body_hash = ? AND s.path != ?
        ORDER BY s.path, s.id
        """,
        (record.kind, record.body_hash, record.path),
    ).fetchall()
    unique: dict[str, SymbolRecord] = {}
    for row in rows:
        unique.setdefault(
            row["path"],
            SymbolRecord(
                path=row["path"],
                kind=row["kind"],
                signature=row["signature"],
                body_hash=row["body_hash"],
                file=row["file"],
                start_line=int(row["start_line"]),
                end_line=int(row["end_line"]),
            ),
        )
    # Two same-body symbols in the target are not distinctive enough to claim
    # that either one is the renamed original.
    if len(unique) != 1:
        return None
    return next(iter(unique.values()))


def port(
    target_conn: sqlite3.Connection,
    target_root: Path,
    source_conn: sqlite3.Connection,
    source_root: Path,
    symbol: str,
    source_name: str,
    target_name: str,
    chain_limit: int = 0,
) -> PortReport:
    """Describe what porting ``symbol`` from one fork into another involves.

    With a *chain_limit* the report also has the full chain, for which at most
    that many missing pieces are searched.
    """
    report = PortReport(symbol=symbol, source_name=source_name, target_name=target_name, status="unknown")

    source_record, source_hit = _record_for(source_conn, symbol)
    target_record, target_hit = _record_for(target_conn, symbol)

    report.source = source_record
    report.target = target_record
    if source_record is None:
        report.status = "missing-upstream"
        return report

    if source_hit is not None:
        report.source_code = query.source_span(source_root, source_hit)
    if target_hit is not None:
        report.target_code = query.source_span(target_root, target_hit)

    if target_record is None:
        renamed = _find_rename(target_conn, source_record)
        if renamed is not None:
            # The symbol is not missing, it was moved: report the new path and
            # look for call sites under the new name.
            report.renamed_to = renamed
            report.status = "renamed"
            _renamed_record, renamed_hit = _record_for(target_conn, renamed.path)
            if renamed_hit is not None:
                report.target_code = query.source_span(target_root, renamed_hit)
        else:
            report.status = "missing"
    else:
        report.signature_changed = source_record.signature != target_record.signature
        report.body_changed = source_record.body_hash != target_record.body_hash
        report.status = "changed" if (report.signature_changed or report.body_changed) else "identical"

    # A rename changes both the name and (usually) the owner, so call-site
    # matching has to follow the target path rather than the source one.
    effective = report.renamed_to or target_record
    if effective is not None:
        name = effective.path.rsplit("/", 1)[-1]
        owner = _owner(effective.path)
    else:
        name = source_record.path.rsplit("/", 1)[-1]
        owner = _owner(source_record.path)
    report.owner = owner
    report.owner_missing = (
        owner not in ("/", source_record.path)
        and target_conn.execute("SELECT 1 FROM symbols WHERE path = ? LIMIT 1", (owner,)).fetchone()
        is None
    )
    report.target_callers = _call_sites(
        target_conn, effective.path if effective else source_record.path, name, owner, limit=50
    )

    if source_hit is not None:
        report.source_callees = query.callees(source_conn, source_hit.id, limit=100)
    needs = port_deps.dependencies(
        target_conn, target_root, source_conn, source_root, source_record.path, source_record.kind
    )
    report.missing_callees = needs.callees
    report.substituted_callees = needs.substituted
    report.changed_callees = needs.changed
    report.suspect_callees = needs.suspect
    report.changed_parents = needs.changed_parents
    report.missing_signals = needs.signals
    report.missing_defines = needs.defines
    report.missing_types = needs.types
    report.missing_vars = needs.vars
    report.missing_files = needs.files
    report.tgui_windows = needs.windows
    if chain_limit > 0:
        report.chain = port_chain.chain(
            target_conn, target_root, source_conn, source_root, source_record.path, source_record.kind, needs, chain_limit
        )
        report.chain_target_files = {
            file
            for file, _pieces in report.chain.by_file()
            if port_deps.exists(target_conn, "files WHERE path = ?", file)
        }

    if source_record.kind == "type":
        report.source_members = _member_count(source_conn, source_record.path)
        report.target_members = _member_count(target_conn, effective.path) if effective else 0

    return report
