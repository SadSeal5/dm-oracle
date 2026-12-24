"""What a ported symbol needs from the target repository.

``port`` shows one symbol from another fork. Copying it over only works when
the procs it calls and the types it creates exist in the target too. This module
collects those references from the source index and looks each one up in the
target index the way DM would: along the target's own type tree, not by comparing
path strings. A proc that moved to a parent type still answers the call.
"""

from __future__ import annotations

import functools
import re
import sqlite3
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path

from . import port_files, port_meaning, query, store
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
    # The missing macro whose body needs this one, empty when the symbol uses it itself.
    used_by: str = ""
    # The target file that defines the macro and undefines it again, so that no
    # other file can use it. Empty when the target has no such macro at all.
    only_in: str = ""


@dataclass(frozen=True)
class ChangedCallee:
    """A callee the target has, with parameters that do not fit the source's call."""

    path: str
    target: str
    source_params: tuple[str, ...]
    target_params: tuple[str, ...]
    problems: tuple[str, ...]


@dataclass(frozen=True)
class ChangedParent:
    """A ported override whose parent proc in the target has other parameters."""

    path: str
    parent: str
    params: tuple[str, ...]
    parent_params: tuple[str, ...]
    problems: tuple[str, ...]


@dataclass
class Dependencies:
    # Procs, verbs and handlers the target cannot provide, in first-use order.
    callees: list[str] = field(default_factory=list)
    # (callee path, what the target runs instead): the call compiles, but the
    # definition the source reaches does not exist in the target.
    substituted: list[tuple[str, str]] = field(default_factory=list)
    changed: list[ChangedCallee] = field(default_factory=list)
    # Callees that take the call as it is, where a value or a default may mean
    # something else. `problems` holds what to look at.
    suspect: list[ChangedCallee] = field(default_factory=list)
    changed_parents: list[ChangedParent] = field(default_factory=list)
    signals: list[MissingSignal] = field(default_factory=list)
    # Macros other than the signals above.
    defines: list[MissingDefine] = field(default_factory=list)
    types: list[str] = field(default_factory=list)
    # Var paths, `GLOB.name` for a global and `SSname` for a subsystem.
    vars: list[str] = field(default_factory=list)
    # Icons, sounds and other files, and tgui windows.
    files: list[port_files.MissingFile] = field(default_factory=list)
    windows: list[port_files.Window] = field(default_factory=list)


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


class _Macros:
    """The macros of one index, and which files can use them."""

    def __init__(self, conn: sqlite3.Connection, root: Path, files: set[str]) -> None:
        self.conn = conn
        self.root = root
        # Where the ported code stands.
        self.files = files
        self._undefined: dict[str, set[str]] = {}

    def _is_private(self, name: str, file: str) -> bool:
        """Whether *file* takes its own ``#define`` of *name* back.

        A file that undefines the macro of another file is not looked for: that
        one stays usable in the files between the two.
        """
        if file not in self._undefined:
            try:
                text = (self.root / file).read_text(encoding="utf-8", errors="replace")
            except OSError:
                text = ""
            last = {name: directive for directive, name in _DEFINE_OR_UNDEF.findall(text)}
            self._undefined[file] = {name for name, directive in last.items() if directive == "undef"}
        return name in self._undefined[file]

    def definition(self, name: str, user_file: str = "") -> sqlite3.Row | None:
        """The definition the ported code sees, the one in *user_file* first."""
        rows = self.conn.execute(
            "SELECT f.path, d.line FROM defines d JOIN files f ON f.id = d.file_id "
            "WHERE d.name = ? ORDER BY f.path != ?, d.id",
            (name, user_file),
        ).fetchall()
        for row in rows:
            if row["path"] == user_file or row["path"] in self.files or not self._is_private(name, row["path"]):
                return row
        return None

    def private_file(self, name: str) -> str:
        """The first file that keeps *name* to itself, when the ported code does not see it."""
        if self.definition(name) is not None:
            return ""
        row = self.conn.execute(
            "SELECT f.path FROM defines d JOIN files f ON f.id = d.file_id WHERE d.name = ? ORDER BY d.id LIMIT 1",
            (name,),
        ).fetchone()
        return row["path"] if row is not None else ""


