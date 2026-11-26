"""Call-target resolution for DreamMaker.

DM has no namespaces and relies on type-path inheritance, so resolution is a
best-effort ranking:

1. exact path (``/obj/item/proc/attack``)
2. inherited proc on the caller's type chain (implicit ``src``)
3. receiver type inference for ``X.foo()`` calls
4. global proc (``/proc/foo``)
5. preprocessor macro or engine builtin
6. unique proc name in the repository / file
7. nearest common ancestor of all candidates (virtual dispatch base)
8. unresolved
"""

from __future__ import annotations

import re
import sqlite3
from collections import defaultdict
from dataclasses import dataclass

from . import store

# DreamMaker engine builtins that look like proc calls.
# DM identifiers are case-sensitive, so keep exact engine spellings.
BUILTINS = {
    "CRASH", "abs", "alert", "alist", "animate", "animate_movement", "arccos",
    "arcsin", "arctan", "arglist", "ascii2text", "assoc", "astype",
    "base64_decode", "base64_encode", "block", "bounds", "bounds_dist",
    "browse", "browse_rsc", "call", "call_ext", "ceil", "ckey", "ckeyEx",
    "clamp", "cmptext", "cmptextEx", "copytext", "copytext_char", "cos",
    "dd_hasprefix", "dd_hassuffix", "dd_locate", "dd_range", "dd_replacetext",
    "dd_suffix", "defined", "del", "english_list", "fcopy", "fcopy_rsc",
    "fdel", "fexists", "file", "file2text", "filter", "findlasttext",
    "findlasttextEx", "findtext", "findtextEx", "flick", "flist", "floor",
    "fs", "ftp", "ftpconnect", "ftpsend", "generator", "get_area", "get_dir",
    "get_dist", "get_step", "get_step_away", "get_step_rand", "get_step_to",
    "get_step_towards", "get_turf", "hascall", "hearers", "hex2num",
    "html_decode", "html_encode", "icon", "icon2base64", "icon2html",
    "icon_states", "image", "initial", "input", "isarea", "isatom", "isicon",
    "isfile", "isinf", "islist", "isloc", "ismob", "ismovable", "isnull",
    "isnum", "isobj", "ispath", "istext", "isturf", "istype", "jointext",
    "json_decode", "json_encode", "length", "length_char", "link", "list",
    "list2params", "locate", "log", "lowertext", "matrix", "max", "md5", "min",
    "miss", "num2hex", "num2text", "obounds", "ohearers", "orange", "output",
    "oview", "oviewers", "params2list", "particles", "pick", "prob", "rand",
    "rand_seed", "range", "ref", "refcount", "regex", "replacetext",
    "replacetextEx", "rgb", "rgb2num", "roll", "round", "run", "sha1", "shell",
    "shutdown", "sign", "sin", "sleep", "sortList", "sorttext", "sound",
    "spawn", "splicetext", "splicetext_char", "splittext", "sqrt", "step",
    "step_away", "step_rand", "step_to", "step_towards", "tan", "text",
    "text2ascii", "text2file", "text2num", "text2path", "time2text",
    "timeofday", "trim", "trunc", "turn", "typesof", "uppertext", "url_decode",
    "url_encode", "vector", "view", "viewers", "walk", "walk_away",
    "walk_rand", "walk_to", "walk_towards", "winclone", "winexists", "winget",
    "winset", "winshow", "world", "wrap",
}

BUILTIN_TYPES: frozenset[str] = frozenset({
    "/list",
    "/matrix",
    "/icon",
    "/regex",
    "/savefile",
    "/world",
    "/client",
    "/sound",
    "/image",
    "/mutable_appearance",
})

