"""What a ported symbol needs from the target repository.

``port`` shows one symbol from another fork. Copying it over only works when
the procs it calls and the types it creates exist in the target too. This module
collects those references from the source index and looks each one up in the
target index the way DM would: along the target's own type tree, not by comparing
path strings. A proc that moved to a parent type still answers the call.
"""

from __future__ import annotations

import re
import sqlite3
from dataclasses import dataclass, field
from pathlib import Path

from . import query, store
from .dm_text import code_only, without_directives
from .parser import _split_args
from .resolve import (
    BUILTIN_TYPE_PROCS,
    BUILTIN_TYPES,
    ENGINE_PARENT_PROCS,
    _declared_type,
    _matching_paren,
)

# Resolutions that picked a proc by its name alone. The receiver's type is not
# known, so such a callee is missing only when the target has no proc of that
# name anywhere.
_NAME_GUESSES = frozenset({"virtual", "unique", "file-local"})

# Reported as the provider when the engine itself defines the proc.
ENGINE = "engine"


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


@dataclass(frozen=True)
class MissingDefine:
    """A macro the source symbol uses, and where the source repository defines it."""

    name: str
    file: str
    line: int


@dataclass(frozen=True)
class ChangedCallee:
    """A callee the target has, with parameters that do not fit the source's call."""

    path: str
    target: str
    source_params: tuple[str, ...]
    target_params: tuple[str, ...]
    problems: tuple[str, ...]


@dataclass
class Dependencies:
    # Procs, verbs and handlers the target cannot provide, in first-use order.
    callees: list[str] = field(default_factory=list)
    # (callee path, what the target runs instead): the call compiles, but the
    # definition the source reaches does not exist in the target.
    substituted: list[tuple[str, str]] = field(default_factory=list)
    changed: list[ChangedCallee] = field(default_factory=list)
    signals: list[MissingSignal] = field(default_factory=list)
    # Macros other than the signals above.
    defines: list[MissingDefine] = field(default_factory=list)
    types: list[str] = field(default_factory=list)
    # Var paths, `GLOB.name` for a global and `SSname` for a subsystem.
    vars: list[str] = field(default_factory=list)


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
        SELECT s.id AS caller_id, s.path AS caller_path,
               c.callee_raw, c.callee_path, c.resolution, c.kind, c.line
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

    def is_open_ended(self, path: str) -> bool:
        """Whether a proc reads arguments beyond its named parameters (``foo(a, ...)``)."""
        return self._exists("symbols WHERE path = ? AND signature LIKE '%...%'", path)

    def expands(self, name: str) -> bool:
        """Whether a use of the source's macro *name* works here, as a macro or as a proc."""
        return self.has_define(name) or self.on_chain([*self.own_chain, "/"], name) is not None

    def provider(self, row: sqlite3.Row) -> str | None:
        """What answers this reference in the target, or None when nothing does."""
        path = row["callee_path"]
        member = _split_member(path)
        if member is None or self._exists("symbols WHERE path = ?", path):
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


def _providers(
    target: _Target,
    source_conn: sqlite3.Connection,
    path: str,
    kind: str,
) -> dict[str, str | None]:
    """What the target runs for each callee, None when it has no answer.

    Only references the source index resolved to a definition of its own are
    checked, so engine procs and unknown names never appear. The symbol itself,
    and for a type its members, are part of the port and are skipped.
    """
    providers: dict[str, str | None] = {}
    for row in _references(source_conn, path, kind):
        callee = row["callee_path"]
        member = _split_member(callee)
        if member is None or callee == path or (kind == "type" and member[0] == path):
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
    return providers


def _params(conn: sqlite3.Connection, path: str) -> tuple[str, ...] | None:
    """Parameter names of the proc *path*, or None when its declarations disagree."""
    lists: dict[int, list[str]] = {}
    for row in conn.execute(
        "SELECT file_id, name, position FROM params WHERE proc_path = ? ORDER BY file_id, position, id", (path,)
    ):
        names = lists.setdefault(row["file_id"], [])
        if row["position"] != len(names) + 1:
            return None
        names.append(row["name"])
    distinct = {tuple(names) for names in lists.values()}
    if len(distinct) > 1:
        return None
    return distinct.pop() if distinct else ()


_NAMED = re.compile(r"\s*(\w+)\s*=(?!=)")