def exists(conn: sqlite3.Connection, sql: str, *args: str) -> bool:
    """Whether ``FROM`` *sql* has a row."""
    return conn.execute(f"SELECT 1 FROM {sql} LIMIT 1", args).fetchone() is not None


def has_type(conn: sqlite3.Connection, path: str) -> bool:
    """Whether *path* is a type in the index, also one that only its members declare."""
    return (
        path == "/"
        or path in BUILTIN_TYPES
        or path in store.BUILTIN_PARENTS
        or path == "/datum"
        or exists(conn, "symbols WHERE path = ? OR parent = ?", path, path)
    )


class _Target:
    """Lookups in the target index, with the symbol about to be ported in mind."""

    def __init__(
        self, conn: sqlite3.Connection, source_conn: sqlite3.Connection, owner: str, macros: _Macros
    ) -> None:
        self.conn = conn
        self.macros = macros
        self.owner = owner
        self.owner_known = self.has_type(owner)
        # The types `src` inherits from. A type the target lacks keeps its
        # upstream ancestors, because the port brings the type along.
        self.own_chain = store.inheritance_chain(conn if self.owner_known else source_conn, owner)
        self.source_chain = store.inheritance_chain(source_conn, owner)

    def _exists(self, sql: str, *args: str) -> bool:
        return exists(self.conn, sql, *args)

    def has_type(self, path: str) -> bool:
        return has_type(self.conn, path)

    def has_proc_named(self, name: str) -> bool:
        return self._exists("symbols WHERE name = ? AND kind IN ('proc', 'verb')", name)

    def only_proc(self, name: str) -> str | None:
        """The proc called *name*, when all others of that name override it."""
        rows = self.conn.execute(
            "SELECT DISTINCT path, parent FROM symbols WHERE name = ? AND kind IN ('proc', 'verb')", (name,)
        ).fetchall()
        owners = {row["parent"] or "/": row["path"] for row in rows}
        first = [owner for owner in owners if not owners.keys() & store.inheritance_chain(self.conn, owner)[1:]]
        return owners[first[0]] if len(first) == 1 else None

    def has_define(self, name: str) -> bool:
        return self.macros.definition(name) is not None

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


@dataclass(frozen=True)
class _Signature:
    own: tuple[str, ...]
    # `own`, continued by the parameters its ancestors take beyond that. An
    # override with a shorter list still hands every argument on in `..()`.
    reachable: tuple[str, ...]
    open_ended: bool


def _signature(conn: sqlite3.Connection, path: str) -> _Signature | None:
    """The parameters of the proc *path*, or None when they are not clear."""
    member = _split_member(path)
    own = _params(conn, path)
    if member is None or own is None:
        return None
    reachable = own
    open_ended = False
    for ancestor in store.inheritance_chain(conn, member[0]):
        prefix = "" if ancestor == "/" else ancestor
        for segment in ("proc", "verb"):
            row = conn.execute(
                "SELECT path, MAX(signature LIKE '%...%') AS open FROM symbols WHERE path = ? GROUP BY path",
                (f"{prefix}/{segment}/{member[1]}",),
            ).fetchone()
            if row is None:
                continue
            open_ended = open_ended or bool(row["open"]) and row["path"] == path
            reachable += (_params(conn, row["path"]) or ())[len(reachable):]
    return _Signature(own, reachable, open_ended)


def _call_problems(arguments: list[str], source: _Signature, target: _Signature) -> list[str]:
    """Why a call written for the *source* parameters does not fit the *target* ones.

    A parameter that only changed its name is not a problem for a positional
    argument. One that sits at another position is: the value lands elsewhere.
    """
    problems: list[str] = []
    positional = 0
    before, after = source.reachable, target.reachable
    for argument in arguments:
        named = _NAMED.match(argument)
        if named:
            name = named.group(1)
            if name in source.own and name not in target.own:
                problems.append(f"no parameter {name}")
            continue
        if argument not in ("", "null") and positional < len(before) and positional < len(after):
            meant, gets = before[positional], after[positional]
            if meant != gets and (meant in after or gets in before):
                problems.append(f"argument {positional + 1} is {gets}, was {meant}")
        positional += 1
    if len(after) < positional <= len(before) and not target.open_ended:
        problems.append(f"takes {len(after)} arguments, the call passes {positional}")
    return problems


