"""The procs that read a changed var."""

from __future__ import annotations

import re
import sqlite3

from .. import query, store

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
    from ..indexer import MAX_FTS_BODY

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


class LazyResolver:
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
            from ..resolve import Resolver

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
            receiver_type = resolver.infer_receiver(hit.group(1), path, line)
            if receiver_type and can_hold(receiver_type, hit.group(2)):
                found.add(path)
                break
    return found


def var_seed_procs(
    conn: sqlite3.Connection,
    type_path: str,
    var_names: set[str],
    resolver: "LazyResolver | None" = None,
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
