"""What a ported symbol needs from the target repository.

``port`` shows one symbol from another fork. Copying it over only works when
the procs it calls and the types it creates exist in the target too. This module
collects those references from the source index and looks each one up in the
target index the way DM would: along the target's own type tree, not by comparing
path strings. A proc that moved to a parent type still answers the call.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass, field

from . import store
from .resolve import BUILTIN_TYPE_PROCS, BUILTIN_TYPES, ENGINE_PARENT_PROCS

# Resolutions that picked a proc by its name alone. The receiver's type is not
# known, so such a callee is missing only when the target has no proc of that
# name anywhere.
_NAME_GUESSES = frozenset({"virtual", "unique", "file-local"})

# Reported as the provider when the engine itself defines the proc.
ENGINE = "engine"


@dataclass
class Dependencies:
    # Callee and type paths the target cannot provide, in first-use order.
    missing: list[str] = field(default_factory=list)
    # (callee path, what the target runs instead): the call compiles, but the
    # definition the source reaches does not exist in the target.
    substituted: list[tuple[str, str]] = field(default_factory=list)


@dataclass(frozen=True)
class MissingSignal:
    """A signal the source symbol uses that does not work in the target yet."""

    name: str
    # Whether the target has the ``#define``. Without it the body does not compile.
    defined: bool
    sends: bool
    registers: bool
    # Upstream procs that send it, for a signal the source symbol registers. The
    # handler never runs until something in the target sends the signal too.
    senders: tuple[str, ...] = ()

    @property
    def define(self) -> str:
        """The macro behind the name: ``COMSIG_X`` for ``COMSIG_X(TOOL_WELDER)``."""
        return self.name.partition("(")[0]


def _split_member(path: str) -> tuple[str, str] | None:
    """``/obj/item/proc/foo`` → ``("/obj/item", "foo")``; a global proc's owner is ``/``."""
    for marker in ("/proc/", "/verb/"):
        if marker in path:
            owner, name = path.rsplit(marker, 1)
            return owner or "/", name
    return None


def _scope(kind: str) -> str:
    """SQL condition on ``symbols s`` for the bodies that come with the port.

    Every declaration of the path counts (``#if`` branches, several files). A
    type has no body of its own, so its bodies are those of its members.
    """
    return f"s.{'parent' if kind == 'type' else 'path'} = ? AND s.kind IN ('proc', 'verb')"


def _references(conn: sqlite3.Connection, path: str, kind: str) -> list[sqlite3.Row]:
    """Resolved calls written in the body of *path*, in source order.

    Synthetic edges are left out: they lead from ``SEND_SIGNAL`` to whoever
    listens, and sending a signal works without any listener.
    """
    return conn.execute(
        f"""
        SELECT s.path AS caller_path, c.callee_raw, c.callee_path, c.resolution, c.kind
        FROM symbols s
        JOIN files f ON f.id = s.file_id
        JOIN calls c ON c.caller_symbol_id = s.id
        WHERE {_scope(kind)}
          AND c.synthetic = 0 AND c.callee_path IS NOT NULL
        ORDER BY f.path, c.line, c.col, c.id
        """,
        (path,),
    ).fetchall()


class _Target:
    """Lookups in the target index, with the symbol about to be ported in mind."""

    def __init__(self, conn: sqlite3.Connection, source_conn: sqlite3.Connection, owner: str) -> None:
        self.conn = conn
        self.owner = owner
        self.owner_known = self.has_type(owner)
        # The types `src` inherits from. A type the target lacks keeps its
        # upstream ancestors, because the port brings the type along.
        self.own_chain = store.inheritance_chain(conn if self.owner_known else source_conn, owner)
        self.source_chain = store.inheritance_chain(source_conn, owner)

    def _exists(self, sql: str, *args: str) -> bool:
        return self.conn.execute(f"SELECT 1 FROM {sql} LIMIT 1", args).fetchone() is not None

    def has_type(self, path: str) -> bool:
        """Whether *path* is a type here, also one that only its members declare."""
        return (
            path == "/"
            or path in BUILTIN_TYPES
            or path in store.BUILTIN_PARENTS
            or path == "/datum"
            or self._exists("symbols WHERE path = ? OR parent = ?", path, path)
        )

    def has_proc_named(self, name: str) -> bool:
        return self._exists("symbols WHERE name = ? AND kind IN ('proc', 'verb')", name)

    def has_define(self, name: str) -> bool:
        return self._exists("defines WHERE name = ?", name)

    def member(self, owner: str, name: str) -> str | None:
        prefix = "" if owner == "/" else owner
        for segment in ("proc", "verb"):
            path = f"{prefix}/{segment}/{name}"
            if self._exists("symbols WHERE path = ?", path):
                return path
        return None

    def on_chain(self, chain: list[str], name: str, skip: str | None = None) -> str | None:
        for ancestor in chain:
            found = self.member(ancestor, name)
            if found and found != skip:
                return found
        for ancestor in chain:
            if name in BUILTIN_TYPE_PROCS.get(ancestor, ()) or name in ENGINE_PARENT_PROCS.get(ancestor, ()):
                return ENGINE
        return None

    def provider(self, row: sqlite3.Row) -> str | None:
        """What answers this reference in the target, or None when nothing does."""
        path = row["callee_path"]
        member = _split_member(path)
        if member is None:
            return path if self.has_type(path) else None
        if self._exists("symbols WHERE path = ?", path):
            return path

        owner, name = member
        if self.has_type(owner):
            found = self.on_chain(store.inheritance_chain(self.conn, owner), name)
        elif owner in self.source_chain:
            # An ancestor of the ported type that the target lacks. Dispatch on
            # `src` simply passes through it. `..()` never reaches the caller.
            skip = row["caller_path"] if row["callee_raw"] in store.PARENT_CALLS else None
            found = self.on_chain(self.own_chain, name, skip)
        else:
            # A reference through some other type the target does not have.
            return None
        if found:
            return found

        raw = row["callee_raw"]
        if row["kind"] == "call" and raw == name:
            # A bare call looks at `src` first and at global procs second, so
            # a proc that moved between the two still answers.
            found = self.on_chain([*self.own_chain, "/"], name)
        if not found and row["kind"] == "call" and raw not in store.PARENT_CALLS and self.has_define(name):
            found = f"#define {name}"
        if not found and row["resolution"] in _NAME_GUESSES and self.has_proc_named(name):
            return path
        return found