def _arguments(text: str, opening: int) -> list[str] | None:
    """The arguments between the parenthesis at *opening* and its partner."""
    close = _matching_paren(text, opening)
    if close is None:
        return None
    # A backslash joins two lines. Left in, it hides the name of a named argument.
    arguments = _split_args(text[opening:close + 1].replace("\\\n", " "))
    if arguments and not arguments[-1]:
        # A comma behind the last argument.
        arguments.pop()
    return arguments


def _nearest_proc(conn: sqlite3.Connection, type_path: str, name: str) -> str | None:
    """The definition of the proc *name* that an instance of *type_path* runs."""
    for ancestor in store.inheritance_chain(conn, type_path):
        path = f"{ancestor}/proc/{name}"
        if conn.execute("SELECT 1 FROM symbols WHERE path = ? LIMIT 1", (path,)).fetchone():
            return path
    return None


def _is_ported(callee: str, path: str, kind: str) -> bool:
    """Whether *callee* comes along with the port of *path*."""
    return callee == path or (kind == "type" and callee.startswith(f"{path}/proc/"))


def _constructor(conn: sqlite3.Connection, type_path: str) -> str | None:
    """The proc that reads the arguments of ``new type_path(...)``.

    That is ``New``. An atom's ``New`` seldom names more than the location, and
    ``/atom/New`` hands the rest on to ``Initialize(mapload, ...)`` in SS13 code.
    """
    new = _nearest_proc(conn, type_path, "New")
    if new is None or len(_params(conn, new) or ()) <= 1:
        if "/atom" in store.inheritance_chain(conn, type_path):
            return _nearest_proc(conn, type_path, "Initialize") or new
    return new


def _written_calls(
    target: _Target,
    source_conn: sqlite3.Connection,
    symbols: list[tuple[query.SymbolHit, str]],
    providers: dict[str, str | None],
    path: str,
    kind: str,
) -> Iterator[tuple[str, str, list[str]]]:
    """``(callee, the proc the target runs, arguments)`` for the calls in *symbols*.

    Covers plain calls, ``..()``, ``new`` with a known type, and the arguments a
    ``CALLBACK`` or ``INVOKE_ASYNC`` stores for its proc.
    """
    edges: dict[tuple[int, int, str, str], set[str]] = {}
    for row in _references(source_conn, path, kind):
        name = row["callee_raw"]
        if name not in store.PARENT_CALLS:
            name = name.rsplit("/", 1)[-1].rsplit(".", 1)[-1]
        edges.setdefault((row["caller_id"], row["line"], name, row["kind"]), set()).add(row["callee_path"])

    for hit, text in symbols:
        for match in _CALL.finditer(text):
            word, type_path = match.group(1), match.group(2)
            arguments = _arguments(text, match.end() - 1)
            if arguments is None:
                continue
            if type_path or word == "new":
                if type_path is None:
                    declared = _TYPED_NEW.search(text, 0, match.start())
                    type_path = declared and _declared_type(declared.group(1), declared.group(2))
                if not type_path or not target.has_type(type_path):
                    continue
                callee, found = _constructor(source_conn, type_path), _constructor(target.conn, type_path)
                if callee is None or found is None or _is_ported(callee, path, kind):
                    continue
                if arguments and callee.endswith("/Initialize"):
                    # The location; `Initialize` gets `mapload` in its place.
                    arguments[0] = ""
            else:
                edge_kind = "call"
                if word in _CALLBACKS:
                    reference = _PROC_REFERENCE.search(arguments[1]) if len(arguments) > 1 else None
                    if reference is None:
                        continue
                    word, edge_kind, arguments = reference.group(1), "callback", arguments[2:]
                line = hit.start_line + text.count("\n", 0, match.start())
                callees = edges.get((hit.id, line, word, edge_kind))
                # Two same-named calls on one line that reach different procs
                # cannot be told apart.
                if callees is None or len(callees) != 1:
                    continue
                (callee,) = callees
                answer = providers.get(callee)
                if answer is None:
                    continue
                found = answer
                if word in store.PARENT_CALLS and not arguments:
                    if hit.path.rsplit("/", 1)[-1] not in _CALLED_ON_THE_TYPE:
                        # `_changed_parents` compares the same two lists.
                        continue
                    # A bare `..()` hands on the arguments of the proc itself.
                    arguments = list(_params(source_conn, hit.path) or ())
            if not any(argument.startswith("arglist(") for argument in arguments):
                yield callee, found, arguments