BUILTIN_TYPE_PROCS: dict[str, frozenset[str]] = {
    "/list": frozenset({
        "Add", "Copy", "Cut", "Find", "Insert", "Join", "Remove",
        "RemoveAll", "Splice", "Swap",
    }),
    "/matrix": frozenset({
        "Add", "Interpolate", "Invert", "Multiply", "Scale", "Subtract",
        "Translate", "Turn",
    }),
    "/icon": frozenset({
        "Blend", "Crop", "DrawBox", "Flip", "GetPixel", "Height",
        "IconStates", "Insert", "MapColors", "Scale", "SetIntensity",
        "Shift", "SwapColor", "Turn", "Width",
    }),
    "/regex": frozenset({
        "Find", "Find_char", "Replace", "Replace_char",
    }),
    "/savefile": frozenset({
        "ExportText", "Flush", "ImportText", "Lock", "Unlock",
    }),
    "/world": frozenset({
        "AddCredits", "CheckPassport", "ClearMemo", "Del", "DelMemo",
        "Error", "Export", "GetConfig", "GetCredits", "GetMemo",
        "GetScores", "Import", "IsBanned", "IsSubscribed", "New",
        "OpenPort", "Pay", "Profile", "Reboot", "Repop", "SetConfig",
        "SetCredits", "SetMemo", "SetScores", "Status", "Tick", "Topic",
    }),
    "/client": frozenset({
        "AllowUpload", "Center", "CheckPassport", "Click", "Command",
        "DblClick", "Del", "East", "Export", "Import", "IsByondMember",
        "MeasureText", "MouseDown", "MouseDrag", "MouseDrop",
        "MouseEntered", "MouseExited", "MouseMove", "MouseUp",
        "MouseWheel", "Move", "New", "North", "Northeast", "Northwest",
        "Pay", "RenderIcon", "SendPage", "South", "Southeast",
        "Southwest", "Stat", "Topic", "Verb", "West",
    }),
    "/sound": frozenset({"Del", "New"}),
    "/image": frozenset({"Del", "New"}),
    "/mutable_appearance": frozenset({"Del", "New"}),
}

# Builtin vars with a known static type, used for receiver inference.
BUILTIN_VAR_TYPES = {
    "client": "/client",
    "loc": "/atom",
    "contents": "/list",
    "vars": "/list",
    "args": "/list",
    "type": "/type",
    "parent_type": "/type",
    "icon": "/icon",
    "list": "/list",
    "matrix": "/matrix",
    "regex": "/regex",
    "savefile": "/savefile",
}

# `..()` invokes the parent implementation; the shared definition lives in
# store so query/context agree with the resolver.
_PARENT_CALL = store.PARENT_CALLS
_VAR_DECL_RE = re.compile(r"^\s*var\s*/([A-Za-z0-9_/]+)")
# ``var/static/list/things``: the modifier is not part of the type path.
_VAR_MODIFIERS = {"static", "const", "tmp", "global", "final", "atomic"}


@dataclass
class ProcInfo:
    symbol_id: int
    path: str
    name: str
    parent: str | None
    file_id: int