def _call_problems(arguments: list[str], source: tuple[str, ...], target: tuple[str, ...], open_ended: bool) -> list[str]:
    """Why a call written for *source* parameters does not fit *target* parameters.

    A parameter that only changed its name is not a problem for a positional
    argument. One that sits at another position is: the value lands elsewhere.
    """
    problems: list[str] = []
    positional = 0
    for argument in arguments:
        named = _NAMED.match(argument)
        if named:
            name = named.group(1)
            if name in source and name not in target:
                problems.append(f"no parameter {name}")
            continue
        if argument and positional < len(source) and positional < len(target):
            meant, gets = source[positional], target[positional]
            if meant != gets and (meant in target or gets in source):
                problems.append(f"argument {positional + 1} is {gets}, was {meant}")
        positional += 1
    if len(target) < positional <= len(source) and not open_ended:
        problems.append(f"takes {len(target)} arguments, the call passes {positional}")
    return problems


def _changed_callees(
    target: _Target,
    source_conn: sqlite3.Connection,
    symbols: list[tuple[query.SymbolHit, str]],
    providers: dict[str, str | None],
    path: str,
    kind: str,
) -> list[ChangedCallee]:
    """Callees that exist in the target but read the ported call's arguments differently."""
    lines: dict[tuple[int, int, str], set[str]] = {}
    for row in _references(source_conn, path, kind):
        if row["kind"] == "call" and row["callee_raw"] not in store.PARENT_CALLS:
            name = row["callee_raw"].rsplit("/", 1)[-1].rsplit(".", 1)[-1]
            lines.setdefault((row["caller_id"], row["line"], name), set()).add(row["callee_path"])

    signatures: dict[str, tuple[tuple[str, ...], tuple[str, ...], bool] | None] = {}
    problems: dict[str, dict[str, None]] = {}
    for hit, text in symbols:
        for match in _CALL.finditer(text):
            callees = lines.get((hit.id, hit.start_line + text.count("\n", 0, match.start()), match.group(1)))
            # Two same-named calls on one line that reach different procs
            # cannot be told apart.
            if callees is None or len(callees) != 1:
                continue
            (callee,) = callees
            found = providers.get(callee)
            if found is None or _split_member(found) is None:
                continue
            if callee not in signatures:
                before, after = _params(source_conn, callee), _params(target.conn, found)
                signatures[callee] = None if before is None or after is None or before == after else (
                    before, after, target.is_open_ended(found)
                )
            signature = signatures[callee]
            close = _matching_paren(text, match.end() - 1) if signature else None
            if signature is None or close is None:
                continue
            arguments = _split_args(text[match.end() - 1:close + 1])
            if any(argument.startswith("arglist(") for argument in arguments):
                continue
            for problem in _call_problems(arguments, *signature):
                problems.setdefault(callee, {})[problem] = None
    out: list[ChangedCallee] = []
    for callee, found_problems in problems.items():
        signature, found = signatures[callee], providers[callee]
        if signature is not None and found is not None:
            out.append(ChangedCallee(callee, found, signature[0], signature[1], tuple(found_problems)))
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