def _handed_on(name: str, arguments: list[str]) -> list[tuple[str, str, list[str]]]:
    """``(type, proc name, arguments)`` for what ``AddComponent`` and its relatives call.

    They hand the arguments behind the type path on to a proc of that type.
    Empty for any other *name*, and when the type is not written as a path.
    """
    skipped, procs = _COMPONENT_CALLS.get(name, (0, ()))
    if len(arguments) <= skipped or not _PATH_LITERAL.fullmatch(arguments[skipped]):
        return []
    # `first` stands for what is put in front: the element's target.
    return [(arguments[skipped], proc, [*first, *arguments[skipped + 1:]]) for proc, first in procs]


def _component_calls(
    target: _Target,
    source_conn: sqlite3.Connection,
    symbols: list[tuple[query.SymbolHit, str]],
    path: str,
    kind: str,
) -> Iterator[tuple[str, str, list[str]]]:
    """Like `_written_calls`, for ``AddComponent(/datum/component/x, ...)`` and its relatives.

    The call graph has no edge from the caller to the proc that reads the arguments.
    """
    for _hit, text in symbols:
        for match in _CALL.finditer(text):
            if match.group(1) not in _COMPONENT_CALLS:
                continue
            written = _arguments(text, match.end() - 1) or []
            for type_path, name, arguments in _handed_on(match.group(1), written):
                if not target.has_type(type_path):
                    continue
                callee = _nearest_proc(source_conn, type_path, name)
                found = _nearest_proc(target.conn, type_path, name)
                if callee is None or found is None or _is_ported(callee, path, kind):
                    continue
                if not any(argument.startswith("arglist(") for argument in arguments):
                    yield callee, found, arguments


def _callee(side: _Target, path: str) -> port_meaning.Callee | None:
    params = port_meaning.parameters(side.conn, path)
    if params is None:
        return None

    @functools.cache
    def body() -> str:
        return "\n".join(text for _hit, text in _source_code(side.conn, side.macros.root, path, "proc"))

    return port_meaning.Callee(side.conn, params, body)


def _changed_callees(
    target: _Target,
    source: _Target,
    symbols: list[tuple[query.SymbolHit, str]],
    providers: dict[str, str | None],
    path: str,
    kind: str,
) -> tuple[list[ChangedCallee], list[ChangedCallee]]:
    """Callees that exist in the target but read the ported call's arguments differently.

    The first list holds calls that do not fit, the second one calls that fit and
    may mean something else.
    """
    signatures: dict[tuple[str, str], tuple[_Signature, _Signature] | None] = {}
    declared: dict[tuple[str, str], tuple[port_meaning.Callee | None, port_meaning.Callee | None]] = {}
    problems: dict[tuple[str, str], dict[str, None]] = {}
    suspicions: dict[tuple[str, str], dict[str, None]] = {}
    calls = [
        *_written_calls(target, source.conn, symbols, providers, path, kind),
        *_component_calls(target, source.conn, symbols, path, kind),
    ]
    for callee, found, arguments in calls:
        key = (callee, found)
        if key not in signatures:
            before, after = _signature(source.conn, callee), _signature(target.conn, found)
            signatures[key] = (before, after) if before and after else None
            declared[key] = (_callee(source, callee), _callee(target, found))
        pair = signatures[key]
        if pair is not None:
            for problem in _call_problems(arguments, *pair):
                problems.setdefault(key, {})[problem] = None
        old, new = declared[key]
        # `New` of a base type hands on to the `Initialize` that is compared with
        # it here, so another name at the same position says nothing.
        same_proc = callee.rsplit("/", 1)[-1] == found.rsplit("/", 1)[-1]
        if same_proc and old is not None and new is not None:
            for problem in port_meaning.suspicions(arguments, old, new):
                suspicions.setdefault(key, {})[problem] = None

    def described(notes: dict[tuple[str, str], dict[str, None]]) -> list[ChangedCallee]:
        out: list[ChangedCallee] = []
        for (callee, found), lines in notes.items():
            pair = signatures[callee, found]
            if pair is not None:
                out.append(ChangedCallee(callee, found, pair[0].reachable, pair[1].reachable, tuple(lines)))
        return out

    return described(problems), described(suspicions)