class Resolver:
    def __init__(self, conn: sqlite3.Connection) -> None:
        self.conn = conn
        self.procs_by_name: dict[str, list[ProcInfo]] = defaultdict(list)
        self.procs_by_path: dict[str, ProcInfo] = {}
        self.procs_by_id: dict[int, str] = {}
        self.types: set[str] = set()
        self.parents: dict[str, str] = {}
        self.file_procs: dict[int, dict[str, list[ProcInfo]]] = defaultdict(lambda: defaultdict(list))
        self.var_types: dict[str, dict[str, str]] = defaultdict(dict)
        self.params: dict[str, dict[str, str]] = defaultdict(dict)
        self.locals: dict[str, dict[str, str]] = defaultdict(dict)
        self.defines: set[str] = set()
        # istype narrowings: proc -> var -> [(type, start_line, end_line)]
        self.narrowings: dict[str, dict[str, list[tuple[str, int, int]]]] = defaultdict(
            lambda: defaultdict(list)
        )
        self._load()

    def _load(self) -> None:
        rows = self.conn.execute(
            "SELECT id, path, name, parent, file_id FROM symbols WHERE kind IN ('proc', 'verb')"
        ).fetchall()
        for row in rows:
            info = ProcInfo(
                symbol_id=int(row["id"]),
                path=row["path"],
                name=row["name"],
                parent=row["parent"],
                file_id=int(row["file_id"]),
            )
            self.procs_by_name[info.name].append(info)
            self.procs_by_path[info.path] = info
            self.procs_by_id[info.symbol_id] = info.path
            self.file_procs[info.file_id][info.name].append(info)

        for row in self.conn.execute("SELECT path FROM symbols WHERE kind = 'type'"):
            self.types.add(row["path"])

        self.parents = store.parent_map(self.conn)

        for row in self.conn.execute(
            "SELECT path, name, signature FROM symbols WHERE kind = 'var'"
        ):
            declared = _declared_type(row["signature"], row["name"])
            if not declared:
                continue
            parent = row["path"].split("/var/", 1)[0] or None
            if parent:
                self.var_types[parent][row["name"]] = declared

        self.defines = {
            row["name"] for row in self.conn.execute("SELECT name FROM defines")
        }

        for row in self.conn.execute("SELECT proc_path, name, type FROM params"):
            if row["type"]:
                self.params[row["proc_path"]][row["name"]] = row["type"]

        for row in self.conn.execute("SELECT proc_path, name, type FROM locals"):
            if row["type"]:
                self.locals[row["proc_path"]][row["name"]] = row["type"]

        for row in self.conn.execute(
            "SELECT proc_path, name, type, start_line, end_line FROM narrowings"
        ):
            self.narrowings[row["proc_path"]][row["name"]].append(
                (row["type"], int(row["start_line"]), int(row["end_line"]))
            )

    def ancestors(self, type_path: str | None) -> list[str]:
        """Return the type and its ancestors, nearest first."""
        return store.walk_ancestors(type_path, self.parents)

    def _lookup_member(
        self,
        owner: str,
        name: str,
        prefer: str = "proc",
    ) -> str | None:
        prefix = "" if owner == "/" else owner.rstrip("/")
        other = "verb" if prefer == "proc" else "proc"
        for seg in (prefer, other):
            candidate = f"{prefix}/{seg}/{name}"
            if candidate in self.procs_by_path:
                return candidate
        return None

    def _var_type(self, type_path: str | None, name: str) -> str | None:
        for ancestor in self.ancestors(type_path):
            declared = self.var_types.get(ancestor, {}).get(name)
            if declared:
                return declared
        return BUILTIN_VAR_TYPES.get(name)

    def _narrowed_type(self, caller_path: str | None, name: str, line: int) -> str | None:
        """The ``istype``-narrowed type of *name* at *line*, if any.

        Nested ``if(istype(...))`` blocks produce nested ranges; the innermost
        (largest ``start_line``) wins, because that is the tightest type known
        at the call site.
        """
        best: tuple[str, int] | None = None
        for declared, start, end in self.narrowings.get(caller_path or "", {}).get(name, ()):
            if start <= line <= end and (best is None or start > best[1]):
                best = (declared, start)
        return best[0] if best else None

    def _infer_receiver(
        self,
        receiver: str,
        caller_path: str | None,
        line: int | None = None,
    ) -> str | None:
        parts = [
            cleaned
            for part in receiver.split(".")
            if (cleaned := part.strip().rstrip("?"))
        ]
        if not parts:
            return None
        caller = self.procs_by_path.get(caller_path or "")
        owner = caller.parent if caller else None

        head = parts[0]
        if head == "src":
            current = owner
        elif head == "usr":
            current = "/mob"
        elif head == "world":
            current = "/world"
        else:
            # Narrowing inside `if(istype(x, /subtype))` refines coarser
            # declared parameter/local/var types.
            current = self._narrowed_type(caller_path, head, line) if line is not None else None
            if not current:
                current = self.params.get(caller_path or "", {}).get(head)
            if not current:
                current = self.locals.get(caller_path or "", {}).get(head)
            if not current:
                current = self._var_type(owner, head)

        for part in parts[1:]:
            if not current:
                break
            current = self._var_type(current, part)
        return current

    def resolve(
        self,
        callee_raw: str,
        caller_path: str | None,
        file_id: int | None,
        line: int | None = None,
    ) -> tuple[str | None, str]:
        raw = callee_raw.strip()
        if not raw:
            return None, "unresolved"

        if raw == ".":
            if caller_path and caller_path in self.procs_by_path:
                return caller_path, "exact"
            return None, "unresolved"

        if raw in _PARENT_CALL:
            if caller_path and caller_path in self.procs_by_path:
                info = self.procs_by_path[caller_path]
                prefer = "verb" if "/verb/" in caller_path else "proc"
                # DM dispatches `..()` to the nearest ancestor that actually
                # defines the proc/verb, not necessarily the direct parent.
                for ancestor in self.ancestors(info.parent)[1:]:
                    candidate = self._lookup_member(ancestor, info.name, prefer=prefer)
                    if candidate:
                        return candidate, "inherited"
            return None, "unresolved"

        # Member call: receiver.name(...) or receiver?.name(...)
        if "." in raw:
            receiver, _, name = raw.rpartition(".")
            receiver = receiver.strip().rstrip("?")
            name = name.strip()
            if receiver.startswith("/"):
                chain = self.ancestors(receiver)
                for ancestor in chain:
                    candidate = self._lookup_member(ancestor, name)
                    if candidate:
                        return candidate, "exact" if ancestor == receiver else "inherited"
                for ancestor in chain:
                    if name in BUILTIN_TYPE_PROCS.get(ancestor, ()):
                        return None, "builtin"
            else:
                inferred = self._infer_receiver(receiver, caller_path, line)
                if inferred:
                    chain = self.ancestors(inferred)
                    for ancestor in chain:
                        candidate = self._lookup_member(ancestor, name)
                        if candidate:
                            return candidate, "receiver"
                    for ancestor in chain:
                        if name in BUILTIN_TYPE_PROCS.get(ancestor, ()):
                            return None, "builtin"
            if name in self.defines:
                return None, "macro"
            return self._by_name(
                name,
                caller_path,
                file_id,
                allow_unique=False,
                allow_file_local=False,
                allow_caller_chain=False,
            )

        # Explicit absolute path.
        if raw.startswith("/"):
            if raw in self.procs_by_path:
                return raw, "exact"
            for marker, prefer in (("/proc/", "proc"), ("/verb/", "verb")):
                if marker in raw:
                    # The declaration may live further up the chain: a handler
                    # reference like `/datum/thing/proc/on_hit` is still valid when
                    # only `/datum/proc/on_hit` exists.
                    owner, _, name = raw.rpartition(marker)
                    for ancestor in self.ancestors(owner or None):
                        candidate = self._lookup_member(ancestor, name, prefer=prefer)
                        if candidate:
                            return candidate, "inherited"
                    return raw, "declared"
            if raw in self.types or raw in BUILTIN_TYPES:
                return raw, "type"
            name = raw.rstrip("/").rsplit("/", 1)[-1]
            owner = raw[: -(len(name) + 1)] or "/"
            candidate = self._lookup_member(owner, name)
            if candidate:
                return candidate, "exact"
            return None, "unresolved"

        # Bare name: implicit src, then global, then macro/builtin, then heuristics.
        if caller_path:
            caller = self.procs_by_path.get(caller_path)
            owner = caller.parent if caller else None
            for ancestor in self.ancestors(owner):
                candidate = self._lookup_member(ancestor, raw)
                if candidate:
                    return candidate, "exact" if ancestor == owner else "inherited"

        global_path = f"/proc/{raw}"
        if global_path in self.procs_by_path:
            return global_path, "global"

        if raw in self.defines:
            # `#define` names are case-sensitive in the DM preprocessor.
            return None, "macro"
        if raw in BUILTINS:
            return None, "builtin"

        return self._by_name(raw, caller_path, file_id, allow_unique=True)

    def _by_name(
        self,
        name: str,
        caller_path: str | None,
        file_id: int | None,
        allow_unique: bool,
        allow_file_local: bool = True,
        allow_caller_chain: bool = True,
    ) -> tuple[str | None, str]:
        candidates = self.procs_by_name.get(name, [])
        if not candidates:
            return None, "unresolved"

        if allow_file_local and file_id is not None:
            local = self.file_procs.get(file_id, {}).get(name, [])
            if len(local) == 1:
                return local[0].path, "file-local"

        if allow_unique and len(candidates) == 1:
            return candidates[0].path, "unique"

        if allow_caller_chain and caller_path:
            caller = self.procs_by_path.get(caller_path)
            if caller and caller.parent:
                for ancestor in self.ancestors(caller.parent):
                    for candidate in candidates:
                        if candidate.parent == ancestor:
                            return candidate.path, "inherited"

        base = self._common_base(name, candidates)
        if base:
            return base, "virtual"

        return None, "ambiguous"

    def _common_base(self, name: str, candidates: list[ProcInfo]) -> str | None:
        chains = [self.ancestors(c.parent) for c in candidates if c.parent]
        if not chains:
            return None
        common = (
            set.intersection(*(set(chain) for chain in chains[1:]))
            if len(chains) > 1
            else set(chains[0])
        )
        for ancestor in chains[0]:
            if ancestor in common:
                return self._lookup_member(ancestor, name)
        return None


