"""The symbols a diff removed, and the calls that still name them."""

from __future__ import annotations

import sqlite3

from .. import query, store
from ..indexer import stored_defines
from ..parser import MACRO_BODY_FLAG, MACRO_BODY_PREFIX, ParsedFile, ParsedSymbol, parse_source
from ..resolve import MacroProcs
from .diff import FileDiff, old_text
from .report import RemovedSymbol

_REMOVED_KINDS = ("proc", "type", "verb")


def escape_like(text: str) -> str:
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def owner_of(path: str) -> str:
    """``/obj/item/proc/foo`` → ``/obj/item``; ``/proc/foo`` → ``/``."""
    for marker in ("/proc/", "/var/", "/verb/"):
        if marker in path:
            return path.split(marker, 1)[0] or "/"
    return path


CALLER_SCAN_LIMIT = 2000


def calls_of_removed(
    conn: sqlite3.Connection, path: str, test_prefix: str | None = None, limit: int = -1
) -> tuple[list[sqlite3.Row], bool]:
    """Calls that reached *path* before it was removed, and whether that is all of them.

    A type is created by its path. A proc is matched by name, because the index
    no longer knows the target: the call is left unresolved, or fell back to the
    definition the removed proc overrode. A call that reaches any other proc,
    or a builtin such as `list.Join()`, only shares the name.
    """
    owner, name = owner_of(path), path.rsplit("/", 1)[-1]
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
        values.append(f"{escape_like(test_prefix)}%")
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
    rows, complete = calls_of_removed(conn, symbol.path, limit=CALLER_SCAN_LIMIT)

    # A type is instantiated from anywhere, so its family says nothing about
    # who could call it; only member procs get the restriction.
    owner = owner_of(symbol.path) if symbol.kind != "type" else "/"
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
            text = old_text(file_diff.removed_lines)
        if not text.strip():
            continue
        old_path = file_diff.old_path or file_diff.path
        # Parse the old side with the same build defines the index used, or the
        # two sides would disagree about which branches exist.
        parsed = parse_source(text.encode("utf-8"), old_path, stored_defines(conn))
        if any(symbol.flags == MACRO_BODY_FLAG for symbol in parsed.symbols):
            macro_procs = macro_procs or MacroProcs.from_index(conn)
        for symbol in materialized(parsed, macro_procs):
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
        owner = owner_of(symbol.path) if symbol.kind != "type" else "/"
        if owner != "/" and owner not in families:
            families[owner] = query.type_family(conn, owner)
        symbol.callers = _callers_by_name(
            conn, symbol, family=families.get(owner, set())
        )
    return removed


def materialized(parsed: ParsedFile, macro_procs: MacroProcs | None) -> list[ParsedSymbol]:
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