def _changed_parents(
    target: _Target,
    source: _Target,
    symbols: list[tuple[query.SymbolHit, str]],
) -> tuple[list[ChangedParent], list[str]]:
    """How the parent procs in the target differ for the overrides among *symbols*.

    The target calls an override with the arguments of the proc it overrides, so
    a parameter that moved there arrives in another parameter of the override.
    That is harmless for a parameter the override never reads.
    The second list holds the parent procs the target does not have at all. An
    override of nothing does not compile.
    """
    changed: list[ChangedParent] = []
    missing: list[str] = []
    bodies: dict[str, str] = {}
    for hit, text in symbols:
        close = _matching_paren(text, text.find("(")) if "(" in text else None
        bodies[hit.path] = bodies.get(hit.path, "") + "\n" + text[(close or 0) + 1:]
    for path, body in bodies.items():
        member = _split_member(path)
        if member is None or member[0] == "/":
            continue
        upstream = source.on_chain(source.own_chain[1:], member[1])
        if upstream in (None, ENGINE):
            continue
        parent = target.on_chain(target.own_chain[1:], member[1])
        if parent is None and target.member(*member) is None:
            missing.append(upstream)
        if parent in (None, ENGINE) or member[1] in _CALLED_ON_THE_TYPE:
            continue
        before, after = _signature(source.conn, upstream), _signature(target.conn, parent)
        params = _params(source.conn, path)
        if before is None or after is None or params is None:
            continue
        problems = [
            problem
            for name, problem in _parent_problems(params, before, after)
            if re.search(rf"(?<![\w.])(?:{name}|args)\b", body)
        ]
        if problems:
            changed.append(ChangedParent(path, parent, params, after.reachable, tuple(problems)))
    return changed, missing


def _parent_problems(
    params: tuple[str, ...], source: _Signature, target: _Signature
) -> Iterator[tuple[str, str]]:
    """``(parameter, problem)`` for an override with *params* that moves from one parent to another."""
    before, after = source.reachable, target.reachable
    for position, (name, meant) in enumerate(zip(params, before, strict=False)):
        if position >= len(after):
            if not target.open_ended:
                yield name, f"the parent has no parameter for {name}"
            continue
        gets = after[position]
        if gets not in (meant, name) and (meant in after or gets in before):
            yield name, f"{name} gets {gets}"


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