def dependencies(
    target_conn: sqlite3.Connection,
    source_conn: sqlite3.Connection,
    path: str,
    kind: str,
) -> Dependencies:
    """Procs, verbs, handlers and created types that *path* uses and the target lacks.

    Only references the source index resolved to a definition of its own are
    checked, so engine procs, engine types and unknown names never appear. The
    symbol itself, and for a type its members, are part of the port and are skipped.
    """
    member = _split_member(path)
    owner = member[0] if member else path
    target = _Target(target_conn, source_conn, owner)
    out = Dependencies()
    providers: dict[str, str | None] = {}
    for row in _references(source_conn, path, kind):
        callee = row["callee_path"]
        if callee == path or callee in BUILTIN_TYPES:
            continue
        if kind == "type":
            callee_member = _split_member(callee)
            if callee_member is not None and callee_member[0] == path:
                continue
        # The same callee can be written several ways (`foo()`, `x.foo()`,
        # PROC_REF). It is missing when any one of them has no answer.
        if callee in providers and providers[callee] is None:
            continue
        if callee not in providers and (
            source_conn.execute("SELECT 1 FROM symbols WHERE path = ? LIMIT 1", (callee,)).fetchone() is None
        ):
            continue
        found = target.provider(row)
        if callee not in providers or found is None:
            providers[callee] = found
    for callee, found in providers.items():
        if found is None:
            out.missing.append(callee)
        elif found != callee:
            out.substituted.append((callee, found))
    return out


def _signal_spellings(conn: sqlite3.Connection, name: str) -> list[str]:
    """*name* and the string it is defined as: both spellings reach the same handlers."""
    spellings = [name]
    for row in conn.execute("SELECT value FROM defines WHERE name = ?", (name,)):
        value = (row["value"] or "").strip()
        if len(value) > 2 and value[0] == value[-1] == '"' and value[1:-1] not in spellings:
            spellings.append(value[1:-1])
    return spellings


def _senders(conn: sqlite3.Connection, name: str) -> list[sqlite3.Row]:
    spellings = _signal_spellings(conn, name)
    return conn.execute(
        f"""
        SELECT DISTINCT s.path
        FROM signals g LEFT JOIN symbols s ON s.id = g.caller_symbol_id
        WHERE g.kind = 'emit' AND g.signal IN ({",".join("?" for _ in spellings)})
        ORDER BY s.path
        """,
        spellings,
    ).fetchall()


def missing_signals(
    target_conn: sqlite3.Connection,
    source_conn: sqlite3.Connection,
    path: str,
    kind: str,
) -> list[MissingSignal]:
    """Signals in the body of *path* that the target does not define or never sends.

    Only names the source has a ``#define`` for are checked: a signal argument
    can also be a local var or a string. "Never sends" is claimed only for a
    signal the symbol registers, and only when the source index knows a sender
    outside the ported code, because some send macros are not indexed.
    """
    rows = source_conn.execute(
        f"""
        SELECT g.signal, g.kind
        FROM symbols s
        JOIN files f ON f.id = s.file_id
        JOIN signals g ON g.caller_symbol_id = s.id
        WHERE {_scope(kind)}
        ORDER BY f.path, g.line, g.col, g.id
        """,
        (path,),
    ).fetchall()
    uses: dict[str, set[str]] = {}
    for row in rows:
        uses.setdefault(row["signal"], set()).add(row["kind"])

    def defines(conn: sqlite3.Connection, name: str) -> bool:
        macro = name.partition("(")[0]
        return conn.execute("SELECT 1 FROM defines WHERE name = ? LIMIT 1", (macro,)).fetchone() is not None

    out: list[MissingSignal] = []
    for name, kinds in uses.items():
        if not defines(source_conn, name):
            continue
        defined = defines(target_conn, name)
        senders: tuple[str, ...] = ()
        # A symbol that sends the signal itself brings its sender along.
        if "register" in kinds and "emit" not in kinds and not _senders(target_conn, name):
            senders = tuple(
                row["path"] for row in _senders(source_conn, name) if row["path"] and row["path"] != path
            )
        if not defined or senders:
            out.append(
                MissingSignal(
                    name=name,
                    defined=defined,
                    sends="emit" in kinds,
                    registers="register" in kinds,
                    senders=senders,
                )
            )
    return out
