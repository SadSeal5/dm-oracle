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

from . import rank, store
from .parser import (
    MACRO_BODY_FLAG,
    MACRO_BODY_PREFIX,
    PARAM_SIGNAL_RE,
    TRAIT_SIGNALS,
    VAR_MODIFIERS,
    _split_args,
    parse_source,
)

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

# Engine procs every datum/atom/mob has even when the code base never defines
# them: `..()` in `/datum/foo/New()` calls the engine's `New`. Used only for
# `..()`; a member call `loc.Enter(x)` on an `/atom` must still reach the
# `/turf/proc/Enter` override through name lookup, so these do not stop the
# receiver walk the way `BUILTIN_TYPE_PROCS` does.
ENGINE_PARENT_PROCS: dict[str, frozenset[str]] = {
    "/datum": frozenset({"Del", "New", "Read", "Topic", "Write"}),
    "/atom": frozenset({
        "Click", "Cross", "Crossed", "DblClick", "Enter", "Entered", "Exit",
        "Exited", "MouseDown", "MouseDrag", "MouseDrop", "MouseEntered",
        "MouseExited", "MouseMove", "MouseUp", "MouseWheel", "Stat",
        "Uncross", "Uncrossed",
    }),
    "/atom/movable": frozenset({"Bump", "Move"}),
    "/mob": frozenset({"Login", "Logout"}),
}