# `name(`, `..(`, `new(` or `new /type(`; the type path is the second group.
_CALL = re.compile(r"(?<!\w)(?:(\.\.|[A-Za-z_]\w*)|new\s*((?:/\w+)+))\s*\(")
# The declaration a bare `new(` takes its type from.
_TYPED_NEW = re.compile(r"\b(var/(?:\w+/)+(\w+))\s*=\s*$")
_CALLBACKS = frozenset({"CALLBACK", "INVOKE_ASYNC"})
# How many arguments stand before the type path, and the procs of that type that
# read the ones behind it, each with the arguments it is given in front of them.
_COMPONENT_CALLS: dict[str, tuple[int, tuple[tuple[str, tuple[str, ...]], ...]]] = {
    "AddComponent": (0, (("Initialize", ()),)),
    "LoadComponent": (0, (("Initialize", ()),)),
    "AddComponentFrom": (1, (("Initialize", ()), ("on_source_add", ("",)))),
    "AddElement": (0, (("Attach", ("",)),)),
    "AddElementTrait": (2, (("Attach", ("",)),)),
}
# Procs whose arguments come from `new`, `AddComponent` or `AddElement` on the
# type itself. Nothing calls them through the parent, so only a `..()` that hands
# the arguments on has to fit the parent.
_CALLED_ON_THE_TYPE = frozenset({"New", "Initialize", "Attach", "Detach", "on_source_add"})
_PROC_REFERENCE = re.compile(r"\b(?:TYPE_|GLOBAL_)?PROC_REF\s*\((?:[^(),]+,)?\s*(\w+)\s*\)")
_WORD = re.compile(r"[A-Za-z_]\w*")
# An absolute path literal, not the division in `a/b` or the tail of `foo()/2`.
_PATH_LITERAL = re.compile(r"(?<![\w/.)\]])((?:/[A-Za-z_]\w*)+)")
_PASTED = re.compile(r"\w+(?:##\w+)+")
# The type `CONFIG_GET(flag/x)` puts together from its argument.
_CONFIG_ENTRY = re.compile(r"\bCONFIG_[GS]ET\(\s*(\w+(?:/\w+)+)")
# `thing.name` in a macro body, and whether a call follows. `_macro_code` leaves a
# space where the thing is a parameter. Globals are looked up on their own.
_MACRO_MEMBER = re.compile(r"(?<!GLOB)(?<!\.)\.([A-Za-z_]\w*)\b(?!\s*(?:##|/))(\s*\()?")
_PLAIN_CALL = re.compile(r"(?<![\w./])([A-Za-z_]\w*)\s*\(")
_DEFINE_OR_UNDEF = re.compile(r"^[ \t]*#[ \t]*(define|undef)[ \t]+(\w+)", re.M)
_DEFINED_HERE = re.compile(r"^\s*#\s*define\s+(\w+)", re.M)


def _source_code(conn: sqlite3.Connection, root: Path, path: str, kind: str) -> list[tuple[query.SymbolHit, str]]:
    """Each symbol that comes with the port, and its code without comments and string contents.

    A type brings its members. Its subtypes are separate types, although they name it as parent too.
    """
    condition = "path = ? OR (parent = ? AND kind != 'type')" if kind == "type" else "path = ?"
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


def _macro_code(macros: _Macros, name: str, file: str) -> str:
    """The body of the macro *name* as *file* defines it, without its own parameters."""
    rows = macros.conn.execute(
        "SELECT d.value, d.line FROM defines d JOIN files f ON f.id = d.file_id "
        "WHERE d.name = ? AND f.path = ? AND d.value IS NOT NULL ORDER BY d.id",
        (name, file),
    ).fetchall()
    try:
        lines = (macros.root / file).read_text(encoding="utf-8", errors="replace").split("\n") if rows else []
    except OSError:
        lines = []
    bodies: list[str] = []
    # More than one row: the branches of an `#if`.
    for row in rows:
        body = row["value"]
        written = lines[row["line"] - 1] if row["line"] <= len(lines) else ""
        listed = ""
        # The index stores `X(a) b` and `X (a) b` alike.
        if body.startswith("(") and re.match(rf"\s*#\s*define\s+{name}\(", written):
            listed, _, body = body.partition(")")
        # `a##b` makes a new name, and neither half stands for itself.
        body = _PASTED.sub(" ", code_only(body))
        for param in _WORD.findall(listed):
            body = re.sub(rf"(?<![\w/]){param}\b", " ", body)
        bodies.append(body)
    return "\n".join(bodies)