def _missing_signals(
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


_CALL = re.compile(r"(?<!\w)([A-Za-z_]\w*)\s*\(")
_WORD = re.compile(r"[A-Za-z_]\w*")
# An absolute path literal, not the division in `a/b` or the tail of `foo()/2`.
_PATH_LITERAL = re.compile(r"(?<![\w/.)\]])((?:/[A-Za-z_]\w*)+)")
_DEFINED_HERE = re.compile(r"^\s*#\s*define\s+(\w+)", re.M)


def _source_code(conn: sqlite3.Connection, root: Path, path: str, kind: str) -> list[tuple[query.SymbolHit, str]]:
    """Each symbol that comes with the port, and its code without comments and string contents."""
    condition = "path = ? OR parent = ?" if kind == "type" else "path = ?"
    ids = conn.execute(
        f"SELECT id FROM symbols WHERE {condition} ORDER BY file_id, start_line, id",
        (path, path) if kind == "type" else (path,),
    ).fetchall()
    cache: dict[str, list[str]] = {}
    spans: dict[tuple[str, int, int], tuple[query.SymbolHit, str]] = {}
    for row in ids:
        hit = query.symbol_by_id(conn, int(row["id"]))
        if hit is not None:
            text = code_only(query.source_span(root, hit, cache))
            spans.setdefault((hit.file, hit.start_line, hit.end_line), (hit, text))
    return list(spans.values())


def _missing_defines(
    target: _Target,
    source_conn: sqlite3.Connection,
    code: str,
    skip: set[str],
) -> list[MissingDefine]:
    """Macros used in *code* that the target neither defines nor has a proc for."""
    skip = skip | set(_DEFINED_HERE.findall(code))
    out: list[MissingDefine] = []
    for name in dict.fromkeys(_WORD.findall(without_directives(code))):
        if name in skip:
            continue
        row = source_conn.execute(
            "SELECT f.path, d.line FROM defines d JOIN files f ON f.id = d.file_id "
            "WHERE d.name = ? ORDER BY d.id LIMIT 1",
            (name,),
        ).fetchone()
        if row is not None and not target.expands(name):
            out.append(MissingDefine(name=name, file=row["path"], line=int(row["line"])))
    return out


def _missing_types(
    target: _Target,
    source: _Target,
    source_conn: sqlite3.Connection,
    code: str,
    path: str,
    kind: str,
) -> list[str]:
    """Types named in *code*, or declared for its params and locals, that the target lacks."""
    procs = f"SELECT s.path FROM symbols s WHERE {_scope(kind)}"
    declared = source_conn.execute(
        f"SELECT type FROM params WHERE type IS NOT NULL AND proc_path IN ({procs}) "
        f"UNION SELECT type FROM locals WHERE type IS NOT NULL AND proc_path IN ({procs}) ORDER BY type",
        (path, path),
    ).fetchall()
    names = dict.fromkeys([*_PATH_LITERAL.findall(without_directives(code)), *(row["type"] for row in declared)])
    return [
        name
        for name in names
        if name != target.owner and _split_member(name) is None and source.has_type(name) and not target.has_type(name)
    ]


# `a.b?.c`, and whether a call follows. The lookbehind keeps out path segments;
# a chain that starts with a dot continues a call or an index, `foo().bar`.
_CHAIN = re.compile(r"(?<![\w/.])((?:(?<=[)\]])\??\.)?[A-Za-z_]\w*(?:\??\.[A-Za-z_]\w*)*)(\s*\()?")
_NAMED_ARGUMENT = re.compile(r"\s*=(?!=)")
_FIRST_ARGUMENT = re.compile(r"\s*(\w+)")


class _Vars:
    """Var lookups in one index, along its type tree."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self.conn = conn
        self._globals: set[str] | None = None
        self._chains: dict[str, list[str]] = {}

    def chain(self, type_path: str) -> list[str]:
        if type_path not in self._chains:
            self._chains[type_path] = store.inheritance_chain(self.conn, type_path)
        return self._chains[type_path]

    def globals(self) -> set[str]:
        """Names declared by macros: ``GLOBAL_VAR(x)`` as ``x``, ``SUBSYSTEM_DEF(x)`` as ``SSx``."""
        if self._globals is None:
            self._globals = set()
            for row in self.conn.execute(
                "SELECT name, args FROM macro_calls WHERE name LIKE 'GLOBAL%' OR name LIKE '%SUBSYSTEM_DEF'"
            ):
                match = _FIRST_ARGUMENT.match(row["args"] or "")
                if match:
                    prefix = "SS" if row["name"].endswith("SUBSYSTEM_DEF") else ""
                    self._globals.add(prefix + match.group(1))
        return self._globals

    def declaration(self, chain: list[str], name: str) -> tuple[str, str | None] | None:
        """Path and declared type of the nearest ``var/name`` on *chain*. Overrides do not count."""
        # `+kind` keeps SQLite on the path index: every var has kind 'var'.
        for ancestor in chain:
            row = self.conn.execute(
                "SELECT path, signature FROM symbols WHERE path = ? AND +kind = 'var' AND flags != 'assignment' LIMIT 1",
                (f"{'' if ancestor == '/' else ancestor}/var/{name}",),
            ).fetchone()
            if row is not None:
                return row["path"], _declared_type(row["signature"], name)
        return None

    def only_declaration(self, name: str) -> str | None:
        """The path of the var declared as *name*, when exactly one type declares it."""
        rows = self.conn.execute(
            "SELECT DISTINCT path FROM symbols WHERE name = ? AND +kind = 'var' AND flags != 'assignment' LIMIT 2",
            (name,),
        ).fetchall()
        return rows[0]["path"] if len(rows) == 1 else None

    def exists(self, name: str, chain: list[str] | None = None) -> bool:
        """Whether some type, or one on *chain*, has a var *name*. Setting a value proves it too."""
        if chain is None:
            sql, keys = "SELECT 1 FROM symbols WHERE name = ? AND +kind = 'var' LIMIT 1", [name]
        else:
            sql = "SELECT 1 FROM symbols WHERE path = ? AND +kind = 'var' LIMIT 1"
            keys = [f"{'' if ancestor == '/' else ancestor}/var/{name}" for ancestor in chain]
        return any(self.conn.execute(sql, (key,)).fetchone() is not None for key in keys)


def _missing_vars(
    target: _Target,
    source_conn: sqlite3.Connection,
    symbols: list[tuple[query.SymbolHit, str]],
    path: str,
    kind: str,
) -> list[str]:
    """Vars used in *symbols* that the source declares and the target does not.

    A var is looked up on the receiver's type when that is known: ``src``, a
    typed param, local or var. Otherwise it is missing only when a single source
    type declares it and no type in the target has a var of that name. Engine vars have no declaration in the source,
    so they never appear.
    """
    source, here = _Vars(source_conn), _Vars(target.conn)
    out: dict[str, None] = {}

    def check(chain_type: str | None, name: str) -> tuple[bool, str | None]:
        """Record *name* if missing. Returns whether the source declares it there, and its type."""
        if chain_type is not None:
            found = source.declaration([*source.chain(chain_type), "/"], name)
            if found is not None:
                chain = here.chain(chain_type) if target.has_type(chain_type) else source.chain(chain_type)
                own = kind == "type" and found[0] == f"{path}/var/{name}"
                if not own and not here.exists(name, [*chain, "/"]):
                    out[found[0]] = None
                return True, found[1]
        return False, None

    for hit, text in symbols:
        if hit.kind in ("proc", "verb"):
            owner = hit.parent or "/"
        else:
            owner = path
            if hit.kind == "var" and hit.flags == "assignment":
                check(path, hit.name)
        local = {
            row["name"]: row["type"]
            for table in ("params", "locals")
            for row in source_conn.execute(f"SELECT name, type FROM {table} WHERE proc_path = ?", (hit.path,))
        }
        code = without_directives(text)
        for match in _CHAIN.finditer(code):
            parts = [part.rstrip("?") for part in match.group(1).split(".")]
            if match.group(2):
                parts.pop()
            if not parts:
                continue
            head, rest = parts[0], parts[1:]
            receiver: str | None = None
            if head == "GLOB":
                if rest and rest[0] in source.globals() and rest[0] not in here.globals():
                    out[f"GLOB.{rest[0]}"] = None
                rest = rest[1:]
            elif head == "src":
                receiver = owner
            elif head in local:
                receiver = local[head]
            elif head and hit.kind in ("proc", "verb"):
                if head in source.globals() and head.startswith("SS"):
                    if head not in here.globals():
                        out[head] = None
                elif not (len(parts) == 1 and _NAMED_ARGUMENT.match(code, match.end(1))) or (
                    code.count("(", 0, match.start()) == code.count(")", 0, match.start())
                ):
                    # A bare name before `=` inside a call is a named argument.
                    if not target.has_define(head):
                        receiver = check(owner, head)[1]
            for name in rest:
                known, declared = check(receiver, name)
                if not known:
                    declaration = source.only_declaration(name)
                    if declaration is not None and not here.exists(name):
                        out[declaration] = None
                receiver = declared
    return list(out)


def dependencies(
    target_conn: sqlite3.Connection,
    source_conn: sqlite3.Connection,
    source_root: Path,
    path: str,
    kind: str,
) -> Dependencies:
    """What *path* uses that the target lacks.

    For a type this covers the bodies of all its members. Macros and types are
    read from the source text, because the index does not record where they are
    used.
    """
    member = _split_member(path)
    owner = member[0] if member else path
    target = _Target(target_conn, source_conn, owner)
    source = _Target(source_conn, source_conn, owner)
    symbols = _source_code(source_conn, source_root, path, kind)
    code = "\n".join(text for _hit, text in symbols)

    providers = _providers(target, source_conn, path, kind)
    signals = _missing_signals(target_conn, source_conn, path, kind)
    undefined = {signal.define for signal in signals if not signal.defined}
    return Dependencies(
        callees=[callee for callee, found in providers.items() if found is None],
        substituted=[(callee, found) for callee, found in providers.items() if found and found != callee],
        changed=_changed_callees(target, source_conn, symbols, providers, path, kind),
        signals=signals,
        defines=_missing_defines(target, source_conn, code, undefined),
        types=_missing_types(target, source, source_conn, code, path, kind),
        vars=_missing_vars(target, source_conn, symbols, path, kind),
    )