# Builtin vars with a known static type, used for receiver inference.
BUILTIN_VAR_TYPES = {
    "client": "/client",
    "loc": "/atom",
    "contents": "/list",
    "vars": "/list",
    "args": "/list",
    "verbs": "/list",
    "overlays": "/list",
    "underlays": "/list",
    "vis_contents": "/list",
    "vis_locs": "/list",
    "locs": "/list",
    "images": "/list",
    "screen": "/list",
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
_VAR_MODIFIERS = VAR_MODIFIERS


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
        # Global vars by name (`var/global/datum/foo/x` at file scope, or one
        # declared by a macro such as `SUBSYSTEM_DEF(tgui)` -> `SStgui`).
        self.global_vars: dict[str, str] = {}
        # Procs and verbs that a macro declares next to the one its indented
        # body belongs to, such as the verb that `GAME_VERB(/client, x)` makes.
        self.macro_procs: set[str] = set()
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

        define_rows = self.conn.execute("SELECT name, value FROM defines ORDER BY id").fetchall()
        self.defines = {row["name"] for row in define_rows}
        self._load_macro_globals(define_rows)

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

    def _load_macro_globals(self, define_rows: list[sqlite3.Row]) -> None:
        """Declare the vars that top-level macro invocations expand to.

        tgstation declares its globals through macros: ``SUBSYSTEM_DEF(tgui)``
        becomes ``var/global/datum/controller/subsystem/tgui/SStgui`` and
        ``GLOBAL_DATUM_INIT(x, /datum/y, ...)`` becomes
        ``/datum/controller/global_vars/var/global/datum/y/x`` (the ``GLOB``
        datum). Without them every ``SSfoo.bar()`` and ``GLOB.x.bar()`` was a
        name-only guess. The expansion uses the indexed ``#define`` bodies, so
        nothing about these macros is hard-coded. A macro whose expansion ends
        in a type path (``SUBSYSTEM_DEF`` ends in
        ``/datum/controller/subsystem/tgui``) owns its indented body, so the
        typed vars declared there become vars of that type.
        """
        try:
            macro_rows = self.conn.execute(
                "SELECT name, args, body_vars FROM macro_calls ORDER BY id"
            ).fetchall()
        except sqlite3.OperationalError:  # an index without the table
            return
        if not macro_rows:
            return
        macros = _MacroTable(define_rows)
        for row in macro_rows:
            expanded = macros.expand(row["name"], row["args"])
            if not expanded:
                continue
            self.macro_procs.update(_expanded_procs(expanded))
            for owner, name, declared in _expanded_var_decls(expanded):
                if owner is None:
                    self.global_vars.setdefault(name, declared)
                else:
                    self.var_types[owner].setdefault(name, declared)
            body_vars = row["body_vars"] or ""
            tail = _TRAILING_TYPE_PATH.search(expanded)
            if body_vars and tail:
                owner = tail.group(1)
                for pair in body_vars.split(","):
                    name, _, declared = pair.partition(":")
                    if name and declared:
                        self.var_types[owner].setdefault(name, declared)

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
            if candidate in self.procs_by_path or candidate in self.macro_procs:
                return candidate
        return None

    def _var_type(self, type_path: str | None, name: str, builtin: bool = True) -> str | None:
        for ancestor in self.ancestors(type_path):
            declared = self.var_types.get(ancestor, {}).get(name)
            if declared:
                return declared
        return BUILTIN_VAR_TYPES.get(name) if builtin else None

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
        if head == "global" and len(parts) > 1:
            # `global.x` names the global var even when a type var shadows it.
            parts = parts[1:]
            current = self.global_vars.get(parts[0])
        elif head == "src":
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
                current = self._var_type(owner, head, builtin=False)
            if not current:
                current = self.global_vars.get(head)
            if not current:
                current = BUILTIN_VAR_TYPES.get(head)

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
        path, resolution = self._resolve(callee_raw, caller_path, file_id, line)
        if path in self.macro_procs and path not in self.procs_by_path:
            # It exists, and no symbol in the index stands for it.
            resolution = "declared"
        return path, resolution

    def _resolve(
        self,
        callee_raw: str,
        caller_path: str | None,
        file_id: int | None,
        line: int | None,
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
                chain = self.ancestors(info.parent)
                for ancestor in chain[1:]:
                    candidate = self._lookup_member(ancestor, info.name, prefer=prefer)
                    if candidate:
                        return candidate, "inherited"
                # No code defines it further up: `..()` in `/datum/x/New()`
                # runs the engine's own `New`.
                for ancestor in chain:
                    if info.name in BUILTIN_TYPE_PROCS.get(
                        ancestor, ()
                    ) or info.name in ENGINE_PARENT_PROCS.get(ancestor, ()):
                        return None, "builtin"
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
        if global_path in self.procs_by_path or global_path in self.macro_procs:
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


# `(a, b) body`; the last parameter may be variadic (`args...` or `...`).
_MACRO_PARAMS = re.compile(
    r"^\(\s*((?:[A-Za-z_]\w*\s*,\s*)*(?:[A-Za-z_]\w*(?:\s*\.\.\.)?|\.\.\.))?\s*\)\s*(.*)$", re.S
)
_IDENT = re.compile(r"[A-Za-z_]\w*")
_INVOCATION = re.compile(r"(?<![\w/])([A-Za-z_]\w*)\s*\(")
_PASTE = re.compile(r"\s*##\s*")
_VAR_IN_EXPANSION = re.compile(r"(?<![\w])var((?:/\w+)+)")
_PATH_BEFORE = re.compile(r"((?:/\w+)+)/$")
_TRAILING_TYPE_PATH = re.compile(r"(?:^|[\s;}])((?:/\w+)+)\s*$")
_MAX_EXPANSION_DEPTH = 8
# A proc header with no body: `/type/path/name(` up to the matching paren.
_PROC_HEADER = re.compile(r"^(?:/\w+)+\s*\(")
# `/client/verb/name(` where a declaration can start, so not `verb_path = /client/verb/name`.
_PROC_DECLARATION = re.compile(r"(?:^|[;}])\s*((?:/\w+)*/(?:proc|verb)/\w+)\s*\(")
_TYPE_PATH = re.compile(r"(?:/[A-Za-z_]\w*){2,}")


class _MacroTable:
    """Just enough of the C preprocessor to expand declaration macros.

    Function-like ``#define`` bodies are stored as ``(X, Y) body``. Expansion
    substitutes the parameters (a variadic last one, ``args...``, takes the
    remaining arguments), pastes ``##`` and expands nested invocations of
    other function-like macros, up to a fixed depth. Anything it cannot match
    (wrong arity) is left as text: the result is only scanned for
    declarations, so an unexpanded call costs nothing.
    """

    def __init__(self, define_rows: list[sqlite3.Row]) -> None:
        self.functions: dict[str, tuple[list[str], str, bool]] = {}
        for row in define_rows:
            value = row["value"] or ""
            match = _MACRO_PARAMS.match(value)
            if match is None or row["name"] in self.functions:
                continue
            params = [p.strip() for p in (match.group(1) or "").split(",") if p.strip()]
            variadic = bool(params) and params[-1].endswith("...")
            if variadic:
                params[-1] = params[-1][:-3].strip() or "__VA_ARGS__"
            self.functions[row["name"]] = (params, match.group(2), variadic)

    def expand(self, name: str, args: str, depth: int = 0, active: frozenset[str] = frozenset()) -> str | None:
        macro = self.functions.get(name)
        if macro is None or depth > _MAX_EXPANSION_DEPTH or name in active:
            return None
        params, body, variadic = macro
        values = _split_args(f"({args})") if args.strip() else []
        if variadic and len(values) >= len(params) - 1:
            # The variadic parameter takes the rest, commas included.
            rest = values[len(params) - 1:]
            values = values[:len(params) - 1] + [", ".join(v for v in rest if v)]
        if len(values) != len(params):
            return None
        mapping = dict(zip(params, values))
        text = _IDENT.sub(lambda m: mapping.get(m.group(0), m.group(0)), body)
        text = _PASTE.sub("", text)
        return self._expand_nested(text, depth + 1, active | {name})

    def _expand_nested(self, text: str, depth: int, active: frozenset[str]) -> str:
        out: list[str] = []
        pos = 0
        for match in _INVOCATION.finditer(text):
            if match.start() < pos or match.group(1) not in self.functions:
                continue
            close = _matching_paren(text, match.end() - 1)
            if close is None:
                continue
            expanded = self.expand(match.group(1), text[match.end():close], depth, active)
            if expanded is None:
                continue
            out.append(text[pos:match.start()])
            out.append(expanded)
            pos = close + 1
        out.append(text[pos:])
        return "".join(out)


def _matching_paren(text: str, open_index: int) -> int | None:
    depth = 0
    quote: str | None = None
    index = open_index
    while index < len(text):
        char = text[index]
        if quote is not None:
            if char == "\\":
                index += 1
            elif char == quote:
                quote = None
        elif char in {'"', "'"}:
            quote = char
        elif char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
            if depth == 0:
                return index
        index += 1
    return None


def _expanded_var_decls(text: str) -> list[tuple[str | None, str, str]]:
    """``(owner, name, type)`` for each typed ``var/`` in an expansion.

    ``owner`` is the type path written before ``/var/`` (``None`` for a bare
    ``var/global/...``, a global var). Untyped declarations are skipped.
    """
    decls: list[tuple[str | None, str, str]] = []
    for match in _VAR_IN_EXPANSION.finditer(text):
        segments = [part for part in match.group(1).split("/") if part]
        if not segments:
            continue
        name = segments[-1]
        declared = _declared_type("var/" + "/".join(segments), name)
        if not declared:
            continue
        before = _PATH_BEFORE.search(text, 0, match.start())
        owner = before.group(1) if before else None
        decls.append((owner, name, declared))
    return decls


def _expanded_procs(text: str) -> set[str]:
    """The procs and verbs an expansion declares with a body of its own."""
    found = set()
    for match in _PROC_DECLARATION.finditer(text):
        close = _matching_paren(text, match.end() - 1)
        if close is not None and text[close + 1 :].lstrip().startswith("{"):
            found.add(match.group(1))
    return found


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


@dataclass(frozen=True)
class MacroProc:
    """The proc or type that a macro invocation declares, as the parser would index it."""

    kind: str
    path: str
    name: str
    parent: str | None
    params: tuple[tuple[str, str | None, int], ...]


def _trailing_declaration(expanded: str) -> str:
    """What an expansion ends with, after its last top-level ``;`` or ``}``.

    ``ADMIN_VERB(game_panel, ...)`` expands to a type block, a verb with a
    braced body and finally ``/datum/admin_verb/game_panel/__avd_do_verb(client/user,
    list/structured_args)`` with no body: the macro's indented lines are that
    proc's body. ``SUBSYSTEM_DEF(air)`` ends with the type path
    ``/datum/controller/subsystem/air``, and the lines below it are its vars.
    """
    depth = 0
    quote: str | None = None
    start = 0
    index = 0
    while index < len(expanded):
        char = expanded[index]
        if quote is not None:
            if char == "\\":
                index += 1
            elif char == quote:
                quote = None
        elif char in {'"', "'"}:
            quote = char
        elif char in "({[":
            depth += 1
        elif char in ")}]":
            depth = max(0, depth - 1)
            if char == "}" and depth == 0:
                start = index + 1
        elif char == ";" and depth == 0:
            start = index + 1
        index += 1
    return expanded[start:].strip()


class MacroProcs:
    """Which proc or type a top-level macro invocation with an indented body declares.

    The expansion comes from the indexed ``#define`` bodies; the header it ends
    with is run through the parser so the path, kind and params are exactly
    what an ordinary declaration of that proc would get
    (``/datum/admin_verb/x/__avd_do_verb(client/user)`` becomes
    ``/datum/admin_verb/x/proc/__avd_do_verb`` with ``user`` a ``/client``).
    """

    def __init__(self, define_rows: list[sqlite3.Row]) -> None:
        self.macros = _MacroTable(define_rows)
        self._cache: dict[tuple[str, str], MacroProc | None] = {}

    @classmethod
    def from_index(cls, conn: sqlite3.Connection) -> MacroProcs:
        return cls(conn.execute("SELECT name, value FROM defines ORDER BY id").fetchall())

    def target(self, name: str, args: str) -> MacroProc | None:
        key = (name, args)
        if key not in self._cache:
            self._cache[key] = self._target(name, args)
        return self._cache[key]

    def _target(self, name: str, args: str) -> MacroProc | None:
        expanded = self.macros.expand(name, args)
        header = _trailing_declaration(expanded) if expanded else ""
        if _TYPE_PATH.fullmatch(header):
            parent, _, last = header.rpartition("/")
            return MacroProc("type", header, last, parent, ())
        match = _PROC_HEADER.match(header)
        if match is None or _matching_paren(header, match.end() - 1) != len(header) - 1:
            return None
        parsed = parse_source(f"{header}\n\treturn\n".encode("utf-8", "replace"), "<macro>")
        procs = [s for s in parsed.symbols if s.kind in ("proc", "verb")]
        if len(procs) != 1 or procs[0].path.startswith(MACRO_BODY_PREFIX):
            return None
        proc = procs[0]
        params = tuple(
            (pname, ptype, position)
            for proc_path, pname, ptype, position in parsed.params
            if proc_path == proc.path
        )
        return MacroProc(proc.kind, proc.path, proc.name, proc.parent, params)


def materialize_macro_procs(
    conn: sqlite3.Connection, lost_types: set[str] | None = None
) -> dict[str, int]:
    """Give each macro body the proc or type its macro declares, or drop it.

    The parser indexes the indented body of a top-level macro call under a
    provisional path (``/__macro__/NAME/LINE``, flag ``macro``), so the calls,
    locals and narrowings inside it already have an owner. Which proc it is
    depends on ``#define`` bodies from other files, so it is decided here,
    over the whole index, on every resolve: a changed ``#define`` renames the
    procs again. The body of ``SUBSYSTEM_DEF(air)`` is a type instead, and the
    vars in it become that type's vars. A body whose macro ends in neither
    (``GLOBAL_LIST_INIT``, an unknown macro) is dropped and its calls lose
    their caller, as before. *lost_types* receives the types that a changed
    ``#define`` no longer declares.
    """
    rows = conn.execute(
        "SELECT id, file_id, path, kind, start_line, end_line, end_byte - start_byte AS span "
        "FROM symbols WHERE flags = ?",
        (MACRO_BODY_FLAG,),
    ).fetchall()
    stats = {"macro_procs": 0, "macro_types": 0, "macro_renamed": 0, "macro_dropped": 0}
    if not rows:
        return stats
    invocations: dict[tuple[int, int], tuple[str, str]] = {}
    for row in conn.execute("SELECT file_id, line, name, args FROM macro_calls ORDER BY id DESC"):
        invocations[(int(row["file_id"]), int(row["line"]))] = (row["name"], row["args"])
    procs = MacroProcs.from_index(conn)
    has_trigram_trigger = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'trigger' AND name = ?",
        (store.PATH_TRIGRAM_TRIGGER_NAMES[0],),
    ).fetchone() is not None

    def rename(symbol_id: int, old: str, kind: str, path: str, name: str, parent: str | None) -> None:
        conn.execute(
            "UPDATE symbols SET kind = ?, path = ?, name = ?, parent = ? WHERE id = ?",
            (kind, path, name, parent, symbol_id),
        )
        if has_trigram_trigger:
            # The trigram index follows inserts and deletes only.
            conn.execute(
                "INSERT INTO symbols_path_tri(symbols_path_tri, rowid, path) VALUES ('delete', ?, ?)",
                (symbol_id, old),
            )
            conn.execute(
                "INSERT INTO symbols_path_tri(rowid, path) VALUES (?, ?)", (symbol_id, path)
            )
        fts = conn.execute(
            "SELECT signature, doc, body FROM symbols_fts WHERE rowid = ?", (symbol_id,)
        ).fetchone()
        if fts is not None:
            conn.execute("DELETE FROM symbols_fts WHERE rowid = ?", (symbol_id,))
            store.insert_fts(conn, symbol_id, path, name, fts["signature"], fts["doc"], fts["body"])
        rank.rename_symbol(conn, symbol_id, name, parent)

    retyped_files: set[int] = set()
    for row in rows:
        symbol_id, file_id, old = int(row["id"]), int(row["file_id"]), row["path"]
        lines = (int(row["start_line"]), int(row["end_line"]))
        invocation = invocations.get((file_id, lines[0]))
        target = procs.target(*invocation) if invocation else None
        if lost_types is not None and row["kind"] == "type" and (target is None or target.path != old):
            lost_types.add(old)
        if target is None:
            _drop_macro_vars(conn, file_id, old, lines)
            _drop_macro_body(conn, symbol_id, file_id, old)
            stats["macro_dropped"] += 1
            continue
        stats["macro_types" if target.kind == "type" else "macro_procs"] += 1
        if target.path == old and target.kind == row["kind"]:
            continue
        stats["macro_renamed"] += 1
        rename(symbol_id, old, target.kind, target.path, target.name, target.parent)
        if target.kind == "type":
            retyped_files.add(file_id)
            _forget_macro_proc(conn, symbol_id, file_id, old)
            for var in _macro_vars(conn, file_id, old, lines):
                path = f"{target.path}/var/{var['name']}"
                rename(int(var["id"]), var["path"], "var", path, var["name"], target.path)
            for table, column in (("type_declarations", "path"), ("inherits", "child")):
                conn.execute(f"DELETE FROM {table} WHERE file_id = ? AND {column} = ?", (file_id, old))
            conn.execute(
                "INSERT OR REPLACE INTO type_declarations(path, file_id, span) VALUES (?, ?, ?)",
                (target.path, file_id, int(row["span"])),
            )
            if target.parent:
                store.insert_inherits(conn, file_id, [(target.path, target.parent, 0)])
            continue
        _drop_macro_vars(conn, file_id, old, lines)
        conn.execute("DELETE FROM params WHERE file_id = ? AND proc_path = ?", (file_id, old))
        store.insert_params(
            conn, file_id, [(target.path, pname, ptype, pos) for pname, ptype, pos in target.params]
        )
        conn.execute(
            "UPDATE locals SET proc_path = ? WHERE file_id = ? AND proc_path = ? "
            "AND line BETWEEN ? AND ?",
            (target.path, file_id, old, *lines),
        )
        conn.execute(
            "UPDATE narrowings SET proc_path = ? WHERE file_id = ? AND proc_path = ? "
            "AND start_line BETWEEN ? AND ?",
            (target.path, file_id, old, *lines),
        )
    # A type's name and doc are part of the search rows of the procs on it.
    for file_id in sorted(retyped_files):
        rank.reindex_file(conn, file_id)
    if stats["macro_renamed"] or stats["macro_dropped"]:
        store.set_meta(conn, "embeddings_dirty", "1")
    return stats


def _macro_vars(
    conn: sqlite3.Connection, file_id: int, owner: str, lines: tuple[int, int]
) -> list[sqlite3.Row]:
    """The vars recorded inside the macro body *owner* that spans *lines*."""
    return conn.execute(
        "SELECT id, path, name FROM symbols WHERE parent = ? AND file_id = ? AND kind = 'var' "
        "AND start_line BETWEEN ? AND ?",
        (owner, file_id, *lines),
    ).fetchall()


def _drop_macro_vars(
    conn: sqlite3.Connection, file_id: int, owner: str, lines: tuple[int, int]
) -> None:
    """Delete the vars of a body that is not a type: in a proc they are locals."""
    ids = [(int(row["id"]),) for row in _macro_vars(conn, file_id, owner, lines)]
    conn.executemany("DELETE FROM symbols_fts WHERE rowid = ?", ids)
    conn.executemany("DELETE FROM symbols WHERE id = ?", ids)


def _forget_macro_proc(conn: sqlite3.Connection, symbol_id: int, file_id: int, path: str) -> None:
    """Detach what a macro body owns only when it is a proc."""
    conn.execute("UPDATE calls SET caller_symbol_id = NULL WHERE caller_symbol_id = ?", (symbol_id,))
    conn.execute("UPDATE signals SET caller_symbol_id = NULL WHERE caller_symbol_id = ?", (symbol_id,))
    for table in ("params", "locals", "narrowings"):
        conn.execute(f"DELETE FROM {table} WHERE file_id = ? AND proc_path = ?", (file_id, path))


def _drop_macro_body(conn: sqlite3.Connection, symbol_id: int, file_id: int, path: str) -> None:
    # Calls and signals cascade with their caller symbol: detach them first,
    # so the body's calls stay in the graph as they were before it was indexed.
    _forget_macro_proc(conn, symbol_id, file_id, path)
    conn.execute("DELETE FROM symbols_fts WHERE rowid = ?", (symbol_id,))
    conn.execute("DELETE FROM symbols WHERE id = ?", (symbol_id,))


def resolve_all(conn: sqlite3.Connection, commit: bool = True) -> dict[str, int]:
    """Resolve every stored call edge. Returns counts by resolution kind.

    The indexer passes ``commit=False`` so resolution lands in the same
    transaction as the file writes it resolves.
    """
    materialize_macro_procs(conn)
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
    if commit:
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


# A signal argument with one fixed value: a constant, a literal or a type path.
_FIXED_SIGNAL_ARG_RE = re.compile(r'^(?:[A-Z][A-Z0-9_]*|"[^"\[]*"|-?[\d.]+|/[\w/]+)$')


def _same_signal_args(left: str, right: str, values: dict[str, str]) -> bool:
    """Whether two argument lists of one signal macro can name the same signal.

    ``COMSIG_MOB_EMOTED("flip")`` never reaches a handler of
    ``COMSIG_MOB_EMOTED("spin")``. A variable can hold any value, so
    ``COMSIG_MOB_EMOTED(emote.key)`` reaches both.
    """
    pairs = zip(_split_args(f"({left})"), _split_args(f"({right})"))
    for a, b in pairs:
        if a == b or not (_FIXED_SIGNAL_ARG_RE.match(a) and _FIXED_SIGNAL_ARG_RE.match(b)):
            continue
        if values.get(a, a.strip('"')) != values.get(b, b.strip('"')):
            return False
    return True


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
    A signal macro with an argument (``COMSIG_ATOM_TOOL_ACT(tool)``) is linked
    by macro name, minus the pairs whose arguments are fixed and differ. Trait
    signals link only on the same argument: a few procs listen to a trait held
    in a variable, and thousands of calls change some trait.
    """
    conn.execute("UPDATE signals SET handler_path = NULL WHERE handler_path IS NOT NULL")
    value_to_name, name_to_value = _signal_aliases(conn)
    handlers_by_signal: dict[str, set[str]] = defaultdict(set)
    # Signal macros with an argument: macro name -> {(argument text, handler)}.
    param_handlers: dict[str, set[tuple[str, str]]] = defaultdict(set)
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
            param = PARAM_SIGNAL_RE.match(row["signal"])
            if param:
                param_handlers[param.group(1)].add((param.group(2), path))
                continue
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
        param = PARAM_SIGNAL_RE.match(signal)
        if param:
            macro, sent = param.groups()
            handlers |= {
                path
                for args, path in param_handlers.get(macro, ())
                if args == sent
                or (macro not in TRAIT_SIGNALS and _same_signal_args(sent, args, name_to_value))
            }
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