def _missing_defines(
    target: _Target,
    source: _Target,
    code: str,
    signals: set[str],
) -> tuple[list[MissingDefine], str]:
    """Macros used in *code* that the target neither defines nor has a proc for.

    Copying one of them over only helps when the macros in its body exist too,
    so those are followed. The missing *signals* are reported on their own, but
    their bodies count. The second value is the code of all these macros.
    """
    seen = signals | set(_DEFINED_HERE.findall(code))
    out: list[MissingDefine] = []

    def collect(text: str, user: str, user_file: str) -> None:
        for name in dict.fromkeys(_WORD.findall(text)):
            if name in seen:
                continue
            seen.add(name)
            row = source.macros.definition(name, user_file)
            if row is not None and not target.expands(name):
                only_in = target.macros.private_file(name)
                out.append(MissingDefine(name, row["path"], int(row["line"]), used_by=user, only_in=only_in))

    collect(without_directives(code), "", "")
    bodies: list[str] = []
    for name in sorted(signals):
        row = source.macros.definition(name)
        if row is not None:
            bodies.append(_macro_code(source.macros, name, row["path"]))
            collect(bodies[-1], name, row["path"])
    # `out` grows while it is read, until no body names another missing macro.
    for define in out:
        bodies.append(_macro_code(source.macros, define.name, define.file))
        collect(bodies[-1], define.name, define.file)
    return out, "\n".join(bodies)


def _macro_values(source_conn: sqlite3.Connection, defines: list[MissingDefine]) -> list[str]:
    """The bodies of *defines* as written, strings included."""
    return [
        row["value"]
        for define in defines
        for row in source_conn.execute(
            "SELECT d.value FROM defines d JOIN files f ON f.id = d.file_id "
            "WHERE d.name = ? AND f.path = ? AND d.line = ? AND d.value IS NOT NULL",
            (define.name, define.file, define.line),
        )
    ]


def _missing_macro_callees(target: _Target, source: _Target, macro_code: str) -> list[str]:
    """Procs that the bodies of the missing macros call and the target lacks.

    The call graph holds the call of the macro, not the calls inside it. What
    `thing` is in ``thing.proc_name()`` is unknown, so that one counts only when
    a single source type declares the proc and the target has none of that name.
    """
    out: list[str] = []
    for name in dict.fromkeys(_PLAIN_CALL.findall(macro_code)):
        callee = source.on_chain([*source.own_chain, "/"], name)
        if callee not in (None, ENGINE) and not source.has_define(name) and not target.expands(name):
            out.append(callee)
    for name in dict.fromkeys(name for name, call in _MACRO_MEMBER.findall(macro_code) if call):
        if not source.has_define(name) and not target.has_define(name) and not target.has_proc_named(name):
            declared = source.only_proc(name)
            if declared is not None:
                out.append(declared)
    return list(dict.fromkeys(out))


def _missing_types(
    target: _Target,
    source: _Target,
    source_conn: sqlite3.Connection,
    code: str,
    path: str,
    kind: str,
) -> list[str]:
    """Types named in *code*, or declared for its vars, params and locals, that the target lacks."""
    procs = f"SELECT s.path FROM symbols s WHERE {_scope(kind)}"
    declared = source_conn.execute(
        f"SELECT type FROM params WHERE type IS NOT NULL AND proc_path IN ({procs}) "
        f"UNION SELECT type FROM locals WHERE type IS NOT NULL AND proc_path IN ({procs}) ORDER BY type",
        (path, path),
    ).fetchall()
    # `var/datum/team/mine` in a type body: the path has no slash in front.
    members = source_conn.execute(
        "SELECT name, signature FROM symbols WHERE parent = ? AND +kind = 'var' AND flags != 'assignment' ORDER BY id",
        (path if kind == "type" else "",),
    ).fetchall()
    of_vars = [_declared_type(row["signature"], row["name"]) for row in members]
    names = dict.fromkeys(
        [
            *_PATH_LITERAL.findall(without_directives(code)),
            *(f"/datum/config_entry/{entry}" for entry in _CONFIG_ENTRY.findall(code)),
            *(row["type"] for row in declared),
            *(name for name in of_vars if name is not None),
        ]
    )
    return [
        name
        for name in names
        if name != target.owner and _split_member(name) is None and source.has_type(name) and not target.has_type(name)
    ]