def _declared_type(signature: str | None, name: str) -> str | None:
    """Extract ``/mob/living`` from ``var/mob/living/target = null``."""
    if not signature:
        return None
    match = _VAR_DECL_RE.match(signature)
    if not match:
        return None
    parts = [part for part in match.group(1).split("/") if part]
    while parts and parts[0] in _VAR_MODIFIERS:
        parts.pop(0)
    if len(parts) <= 1:
        # Either no type at all (`var/name`) or only modifiers.
        return None
    if parts[-1] == name:
        parts.pop()
    if not parts:
        return None
    return "/" + "/".join(parts)


def resolve_all(conn: sqlite3.Connection) -> dict[str, int]:
    """Resolve every stored call edge. Returns counts by resolution kind."""
    resolver = Resolver(conn)
    # Synthetic signal edges (emission → handler) are derived from the whole
    # index; drop and rebuild them so repeated passes stay idempotent.
    conn.execute("DELETE FROM calls WHERE synthetic = 1")
    rows = conn.execute(
        "SELECT id, callee_raw, caller_symbol_id, file_id, kind, line FROM calls"
    ).fetchall()

    updates: list[tuple[str | None, str, int]] = []
    counts: dict[str, int] = defaultdict(int)

    for row in rows:
        caller_id = row["caller_symbol_id"]
        caller_path = resolver.procs_by_id.get(caller_id) if caller_id is not None else None

        path, resolution = resolver.resolve(
            row["callee_raw"], caller_path, int(row["file_id"]), line=int(row["line"])
        )
        # Signal and callback edges keep their invocation kind as the
        # resolution, so async and signal-linked procs are identifiable in
        # the stats instead of hiding among `macro`/`unresolved`.
        if path and row["kind"] in ("signal", "callback"):
            resolution = row["kind"]
        counts[resolution] += 1
        updates.append((path, resolution, int(row["id"])))

    conn.executemany("UPDATE calls SET callee_path = ?, resolution = ? WHERE id = ?", updates)
    linked = _link_signal_emissions(conn, resolver)
    counts["signal"] = counts.get("signal", 0) + linked
    conn.commit()
    return dict(counts)


