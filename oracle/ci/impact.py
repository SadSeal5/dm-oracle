"""What is downstream of a change: the callers of what it changed, and their callers."""

from __future__ import annotations

import sqlite3
from pathlib import Path

from .. import query
from ..define_users import UserFinder, Users, declared_name
from .readers import LazyResolver, var_seed_procs
from .report import Affected, Limit, RemovedSymbol, Unmapped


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


def _callers(
    conn: sqlite3.Connection, chunk: list[str], include_synthetic: bool
) -> tuple[dict[str, set[str]], list[sqlite3.Row]]:
    """The calls that can reach a proc in *chunk*, and which of them each callee stands for."""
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
        WHERE c.callee_path IN ({placeholders}){"" if include_synthetic else " AND c.synthetic = 0"}
        ORDER BY cs.path, c.callee_path
        """,
        targets,
    ).fetchall()
    return stands_for, rows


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
    resolver: "LazyResolver | None" = None,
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
    lazy = resolver or LazyResolver(conn)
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

    for depth in range(1, max_depth + 1):
        if not (frontier or (users and depth == 1)) or len(affected) >= limit:
            break
        next_frontier: set[str] = set()
        # Sorted, so the same diff gives the same report when a limit cuts it.
        items = sorted(frontier)
        for start in range(0, len(items), 400):
            if len(affected) >= limit:
                break
            stands_for, rows = _callers(conn, items[start : start + 400], include_synthetic)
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
            query.SYMBOL_SELECT + f" WHERE s.path IN ({placeholders})",
            chunk,
        ).fetchall()
        for row in rows:
            hit = query.row_to_hit(row)
            entry = affected.get(hit.path)
            if entry is not None:
                entry.symbol = hit

    for path, entry in list(affected.items()):
        if entry.symbol is None:
            del affected[path]