# `a.b?.c` or `/type::b`, and whether a call follows. The lookbehind keeps out
# path segments; a chain that starts with a dot continues a call or an index,
# `foo().bar`.
_CHAIN = re.compile(
    r"(?<![\w/.:])((?:(?<=[)\]])\??\.|(?<=[)\]])::|(?:/\w+)+::)?[A-Za-z_]\w*(?:(?:\??\.|::)[A-Za-z_]\w*)*)(\s*\()?"
)
_GLOBAL_NAME = re.compile(r"(?<![\w./])(GLOB\.|(?=SS))([A-Za-z_]\w*)")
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
    macro_code: str,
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
            parts = [part.rstrip("?") for part in match.group(1).replace("::", ".").split(".")]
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
            elif head.startswith("/"):
                receiver = head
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
    # A macro body has no receivers whose type is known, but globals are plain names.
    for name in dict.fromkeys(name for name, call in _MACRO_MEMBER.findall(macro_code) if not call):
        declaration = source.only_declaration(name)
        if declaration is not None and not here.exists(name):
            out[declaration] = None
    for prefix, name in _GLOBAL_NAME.findall(macro_code):
        if name in source.globals() and name not in here.globals():
            out[prefix + name] = None
    return list(out)


def dependencies(
    target_conn: sqlite3.Connection,
    target_root: Path,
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
    symbols = _source_code(source_conn, source_root, path, kind)
    files = {hit.file for hit, _text in symbols}
    # The code goes into the file of the same name, or where the target keeps
    # this symbol or its type.
    here = {
        row["path"]
        for row in target_conn.execute(
            "SELECT DISTINCT f.path FROM symbols s JOIN files f ON f.id = s.file_id WHERE s.path IN (?, ?)",
            (path, owner),
        )
    }
    target = _Target(target_conn, source_conn, owner, _Macros(target_conn, target_root, files | here))
    source = _Target(source_conn, source_conn, owner, _Macros(source_conn, source_root, files))
    code = "\n".join(text for _hit, text in symbols)

    providers = _providers(target, source_conn, path, kind)
    signals = _missing_signals(target_conn, source_conn, path, kind)
    undefined = {signal.define for signal in signals if not signal.defined}
    defines, macro_code = _missing_defines(target, source, code, undefined)
    # With the string contents, which `code` does not have.
    cache: dict[str, list[str]] = {}
    raw = [query.source_span(source_root, hit, cache) for hit, _text in symbols]
    raw += _macro_values(source_conn, defines)
    changed, suspect = _changed_callees(target, source, symbols, providers, path, kind)
    changed_parents, missing_parents = _changed_parents(target, source, symbols)
    missing = [callee for callee, found in providers.items() if found is None]
    return Dependencies(
        callees=list(dict.fromkeys([*missing, *missing_parents, *_missing_macro_callees(target, source, macro_code)])),
        substituted=[(callee, found) for callee, found in providers.items() if found and found != callee],
        changed=changed,
        suspect=suspect,
        changed_parents=changed_parents,
        signals=signals,
        defines=defines,
        types=_missing_types(target, source, source_conn, f"{code}\n{macro_code}", path, kind),
        vars=_missing_vars(target, source_conn, symbols, macro_code, path, kind),
        files=port_files.missing_files(source_root, target_root, raw),
        windows=port_files.windows(source_root, target_root, raw),
    )


def text_dependencies(
    target_conn: sqlite3.Connection,
    target_root: Path,
    source_conn: sqlite3.Connection,
    source_root: Path,
    code: str,
    file: str,
) -> Dependencies:
    """What a piece of *code* outside any proc uses: the first value of a var or a global."""
    target = _Target(target_conn, source_conn, "/", _Macros(target_conn, target_root, {file}))
    source = _Target(source_conn, source_conn, "/", _Macros(source_conn, source_root, {file}))
    defines, macro_code = _missing_defines(target, source, code, set())
    code = f"{code}\n{macro_code}"
    return Dependencies(
        callees=_missing_macro_callees(target, source, code),
        defines=defines,
        types=_missing_types(target, source, source_conn, code, "", "proc"),
        vars=_missing_vars(target, source_conn, [], code, "", "proc"),
    )