# Resolutions that name a real proc: synthetic signal edges are only built to
# these. `virtual`/`declared`/`ambiguous` are name-based guesses — fanning them
# out to every emission of the signal would create false edges.
_CONFIDENT_RESOLUTIONS = frozenset(
    {"exact", "inherited", "global", "receiver", "unique", "file-local"}
)


def _signal_aliases(conn: sqlite3.Connection) -> tuple[dict[str, str], dict[str, str]]:
    """Map signal keys both ways via ``#define COMSIG_X "comsig_x"``.

    Returns ``(value -> name, name -> value)`` so an emission written as the
    macro name reaches handlers registered with the string literal and vice
    versa.
    """
    value_to_name: dict[str, str] = {}
    name_to_value: dict[str, str] = {}
    for row in conn.execute("SELECT name, value FROM defines"):
        value = (row["value"] or "").strip()
        if len(value) >= 2 and value.startswith('"') and value.endswith('"'):
            inner = value[1:-1]
            value_to_name[inner] = row["name"]
            name_to_value.setdefault(row["name"], inner)
    return value_to_name, name_to_value


def _link_signal_emissions(conn: sqlite3.Connection, resolver: Resolver) -> int:
    """Resolve signal handler targets and connect emissions to them.

    A ``SEND_SIGNAL(target, COMSIG_X)`` call site cannot name its handlers: they
    live wherever ``RegisterSignal(*, COMSIG_X, PROC_REF(handler))`` ran. Both
    facts are in the ``signals`` table, so each emission gets a synthetic call
    edge to every handler registered for the same signal constant. That is
    what makes ``callers``/``impact``/``ci`` reach signal handlers.

    Two deliberate approximations: emissions at file/global scope (no caller
    symbol) get no edge, and repeated emissions of the same signal inside one
    proc collapse to a single edge. Linking is repo-global per constant — a
    signal shared by unrelated types over-approximates reachability; the
    ``synthetic`` flag on the edge marks it as derived, not a direct call.
    """
    conn.execute("UPDATE signals SET handler_path = NULL WHERE handler_path IS NOT NULL")
    value_to_name, name_to_value = _signal_aliases(conn)
    handlers_by_signal: dict[str, set[str]] = defaultdict(set)
    handler_updates: list[tuple[str, int]] = []
    for row in conn.execute(
        """
        SELECT s.id, s.signal, s.handler_raw, s.file_id, s.line, cs.path AS caller_path
        FROM signals s LEFT JOIN symbols cs ON cs.id = s.caller_symbol_id
        WHERE s.kind = 'register' AND s.handler_raw IS NOT NULL
        """
    ).fetchall():
        path, resolution = resolver.resolve(
            row["handler_raw"], row["caller_path"], int(row["file_id"]), line=int(row["line"])
        )
        if path and resolution in _CONFIDENT_RESOLUTIONS:
            handler_updates.append((path, int(row["id"])))
            handlers_by_signal[row["signal"]].add(path)
            # A registration written with the string value ("comsig_x") also
            # answers emissions written with the macro name (COMSIG_X).
            alias = value_to_name.get(row["signal"])
            if alias:
                handlers_by_signal[alias].add(path)
    if handler_updates:
        conn.executemany("UPDATE signals SET handler_path = ? WHERE id = ?", handler_updates)

    edges: list[store.CallRow] = []
    seen: set[tuple[int, str]] = set()
    for row in conn.execute(
        """
        SELECT s.signal, s.caller_symbol_id, s.file_id, s.line, s.col
        FROM signals s
        WHERE s.kind = 'emit' AND s.caller_symbol_id IS NOT NULL
        """
    ).fetchall():
        caller_id = int(row["caller_symbol_id"])
        signal = row["signal"]
        handlers: set[str] = set(handlers_by_signal.get(signal, ()))
        # An emission written with the macro name also matches handlers
        # registered under the string value, and vice versa.
        for alias in (name_to_value.get(signal), value_to_name.get(signal)):
            if alias:
                handlers |= handlers_by_signal.get(alias, set())
        for handler in sorted(handlers):
            key = (caller_id, handler)
            if key in seen:
                continue
            seen.add(key)
            edges.append(
                store.CallRow(
                    caller_symbol_id=caller_id,
                    file_id=int(row["file_id"]),
                    callee_raw=row["signal"],
                    callee_path=handler,
                    resolution="signal",
                    kind="signal",
                    line=int(row["line"]),
                    col=int(row["col"]),
                    synthetic=1,
                )
            )
    if edges:
        store.insert_calls(conn, edges)
    return len(edges)
