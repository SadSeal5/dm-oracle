"""DreamMaker (.dm) parsing built on the SpacemanDMM tree-sitter grammar.

The grammar is intentionally permissive: SS13 codebases contain a lot of
preprocessor trickery and legacy syntax. The parser therefore extracts what
it can and never raises on a single bad file.

Grammar notes (tree-sitter-dm 0.26):

* ``type_definition`` / ``subtype_definition`` declare one path segment each.
  ``/obj/item`` is ``type_definition(obj)`` containing ``subtype_definition(item)``.
* ``mob/Destroy()`` is a *prefix form*: ``type_definition(mob)`` whose member
  child starts on the same line as the type path. It declares a proc on
  ``/mob``, not a new type.
* ``var_definition`` wraps a ``var_assignment`` holding the identifier.
* ``proc_override`` is a proc without the ``proc/`` prefix.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from pathlib import Path

import tree_sitter_dm
from tree_sitter import Language, Node, Parser

from .recover import parse_trees

_LANGUAGE: Language | None = None

TYPE_NODES = {"type_definition", "subtype_definition"}
PROC_NODES = {"proc_definition", "proc_declaration", "proc_override", "proc_statement"}
VAR_NODES = {"var_definition"}
ASSIGN_NODES = {"var_assignment"}
VERB_NODES = {"verb_definition", "verb_declaration"}
INCLUDE_NODES = {"preproc_include"}
CALL_NODES = {"call_expression"}
NEW_NODES = {"new_expression"}

MEMBER_NODES = PROC_NODES | VAR_NODES | VERB_NODES | ASSIGN_NODES
# Words between `var/` and the type path that are not part of the type:
# `var/static/list/x` is a `/list`. `private`/`protected` come from the
# SpacemanDMM access macros below.
VAR_MODIFIERS = frozenset(
    {"static", "const", "tmp", "global", "final", "atomic", "private", "protected"}
)
# SpacemanDMM's access-control macros: `VAR_FINAL/mob/living/owner` declares a
# var, but the grammar cannot know that and parses it as a type path, so the
# var vanished and a bogus `/datum/x/VAR_FINAL/mob/living/owner` type took its
# place (766 such types on tgstation). Before parsing, each is rewritten to the
# lower-case form, which is the same length (`VAR_FINAL` -> `var/final`), so
# every byte offset and line number still matches the file on disk.
_VAR_ACCESS_MACRO = re.compile(rb"(?m)^([ \t]*)VAR_(FINAL|PRIVATE|PROTECTED)(?=/)")

# A proc header at column 0 whose type path has seven or more segments. The
# grammar loses the body of such a proc: the proc keeps only its header line, or
# disappears, sometimes together with the procs after it. The segments between
# the root and the proc are captured so `_shorten_deep_headers` can join them.
_PATH_SEGMENT = rb"(?!(?:proc|verb|var)\b)\w+"
_DEEP_PROC_HEADER = re.compile(
    rb"(?m)^(/" + _PATH_SEGMENT + rb"/)"
    rb"((?:" + _PATH_SEGMENT + rb"/){5,}" + _PATH_SEGMENT + rb")"
    rb"(?=/(?:(?:proc|verb)/)?\w+[ \t]*\()"
)


def _shorten_deep_headers(source: bytes) -> bytes:
    """*source* with the inner slashes of deep proc headers replaced by ``_``.

    ``/obj/a/b/c/d/e/f/Destroy()`` is parsed as ``/obj/a_b_c_d_e_f/Destroy()``,
    which the grammar handles. Only the parser sees this text. The length does
    not change, so every node offset is valid in the real source, and names are
    read from there: the joined identifier reads back as ``a/b/c/d/e/f``.
    """
    return _DEEP_PROC_HEADER.sub(lambda m: m.group(1) + m.group(2).replace(b"/", b"_"), source)


# `#define NAME value` and `#define NAME(params) value`. The name is a C-style
# identifier; the parameter list cannot contain parentheses.
_DEFINE_LINE = re.compile(r"^\s*#define\s+([A-Za-z_]\w*)(\(([^()]*)\))?\s*(.*)$")
_CODE_HEADER_RE = re.compile(r"([\w/]+)\s*\(")
_ALL_CAPS_PROC_RE = re.compile(r"^[A-Z][A-Z0-9]*_[A-Z0-9_]*$")

PROC_SEGMENT = "proc"
VAR_SEGMENT = "var"
VERB_SEGMENT = "verb"

# The body of a top-level macro call (`ADMIN_VERB(...)` and its indented
# lines) is indexed as a provisional proc under this prefix and flag until the
# resolver knows which proc the macro declares (see `_record_macro_body`).
MACRO_BODY_PREFIX = "/__macro__/"
MACRO_BODY_FLAG = "macro"
# A type that no file declares on a line of its own, only through its procs
# (see `indexer._sync_implicit_types`).
IMPLICIT_TYPE_FLAG = "implicit"


def language() -> Language:
    global _LANGUAGE
    if _LANGUAGE is None:
        try:
            _LANGUAGE = Language(tree_sitter_dm.language())
        except TypeError:  # older tree-sitter API
            _LANGUAGE = Language(tree_sitter_dm.language(), "dm")
    return _LANGUAGE


def make_parser() -> Parser:
    try:
        return Parser(language())
    except TypeError:  # older tree-sitter API
        parser = Parser()
        parser.set_language(language())
        return parser


@dataclass
class ParsedSymbol:
    kind: str
    path: str
    name: str
    parent: str | None
    signature: str | None
    start_line: int
    end_line: int
    start_byte: int
    end_byte: int
    flags: str = ""
    doc: str | None = None
    body_hash: str | None = None
    body: str = ""
    node: Node | None = field(default=None, repr=False)


@dataclass
class ParsedCall:
    callee_raw: str
    kind: str
    line: int
    col: int
    caller_path: str | None


@dataclass
class ParsedSignal:
    """A signal registration or emission inside a proc body."""

    kind: str  # 'register' | 'emit'
    signal: str
    target_raw: str | None
    handler_raw: str | None  # a resolvable callee target, when the handler is static
    line: int
    col: int
    caller_path: str | None


@dataclass
class ParsedFile:
    path: str
    source: bytes
    symbols: list[ParsedSymbol] = field(default_factory=list)
    calls: list[ParsedCall] = field(default_factory=list)
    defines: list[tuple[str, str | None, int]] = field(default_factory=list)
    includes: list[str] = field(default_factory=list)
    params: list[tuple[str, str, str | None, int]] = field(default_factory=list)
    locals: list[tuple[str, str, str | None, int]] = field(default_factory=list)
    inherits: list[tuple[str, str, int]] = field(default_factory=list)
    signals: list[ParsedSignal] = field(default_factory=list)
    narrowings: list[tuple[str, str, str, int, int]] = field(default_factory=list)
    # Top-level macro invocations: (name, argument text, line, body vars).
    # `SUBSYSTEM_DEF(tgui)` and `GLOBAL_DATUM_INIT(x, /type, ...)` declare
    # globals only once expanded with defines from other files, so the
    # resolver expands them; body vars are `name:/type` pairs, comma-joined,
    # for the typed `var/` lines of the macro's indented body.
    macro_calls: list[tuple[str, str, int, str]] = field(default_factory=list)
    error: str | None = None
    # Parser-internal: type paths already declared in this file, so an
    # implicit re-declaration (a prefix-form proc on the same type) does not
    # add a competing inheritance edge. Not stored in the index.
    declared_types: set[str] = field(default_factory=set, repr=False)

    @property
    def loc(self) -> int:
        return self.source.count(b"\n") + 1


def _text(node: Node, source: bytes) -> str:
    return source[node.start_byte:node.end_byte].decode("utf-8", "replace")


def _named_children(node: Node) -> list[Node]:
    return [child for child in node.children if child.is_named]


def _first_child_of_type(node: Node, types: set[str]) -> Node | None:
    for child in _named_children(node):
        if child.type in types:
            return child
    return None


def _path_node(node: Node) -> Node | None:
    for field_name in ("path", "name", "type", "target"):
        child = node.child_by_field_name(field_name)
        if child is not None:
            return child
    for child in _named_children(node):
        if child.type in {"identifier", "type_path", "path", "field_expression"}:
            return child
    return None


def _path_text(node: Node, source: bytes) -> str | None:
    path_node = _path_node(node)
    if path_node is None:
        return None
    text = _text(path_node, source).strip()
    return text or None


def _type_path_text(node: Node, source: bytes) -> str | None:
    """Raw path of a type node.

    A type with a body is a chain of nested ``subtype_definition`` nodes, so
    each level only owns one segment. A type *without* a body is flattened by
    the grammar into sibling identifiers (``/obj/empty`` -> ``obj``, ``empty``)
    and the ``name`` field points at the last one; joining them keeps the
    prefix instead of indexing the type as ``/empty``.

    The grammar also attaches a *stray* identifier to the type node when a
    member value ends in a bare macro: ``cooldown_time = 0 SECONDS`` makes
    ``SECONDS`` the ``name`` field of the enclosing subtype. Joining every
    identifier would invent a ``/SECONDS`` subtype and attribute the rest of
    the body to it, so only identifiers that are separated by nothing but
    ``/`` are treated as path segments.
    """
    if node.type in {"type_definition", "subtype_definition"}:
        identifiers = [
            child
            for child in _named_children(node)
            if child.type == "identifier"
        ]
        if identifiers:
            segments = [identifiers[0]]
            for previous, following in zip(identifiers, identifiers[1:]):
                between = source[previous.end_byte : following.start_byte]
                if b"/" not in between or between.strip(b"/ \t\r\n"):
                    break
                segments.append(following)
            return "/".join(_text(child, source).strip() for child in segments)
    return _path_text(node, source)


def _body_node(node: Node) -> Node | None:
    for field_name in ("body", "block", "definition"):
        child = node.child_by_field_name(field_name)
        if child is not None:
            return child
    for child in _named_children(node):
        if child.type == "block":
            return child
    return None


def _join_path(base: str | None, raw: str) -> str:
    raw = raw.strip()
    if not raw:
        return base or ""
    if raw.startswith("/"):
        return "/" + raw.lstrip("/")
    if base:
        return f"{base.rstrip('/')}/{raw.lstrip('/')}"
    return "/" + raw.lstrip("/")


def _split_owner(path: str, segment: str) -> str | None:
    marker = f"/{segment}/"
    idx = path.find(marker)
    if idx == -1:
        return None
    return path[:idx] or "/"


def _doc_comment(
    source: bytes,
    start_line: int,
    lines: list[str] | None = None,
) -> str | None:
    """The comment block directly above *start_line*, if any.

    Handles `///` runs and `/* ... */` blocks, single- or multi-line. A blank
    line ends the block: a comment separated from the definition is not its
    doc. A trailing `/* ... */` on a code line is not a doc comment either.
    """
    # Decoding the whole file per symbol is quadratic on large files; callers
    # that walk a tree pass the lines they already decoded.
    if lines is None:
        lines = source.decode("utf-8", "replace").splitlines()
    idx = start_line - 2  # 0-based line above the definition
    collected: list[str] = []
    in_block = False
    while idx >= 0:
        stripped = lines[idx].strip()
        if in_block:
            if stripped.startswith("/*"):
                collected.append(stripped[2:].strip())
                break
            collected.append(stripped.lstrip("*").strip())
            idx -= 1
            continue
        if not stripped:
            # The comment must be adjacent; a blank line ends the block.
            break
        if stripped.endswith("*/"):
            body = stripped[:-2].strip()
            if "/*" in body:
                before, _sep, after = body.partition("/*")
                if before.strip():
                    # `code /* note */` is a trailing comment, not a doc.
                    break
                collected.append(after.strip())
                break
            if body:
                collected.append(body.lstrip("*").strip())
            in_block = True
            idx -= 1
            continue
        if stripped.startswith("//"):
            collected.append(stripped.lstrip("/").strip())
            idx -= 1
            continue
        break
    if not collected:
        return None
    return "\n".join(reversed(collected)).strip() or None


def _flags(node: Node, source: bytes) -> str:
    text = _text(node, source)
    head = text.split("(", 1)[0]
    flags: list[str] = []
    if re.search(r"\boverride\b", head):
        flags.append("override")
    if re.search(r"\bstatic\b", head):
        flags.append("static")
    if re.search(r"\babstract\b", head):
        flags.append("abstract")
    return ",".join(flags)


def _signature(node: Node, source: bytes, body: Node | None, path: str) -> str:
    end = body.start_byte if body is not None else node.end_byte
    head = source[node.start_byte:end].decode("utf-8", "replace")
    idx = head.find("(")
    if idx == -1:
        return path
    params = head[idx:].strip()
    # Collapse multi-line parameter lists.
    params = re.sub(r"\s+", " ", params)
    return f"{path}{params}"


def _is_prefix_form(node: Node, source: bytes) -> bool:
    """True for ``mob/Destroy()`` style nodes that declare a member on a type."""
    path_node = _path_node(node)
    if node.type in {"type_definition", "subtype_definition"}:
        # ``_path_node`` follows the ``name`` field, which the grammar can point
        # at a stray identifier from a member value (`0 SECONDS`). The
        # declaration itself starts at the first identifier.
        first = _first_child_of_type(node, {"identifier"})
        if first is not None:
            path_node = first
    if path_node is None:
        return False
    for child in _named_children(node):
        if child.type in MEMBER_NODES and child.start_point[0] == path_node.start_point[0]:
            return True
    return False


def _find_descendant(node: Node, types: set[str]) -> Node | None:
    stack = [node]
    while stack:
        current = stack.pop()
        if current.type in types:
            return current
        stack.extend(reversed(current.children))
    return None


def _var_name(node: Node, source: bytes) -> str | None:
    assign = _find_descendant(node, ASSIGN_NODES)
    if assign is not None:
        ident = _first_child_of_type(assign, {"identifier"})
        if ident is not None:
            return _text(ident, source).strip()
    path_node = _path_node(node)
    if path_node is not None:
        text = _text(path_node, source).strip()
        return text.rsplit("/", 1)[-1]
    return None


def _declaration_start(node: Node, source: bytes) -> int:
    """First byte of the type path a node belongs to.

    The grammar splits ``/obj/a/b`` into a chain of nodes, each owning one
    segment, and leaves the leading ``/`` as a sibling token. A symbol span has
    to cover the whole declaration: slicing from the node's own start yields
    ``b`` instead of ``/obj/a/b``, which turns an inserted subtype into a
    member of its parent.
    """
    start = node.start_byte
    if start > 0 and source[start - 1 : start] == b"/":
        return start - 1
    return start


def _proc_header_text(node: Node, source: bytes, body: Node | None) -> str:
    end = body.start_byte if body is not None else node.end_byte
    start = node.start_byte
    comment_spans = [
        (child.start_byte, child.end_byte)
        for child in node.children
        if child.type == "comment" and child.start_byte < end
    ]
    if not comment_spans:
        return source[start:end].decode("utf-8", "replace")
    parts: list[bytes] = []
    cursor = start
    for c_start, c_end in comment_spans:
        if c_start > cursor:
            parts.append(source[cursor:c_start])
        cursor = max(cursor, min(c_end, end))
    if cursor < end:
        parts.append(source[cursor:end])
    return b"".join(parts).decode("utf-8", "replace")


def _unbalanced_parens(text: str) -> bool:
    depth = 0
    quote: str | None = None
    escaped = False
    for ch in text:
        if quote is not None:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == quote:
                quote = None
            continue
        if ch in {'"', "'"}:
            quote = ch
        elif ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth < 0:
                return True
    return depth != 0


class _BlockProc:
    """One proc of a `proc` block. Reads like the node the grammar has for a proc of its own."""

    def __init__(self, block: Node, children: list[Node]) -> None:
        self.type = block.type
        self.children = children
        # A comment after the body belongs to whatever comes next.
        last = next(child for child in reversed(children) if child.type != "comment")
        self.start_byte, self.start_point = children[0].start_byte, children[0].start_point
        self.end_byte, self.end_point = last.end_byte, last.end_point
        self.has_error = any(child.has_error for child in children)

    def child_by_field_name(self, name: str) -> Node | None:
        return self.children[0] if name == "name" else None


def _block_procs(node: Node, source: bytes) -> list[Node]:
    """The procs of one declaration.

    `proc` on a line of its own can stand above any number of indented procs.
    The grammar makes one node of that block, with a name, parameters and a
    body for each of them in a row.
    """
    parts: list[list[Node]] = []
    for index, child in enumerate(node.children):
        if (
            child.type == "identifier"
            and node.field_name_for_child(index) == "name"
            and source[child.end_byte :].lstrip(b" \t")[:1] == b"("
        ):
            parts.append([])
        if parts:
            parts[-1].append(child)
    return [_BlockProc(node, part) for part in parts] if len(parts) > 1 else [node]  # type: ignore[misc]


def _stands_in_code(name: str, lines: list[str], index: int) -> bool:
    """Whether `name(` starts the line *index* and stands below a proc header or an `if (...)`, so that it is a call.

    A type holds its members, and its line has no parentheses. After a syntax
    it does not know, the grammar can take the rest of a body for definitions.
    """
    start = lines[index].lstrip()
    indent = lines[index].removesuffix(start)
    if not indent or not start.startswith(f"{name}("):
        return False
    for line in reversed(lines[:index]):
        code = line.lstrip()
        above = line[: len(line) - len(code)]
        if code and not code.startswith(("#", "/*", "//", "*")) and len(above) < len(indent):
            header = _CODE_HEADER_RE.match(code)
            return bool(header and indent.startswith(above) and not _ALL_CAPS_PROC_RE.match(header[1]))
    return False


def _is_bogus_proc_override(
    node: Node,
    source: bytes,
    name: str,
    body: Node | None,
    body_text: str,
    current_type: str | None,
) -> bool:
    if node.type != "proc_override":
        return False
    if current_type is None:
        return True
    if _ALL_CAPS_PROC_RE.match(name) and (not body_text.strip() or node.has_error):
        return True
    header = _proc_header_text(node, source, body)
    if "(" not in header or _unbalanced_parens(header):
        return True
    header_line = node.start_point[0]
    for gc in node.children:
        if gc.type == "ERROR" and gc.start_point[0] == header_line:
            stripped = _text(gc, source).lstrip(" \t")
            if stripped and not stripped.startswith(("\n", "\r")):
                return True
    return False


def _record_proc(
    node: Node,
    source: bytes,
    current_type: str | None,
    out: ParsedFile,
    proc_paths: dict[int, str],
    lines: list[str],
    depth: int,
) -> None:
    """Record one proc or verb, with its parameters, locals and everything in its body."""
    raw = _path_text(node, source)
    if not raw:
        return
    name = raw.rsplit("/", 1)[-1]
    name = name.split("(", 1)[0].strip()
    if not name:
        return
    body = _body_node(node)
    body_text = _text(body, source) if body else ""
    if _is_bogus_proc_override(node, source, name, body, body_text, current_type) or _stands_in_code(
        name, lines, node.start_point[0]
    ):
        return
    is_verb = node.type in VERB_NODES
    kind = "verb" if is_verb else "proc"
    segment = VERB_SEGMENT if is_verb else PROC_SEGMENT
    if current_type:
        path = _join_path(current_type, f"{segment}/{name}")
    else:
        path = f"/{segment}/{name}"
    symbol = ParsedSymbol(
        kind=kind,
        path=path,
        name=name,
        parent=_split_owner(path, segment) or current_type,
        signature=_signature(node, source, body, path),
        start_line=node.start_point[0] + 1,
        end_line=node.end_point[0] + 1,
        start_byte=node.start_byte,
        end_byte=node.end_byte,
        flags=_flags(node, source),
        doc=_doc_comment(source, node.start_point[0] + 1, lines),
        body=body_text,
        node=node,
    )
    symbol.body_hash = hashlib.sha1(
        symbol.body.encode("utf-8", "replace")
    ).hexdigest()
    out.symbols.append(symbol)
    proc_paths[node.start_byte] = path
    if isinstance(node, _BlockProc):
        # A call looks for its proc among the nodes around it, and the node of the block holds several.
        proc_paths.update((child.start_byte, path) for child in node.children)
    out.params.extend(_extract_params(node, source, path))
    if body is not None:
        out.locals.extend(_extract_locals(body, source, path))
        out.narrowings.extend(_extract_narrowings(body, source, path))
    _walk(node, source, current_type, out, proc_paths, lines, depth + 1, True)


def _walk(
    node: Node,
    source: bytes,
    current_type: str | None,
    out: ParsedFile,
    proc_paths: dict[int, str],
    lines: list[str],
    depth: int = 0,
    in_proc: bool = False,
    decl_start: int | None = None,
    children_override: list[Node] | None = None,
) -> None:
    if depth > 32:
        return

    for child in (children_override if children_override is not None else _named_children(node)):
        ntype = child.type

        if ntype in TYPE_NODES:
            # A type cannot be declared inside a proc body; if the grammar ever
            # produces one there, indexing it under the proc's owner would
            # invent a path.
            if in_proc:
                continue
            raw = _type_path_text(child, source)
            if not raw:
                continue
            first_ident = _first_child_of_type(child, {"identifier"})
            header_line = first_ident.start_point[0] if first_ident is not None else child.start_point[0]
            same_line_chain = [
                gc
                for gc in _named_children(child)
                if gc.start_point[0] == header_line
                and (gc.type == "subtype_definition" or gc.type in MEMBER_NODES)
            ]
            # Broken path fragments (e.g. `/turf/...` wrapped in ERROR on the header
            # line) lack a clean chain child and attach unrelated siblings below.
            if not same_line_chain and any(
                gc.type == "ERROR" and gc.start_point[0] == header_line
                for gc in child.children
            ):
                continue

            path = _join_path(current_type, raw)
            prefix = _is_prefix_form(child, source)
            body = _body_node(child)
            # Type bodies are not wrapped in a `block` node: their members are
            # direct children of the type node. Capture the var declarations so
            # type-level defaults are searchable and comparable across forks.
            body_text = _text(body, source) if body else _type_body_text(child, source)

            # Every node in a path chain starts at its own segment; a
            # declaration's span starts at the first one (and at the `/`
            # before it for an absolute path).
            start = (
                decl_start
                if decl_start is not None
                and decl_start < child.start_byte
                and node.start_point[0] == child.start_point[0]
                else _declaration_start(child, source)
            )

            # `/obj/item/thing` is a chain of nested nodes. The outermost one
            # only holds the root segment (`obj`); emitting it would add a
            # bogus `/obj` symbol for every declaration in the repository.
            # Intermediate levels are real implicit types in DM, so they stay.
            is_root_segment = child.type == "type_definition" and (
                _first_child_of_type(child, {"subtype_definition"}) is not None
            )

            parent_type = _add_joined_levels(child, source, current_type, out, lines, start)

            if not prefix and not is_root_segment:
                own_end = _type_own_end(child)
                if own_end is None:
                    # A chain level: its node also spans the subtype or proc it
                    # leads to. Dedupe keeps the largest span, so that span
                    # would win over the real declaration. End the span where
                    # the next segment begins instead, so it covers only the
                    # path up to this level.
                    span_end_byte, span_end_line = _chain_segment_end(child, source)
                else:
                    span_end_byte = own_end.end_byte
                    span_end_line = own_end.end_point[0] + 1
                symbol = ParsedSymbol(
                    kind="type",
                    path=path,
                    name=path.rstrip("/").rsplit("/", 1)[-1] or path,
                    parent=parent_type,
                    signature=None,
                    start_line=child.start_point[0] + 1,
                    end_line=span_end_line,
                    start_byte=start,
                    end_byte=span_end_byte,
                    doc=_doc_comment(source, child.start_point[0] + 1, lines),
                    body=body_text,
                    node=child,
                )
                symbol.body_hash = hashlib.sha1(
                    symbol.body.encode("utf-8", "replace")
                ).hexdigest()
                out.symbols.append(symbol)

                explicit = _explicit_parent(child, source)
                if explicit:
                    out.inherits.append((path, explicit, 1))
                else:
                    parent_path = path.rstrip("/").rsplit("/", 1)[0]
                    if parent_path and parent_path != path:
                        out.inherits.append((path, parent_path, 0))
                out.declared_types.add(path)
            elif prefix and parent_type and not is_root_segment and path not in out.declared_types:
                # A prefix-form chain (`/obj/item/shield/attack_self()`) still
                # declares an implicit subtype: without the inheritance edge,
                # the type is invisible to family-based queries even though
                # the proc on it is indexed. A type that this file already
                # declared keeps its original (possibly explicit) parent.
                out.inherits.append((path, parent_type, 0))
                out.declared_types.add(path)

            _walk(
                child,
                source,
                path,
                out,
                proc_paths,
                lines,
                depth + 1,
                in_proc,
                start,
                children_override=same_line_chain if same_line_chain else None,
            )
            continue

        if ntype in PROC_NODES or ntype in VERB_NODES:
            if in_proc:
                # DM has no nested procs; a proc node inside a body is a
                # grammar artefact, not a declaration.
                continue
            for proc in _block_procs(child, source):
                _record_proc(proc, source, current_type, out, proc_paths, lines, depth)
            continue

        if ntype in VAR_NODES:
            # A `var/...` inside a proc body is a local. `_extract_locals`
            # records it against its proc; indexing it as a type member would
            # put every local variable on the owner type.
            if in_proc:
                continue
            name = _var_name(child, source)
            if not name:
                continue
            path = _join_path(current_type, f"{VAR_SEGMENT}/{name}")
            out.symbols.append(
                ParsedSymbol(
                    kind="var",
                    path=path,
                    name=name,
                    parent=_split_owner(path, VAR_SEGMENT) or current_type,
                    signature=_text(child, source).strip().split("\n", 1)[0][:240],
                    start_line=child.start_point[0] + 1,
                    end_line=child.end_point[0] + 1,
                    start_byte=child.start_byte,
                    end_byte=child.end_byte,
                    flags=_flags(child, source),
                    doc=_doc_comment(source, child.start_point[0] + 1, lines),
                    body_hash=_var_hash(child, source),
                )
            )
            continue

        if ntype in ASSIGN_NODES and current_type:
            if in_proc:
                continue
            ident = _first_child_of_type(child, {"identifier"})
            if ident is None:
                continue
            out.symbols.append(
                _assigned_var(child, _text(ident, source).strip(), current_type, source)
            )
            continue

        if ntype in INCLUDE_NODES:
            match = re.search(r'[<"]([^>"]+)[>"]', _text(child, source))
            if match:
                out.includes.append(match.group(1))
            continue

        if ntype == "preproc_call":
            # A macro invocation with a body: `SUBSYSTEM_DEF(x)` followed by
            # its assignments, `ADMIN_VERB(...)` followed by its body. The
            # grammar puts that body in a `block` child. Without descending
            # into it, every `#define` and declaration after a multi-line
            # macro call is lost — `code/__DEFINES/food.dm` lost 261 of its
            # 285 lines to one `DEFINE_BITFIELD(...)` call.
            block = _first_child_of_type(child, {"block"})
            if current_type is None and not in_proc:
                _record_macro_call(child, block, source, out)
                if block is not None and block.named_child_count:
                    _record_macro_body(child, block, source, out, proc_paths, lines)
            if block is not None:
                # The body behaves like a proc body: bare vars and assignments
                # there belong to the macro expansion, not to the enclosing
                # type, so they must not become `/var/name` symbols.
                _walk(block, source, current_type, out, proc_paths, lines, depth + 1, True)
            continue

        if ntype == "ERROR":
            # A mis-parsed region still contains real nodes: `#define` lines
            # around a construct the grammar cannot handle end up as
            # `preproc_def` children of an ERROR node. Descending with
            # `in_proc=True` recovers the defines without indexing the
            # fragments as types, procs or vars.
            _walk(child, source, current_type, out, proc_paths, lines, depth + 1, True)
            continue

        if ntype in {"block", "preproc_if", "preproc_ifdef", "preproc_else", "preproc_elif"}:
            _walk(child, source, current_type, out, proc_paths, lines, depth + 1, in_proc)


# The characters that can change what `_blank_block_comments` keeps: a quote
# opens a string, `/` may start a comment. Inside a string only a backslash
# or the closing quote matter. Everything between them is copied in one slice.
_COMMENT_SPECIAL = re.compile(r"[\"'/]")
_STRING_SPECIAL = {'"': re.compile(r'[\\"]'), "'": re.compile(r"[\\']")}


def _blank_block_comments(text: str) -> list[str]:
    """Return *text* as lines with block comments and line comments removed.

    Line numbering is preserved so a recovered define keeps its real line.
    Quotes are tracked so `/*` or `//` inside a string literal stays intact,
    and `//` stops line scanning so `//***` banners cannot start block comments
    and trailing comments do not pollute `#define` values. A string does not
    continue onto the next line; a block comment does.
    """
    out: list[str] = []
    in_block = False
    for line in text.splitlines():
        pieces: list[str] = []
        index = 0
        size = len(line)
        quote: str | None = None
        while index < size:
            if in_block:
                end = line.find("*/", index)
                if end == -1:
                    break
                in_block = False
                index = end + 2
                continue
            if quote is not None:
                match = _STRING_SPECIAL[quote].search(line, index)
                if match is None:
                    pieces.append(line[index:])
                    break
                stop = match.start()
                if line[stop] == "\\":
                    # The backslash and the character it escapes are copied.
                    pieces.append(line[index:stop + 2])
                    index = stop + 2
                else:
                    pieces.append(line[index:stop + 1])
                    quote = None
                    index = stop + 1
                continue
            match = _COMMENT_SPECIAL.search(line, index)
            if match is None:
                pieces.append(line[index:])
                break
            stop = match.start()
            pieces.append(line[index:stop])
            char = line[stop]
            if char != "/":
                quote = char
                pieces.append(char)
                index = stop + 1
            elif line.startswith("//", stop):
                break
            elif line.startswith("/*", stop):
                in_block = True
                index = stop + 2
            else:
                pieces.append(char)
                index = stop + 1
        out.append("".join(pieces))
    return out


def _scan_defines(text: str) -> list[tuple[str, str | None, int]]:
    """Collect `#define` directives from the text.

    The grammar is not a reliable source for these: it nests consecutive
    defines inside each other, drops defines that sit inside a mis-parsed
    expression, and turns some multi-line defines into ERROR nodes. On a 7.5k
    file fork that lost 445 of 6,857 defines, including `IS_EDIBLE`,
    `MC_AVERAGE` and `QUEUE_SMOOTH`. `#define` is line-oriented, so a text scan
    is exact; block comments are blanked first so a commented-out define is not
    indexed, and a trailing `\\` joins the continuation lines.
    """
    lines = _blank_block_comments(text)
    defines: list[tuple[str, str | None, int]] = []
    index = 0
    while index < len(lines):
        line = lines[index]
        match = _DEFINE_LINE.match(line)
        if match is None:
            index += 1
            continue
        name = match.group(1)
        params = match.group(3)
        value = match.group(4).rstrip()
        line_number = index + 1
        # A `\` continuation belongs to the same directive, even when the
        # following line starts with `#define`.
        while value.endswith("\\") and index + 1 < len(lines):
            index += 1
            value = value[:-1].rstrip() + " " + lines[index].strip()
        value = value.strip() or None
        if params is not None:
            value = f"({params}) {value or ''}".strip()
        defines.append((name, value, line_number))
        index += 1
    return defines


def _assigned_var(node: Node, name: str, owner: str, source: bytes) -> ParsedSymbol:
    """The symbol of a type member such as `name = "torch"`, which sets an inherited var."""
    return ParsedSymbol(
        kind="var",
        path=_join_path(owner, f"{VAR_SEGMENT}/{name}"),
        name=name,
        parent=owner,
        signature=_text(node, source).strip().split("\n", 1)[0][:240],
        start_line=node.start_point[0] + 1,
        end_line=node.end_point[0] + 1,
        start_byte=node.start_byte,
        end_byte=node.end_byte,
        flags="assignment",
        body_hash=_var_hash(node, source),
    )


def _record_macro_call(node: Node, block: Node | None, source: bytes, out: ParsedFile) -> None:
    name_node = _first_child_of_type(node, {"identifier"})
    args_node = _first_child_of_type(node, {"argument_list"})
    if name_node is None or args_node is None:
        return
    args = _text(args_node, source).strip()
    if args.startswith("(") and args.endswith(")"):
        args = args[1:-1]
    body_vars: list[str] = []
    for member in _named_children(block) if block is not None else ():
        if member.type != "var_definition":
            continue
        var_name = _var_name(member, source)
        declared = _type_from_var_type(member, source, var_name) if var_name else None
        if var_name and declared:
            body_vars.append(f"{var_name}:{declared}")
    out.macro_calls.append(
        (_text(name_node, source), args, node.start_point[0] + 1, ",".join(body_vars))
    )


def macro_body_path(name: str, line: int) -> str:
    """The provisional path of the macro body that starts on *line*."""
    return f"{MACRO_BODY_PREFIX}{name}/{line}"


def _record_macro_body(
    node: Node,
    block: Node,
    source: bytes,
    out: ParsedFile,
    proc_paths: dict[int, str],
    lines: list[str],
) -> None:
    """Index the indented body of a top-level macro call as a provisional proc.

    `ADMIN_VERB(game_panel, ...)` expands to a proc header and the indented
    lines below it are that proc's body, but which proc it is depends on a
    `#define` that usually lives in another file. The body is recorded here
    under a provisional path (flag `macro`) so its calls, locals and
    narrowings have an owner; once the whole index is known, the resolver
    expands the macro and either renames the symbol to the proc or type the
    expansion declares or drops it (`resolve.materialize_macro_procs`).

    `SUBSYSTEM_DEF(air)` ends in a type path instead, and its body holds that
    type's vars. They are recorded too, as members of the provisional path, and
    go when it turns out to be a proc.
    """
    name_node = _first_child_of_type(node, {"identifier"})
    if name_node is None or _first_child_of_type(node, {"argument_list"}) is None:
        return
    name = _text(name_node, source)
    line = node.start_point[0] + 1
    path = macro_body_path(name, line)
    body_text = _text(block, source)
    head = source[node.start_byte:block.start_byte].decode("utf-8", "replace")
    symbol = ParsedSymbol(
        kind="proc",
        path=path,
        name=name,
        parent=None,
        # The invocation as written: it carries the verb's name, description
        # and category, which is what someone searching for it types.
        signature=re.sub(r"\s+", " ", head).strip()[:240],
        start_line=line,
        end_line=block.end_point[0] + 1,
        start_byte=node.start_byte,
        end_byte=block.end_byte,
        flags=MACRO_BODY_FLAG,
        doc=_doc_comment(source, line, lines),
        body=body_text,
        node=node,
    )
    symbol.body_hash = hashlib.sha1(body_text.encode("utf-8", "replace")).hexdigest()
    out.symbols.append(symbol)
    # Keyed by the block, not the call: a call at byte 0 of the file would
    # share its start with the root node and claim every call in the file.
    proc_paths[block.start_byte] = path
    for member in _named_children(block):
        if member.type in VAR_NODES:
            _walk(block, source, path, out, proc_paths, lines, children_override=[member])
        elif member.type == "assignment_expression":
            target = member.child_by_field_name("left") or member.children[0]
            if target.type == "identifier":
                out.symbols.append(_assigned_var(member, _text(target, source), path, source))
    out.locals.extend(_extract_locals(block, source, path))
    out.narrowings.extend(_extract_narrowings(block, source, path))


def _type_own_end(node: Node) -> Node | None:
    """The node that ends this type's own declaration, or None for a chain level.

    A type declared as a block ends at its last direct var member, or at the
    node itself when it has none. A chain level (the `/obj/item` in
    `/obj/item/sword/proc/hit`) has a subtype or proc as a child, and its node
    spans that child. It owns only its path segment, so it returns None.
    """
    named = _named_children(node)
    members = [gc for gc in named if gc.type in VAR_NODES | ASSIGN_NODES]
    if members:
        return max(members, key=lambda gc: gc.end_byte)
    if any(gc.type == "subtype_definition" or gc.type in PROC_NODES | VERB_NODES for gc in named):
        return None
    return node


def _chain_segment_end(node: Node, source: bytes) -> tuple[int, int]:
    """End byte and line of a chain level's own path segment.

    The segment ends where the earliest nested subtype or proc starts (the
    `/` before it belongs to that child, so the declaration start helper gives
    the cut point). Only called for a level that `_type_own_end` returned None
    for, which always has such a child.
    """
    nested = [
        gc
        for gc in _named_children(node)
        if gc.type == "subtype_definition" or gc.type in PROC_NODES | VERB_NODES
    ]
    anchor = min(nested, key=lambda gc: gc.start_byte)
    return _declaration_start(anchor, source), anchor.start_point[0] + 1


def _var_hash(node: Node, source: bytes) -> str:
    """SHA-1 of a var declaration's full text, so a changed default is visible."""
    return hashlib.sha1(_text(node, source).strip().encode("utf-8", "replace")).hexdigest()


def _type_body_text(node: Node, source: bytes) -> str:
    """Type-level members only: var declarations and ``parent_type``.

    Nested procs and subtypes have their own symbols, so including their text
    here would duplicate the whole file under every ancestor type.
    """
    parts: list[str] = []
    for child in _named_children(node):
        if child.type in {"var_definition", "var_assignment"}:
            parts.append(_text(child, source).strip())
    return "\n".join(part for part in parts if part)


def _add_joined_levels(
    node: Node,
    source: bytes,
    current_type: str | None,
    out: ParsedFile,
    lines: list[str],
    start: int,
) -> str | None:
    """Index the levels inside a path segment joined by `_shorten_deep_headers`.

    The grammar gives an ordinary chain one node per level, and each level above
    the last becomes an implicit type. A joined segment is one node, so its
    levels are added here. Returns the parent of the last level, which is
    *current_type* when the segment was not joined.
    """
    ident = _first_child_of_type(node, {"identifier"})
    if ident is None or b"/" not in source[ident.start_byte : ident.end_byte]:
        return current_type
    line = node.start_point[0] + 1
    end = ident.start_byte
    parent = current_type
    for segment in _text(ident, source).split("/")[:-1]:
        end += len(segment.encode("utf-8"))
        path = _join_path(parent, segment)
        out.symbols.append(
            ParsedSymbol(
                kind="type",
                path=path,
                name=segment,
                parent=parent,
                signature=None,
                start_line=line,
                end_line=line,
                start_byte=start,
                end_byte=end,
                doc=_doc_comment(source, line, lines),
                body="",
                body_hash=hashlib.sha1(b"").hexdigest(),
                node=node,
            )
        )
        if parent:
            out.inherits.append((path, parent, 0))
        out.declared_types.add(path)
        parent = path
        end += 1  # the slash
    return parent


def _explicit_parent(node: Node, source: bytes) -> str | None:
    """Read ``parent_type = /obj/base`` from a type's direct members."""
    for child in _named_children(node):
        if child.type != "var_assignment":
            continue
        ident = _first_child_of_type(child, {"identifier"})
        if ident is None or _text(ident, source).strip() != "parent_type":
            continue
        literal = _first_child_of_type(child, {"type_literal"})
        if literal is not None:
            return _text(literal, source).strip()
    return None


def _extract_params(node: Node, source: bytes, proc_path: str) -> list[tuple[str, str, str | None, int]]:
    """Extract typed proc parameters: (proc_path, name, declared_type, position)."""
    rows: list[tuple[str, str, str | None, int]] = []
    position = 0
    for child in _named_children(node):
        if child.type != "proc_parameter":
            continue
        position += 1
        inline = _first_child_of_type(child, {"inline_var_definition"})
        target = inline if inline is not None else child
        type_node = _first_child_of_type(target, {"type"})
        name: str | None = None
        declared: str | None = None
        if type_node is not None:
            text = _text(type_node, source).strip()
            head, sep, tail = text.rpartition("/")
            if sep and tail:
                declared = "/" + head.lstrip("/")
                name = tail
            else:
                name = text
        else:
            ident = _first_child_of_type(target, {"identifier"})
            if ident is not None:
                name = _text(ident, source).strip()
        if name:
            rows.append((proc_path, name, declared, position))
    return rows


def _type_from_var_type(node: Node, source: bytes, name: str) -> str | None:
    """Extract ``/mob/living`` from a local ``var/mob/living/target`` node.

    A modifier wraps the type: ``var/static/mob/living/target`` is
    ``var_definition -> var_modifier -> var_type``, so the type has to be
    searched for rather than read from the direct child.
    """
    var_type = _find_descendant(node, {"var_type"})
    if var_type is None:
        return None
    assign = _find_descendant(var_type, ASSIGN_NODES)
    end = assign.start_byte if assign is not None else var_type.end_byte
    text = source[var_type.start_byte:end].decode("utf-8", "replace").strip().rstrip("/")
    if assign is None:
        # Without an assignment node the name is still part of the text. With
        # one, the name lives inside it: `var/obj/item/item = x` slices to
        # `obj/item`, whose last segment must not be cut as if it were the
        # name, or the local is typed as `/obj`.
        if text == name:
            return None
        if text.endswith("/" + name):
            text = text[: -(len(name) + 1)]
    parts = [part for part in text.split("/") if part]
    while parts and parts[0] in VAR_MODIFIERS:
        parts.pop(0)
    if not parts:
        return None
    return "/" + "/".join(parts)


def _extract_locals(body: Node, source: bytes, proc_path: str) -> list[tuple[str, str, str | None, int]]:
    """Collect typed local variables and ``for(var/type/name in ...)`` bindings."""
    rows: list[tuple[str, str, str | None, int]] = []
    stack: list[Node] = [body]
    while stack:
        node = stack.pop()
        if node.type == "var_definition":
            name = _var_name(node, source)
            if name:
                rows.append(
                    (
                        proc_path,
                        name,
                        _type_from_var_type(node, source, name),
                        node.start_point[0] + 1,
                    )
                )
        elif node.type == "inline_var_definition":
            type_node = _first_child_of_type(node, {"type"})
            if type_node is not None:
                text = _text(type_node, source).strip()
                head, sep, tail = text.rpartition("/")
                if sep and tail:
                    rows.append((proc_path, tail, "/" + head.lstrip("/"), node.start_point[0] + 1))
        stack.extend(node.children)
    return rows


# `if(istype(var, /type))` — a positive istype test narrows the variable inside
# the block. `!istype` (with or without a space) and `||` invalidate the
# narrowing, so they are skipped.
_ISTYPE_NARROW_RE = re.compile(
    r"(?<![!\w])istype\(\s*([A-Za-z_]\w*)\s*,\s*(/[A-Za-z0-9_/]+)"
)
_NEGATED_ISTYPE_RE = re.compile(r"!\s*istype\s*\(", re.IGNORECASE)


def _extract_narrowings(
    body: Node, source: bytes, proc_path: str
) -> list[tuple[str, str, str, int, int]]:
    """Record ``istype`` narrowings: (proc_path, var, type, start_line, end_line).

    The narrowing holds for the whole ``if`` block (line range of the block
    node), which is the scope the resolver uses when a member call on the
    variable is resolved. ``else`` blocks are excluded: the check failed there.
    """
    rows: list[tuple[str, str, str, int, int]] = []
    stack: list[Node] = [body]
    while stack:
        node = stack.pop()
        if node.type == "if_statement":
            condition = next(
                (child for child in _named_children(node) if child.type != "block"),
                None,
            )
            block = _first_child_of_type(node, {"block"})
            if condition is not None and block is not None:
                text = _text(condition, source)
                if "||" not in text and not _NEGATED_ISTYPE_RE.search(text):
                    for match in _ISTYPE_NARROW_RE.finditer(text):
                        rows.append(
                            (
                                proc_path,
                                match.group(1),
                                match.group(2),
                                block.start_point[0] + 1,
                                block.end_point[0] + 1,
                            )
                        )
        stack.extend(node.children)
    return rows


def _strip_call_args(text: str) -> str:
    """Drop ``(...)`` groups from a call target.

    A chained call is nested: ``user.get_item().attack_self()`` has the inner
    call inside the outer target, so the raw text would be
    ``user.get_item().attack_self``. Removing the arguments keeps the path
    segments and turns ``MACRO(arg)`` into the macro name it really is.
    """
    out: list[str] = []
    depth = 0
    for char in text:
        if char == "(":
            depth += 1
        elif char == ")":
            depth = max(0, depth - 1)
        elif depth == 0:
            out.append(char)
    return "".join(out).strip()


# --- Signal / callback handler extraction -----------------------------------
#
# SS13 codebases invoke procs indirectly everywhere: signal handlers
# (RegisterSignal), callbacks (CALLBACK/addtimer) and async invokes. The raw
# call target stops at the macro, which hides the real callee from the call
# graph. These helpers turn the handler argument back into a callee_raw the
# resolver already understands (bare name = implicit src chain, ``recv.name``
# = receiver inference, ``/x/proc/name`` = explicit path).

_TYPE_PROC_REF_RE = re.compile(
    r"\bTYPE_PROC_REF\(\s*(/?[\w/]+?)\s*,\s*([A-Za-z_]\w*)\s*\)", re.IGNORECASE
)
_GLOBAL_PROC_REF_RE = re.compile(r"\bGLOBAL_PROC_REF\(\s*([A-Za-z_]\w*)\s*\)", re.IGNORECASE)
_PROC_REF_RE = re.compile(r"\bPROC_REF\(\s*([A-Za-z_]\w*)\s*\)", re.IGNORECASE)
_DOT_PROC_RE = re.compile(r"^\s*\.\s*([A-Za-z_]\w*)\s*$")
_STR_PROC_RE = re.compile(r'^\s*"([A-Za-z_]\w*)"\s*$')
_SIGNAL_NAME_RE = re.compile(r"\b([A-Z][A-Z0-9]*(?:_[A-Z0-9]+)+)\b")
# Public alias: the same ALL_CAPS pattern is used by context packing for
# referenced-#define lookup, so the two must not drift.
ALL_CAPS_WORD_RE = _SIGNAL_NAME_RE
_QUOTED_RE = re.compile(r'"(?:\\.|[^"\\])*"')
# A signal macro with an argument: `COMSIG_ATOM_TOOL_ACT(TOOL_WELDER)`.
PARAM_SIGNAL_RE = re.compile(r"^([A-Z][A-Z0-9_]*)\s*\((.*)\)$", re.DOTALL)
_STR_SIGNAL_RE = re.compile(r'^\s*"([^"]+)"\s*$')
_IDENTIFIER_RE = re.compile(r"^[A-Za-z_]\w*$")

_REGISTER_FUNCS = {"registersignal", "registersignals"}
_EMIT_FUNCS = {"send_signal"}
# Macros that wrap SEND_SIGNAL with a fixed target and take the signal first:
# `SEND_GLOBAL_SIGNAL(COMSIG_X, ...)` is `SEND_SIGNAL(SSdcs, COMSIG_X, ...)`.
_FIXED_TARGET_EMITS = {"send_global_signal": "SSdcs", "send_transport_signal": "SStransport"}
# Changing a trait sends a signal named after it: `ADD_TRAIT(x, TRAIT_Y, src)`
# expands to `SEND_SIGNAL(x, SIGNAL_ADDTRAIT(TRAIT_Y), ...)`. `add_traits(list(...))`
# does the same for each trait in the list.
_TRAIT_EMITS = {"ADD_TRAIT": "SIGNAL_ADDTRAIT", "REMOVE_TRAIT": "SIGNAL_REMOVETRAIT"}
_TRAIT_LIST_EMITS = {"add_traits": "SIGNAL_ADDTRAIT", "remove_traits": "SIGNAL_REMOVETRAIT"}
TRAIT_SIGNALS = frozenset(_TRAIT_EMITS.values())
_CONSTANT_RE = re.compile(r"^[A-Z][A-Z0-9_]*$")
_CALLBACK_FUNCS = {"callback", "invoke", "invoke_async"}
# Pure proc references: never calls of their own, only handled by the
# enclosing RegisterSignal/CALLBACK/INVOKE node.
_PROC_REF_FUNCS = {"proc_ref", "type_proc_ref"}
_LIST_ARG_RE = re.compile(r"^\s*list\s*\((.*)\)\s*$", re.DOTALL | re.IGNORECASE)


def _with_receiver(name: str, receiver: str | None) -> str:
    """Compose the callee for a handler dispatched on *receiver*.

    ``CALLBACK(target, "proc")`` / ``CALLBACK(target, .proc)`` invoke the proc
    on *target*, so the edge must be ``target.proc`` — a bare name would
    resolve on the enclosing proc's type chain instead and create a false
    edge (which for signals then fans out to every emission).
    """
    recv = (receiver or "").strip()
    if not recv or recv == "src":
        return name
    if recv.upper() == "GLOBAL_PROC":
        return f"/proc/{name}"
    if recv.startswith("/"):
        return f"{recv.rstrip('/')}/proc/{name}"
    return f"{recv}.{name}"


def _handler_target(handler_text: str, receiver: str | None = None) -> str | None:
    """A resolvable callee target for a proc reference, or ``None``.

    ``receiver`` is the object argument of ``CALLBACK``/``INVOKE``; without one
    the handler is looked up on the enclosing proc's type chain (a bare name).
    """
    text = (handler_text or "").strip()
    if not text:
        return None

    match = _TYPE_PROC_REF_RE.search(text)
    if match:
        owner = match.group(1)
        owner = owner if owner.startswith("/") else "/" + owner
        return f"{owner.rstrip('/')}/proc/{match.group(2)}"

    match = _GLOBAL_PROC_REF_RE.search(text)
    if match:
        return f"/proc/{match.group(1)}"

    match = _PROC_REF_RE.search(text)
    if match:
        return _with_receiver(match.group(1), receiver)

    match = _DOT_PROC_RE.match(text)
    if match:
        return _with_receiver(match.group(1), receiver)

    match = _STR_PROC_RE.match(text)
    if match:
        return _with_receiver(match.group(1), receiver)

    return None


def _signal_name(arg: str) -> str | None:
    """The signal constant of a RegisterSignal/SEND_SIGNAL argument.

    Accepts the macro name (``COMSIG_X``) or a string literal
    (``"comsig_x"``); the resolver aliases the two via the ``defines`` table,
    since ``#define COMSIG_X "comsig_x"`` is the usual spelling. A macro with
    an argument (``COMSIG_ATOM_TOOL_ACT(TOOL_WELDER)``) keeps it, with the
    whitespace normalised.
    """
    text = (arg or "").strip()
    if not text:
        return None
    if _IDENTIFIER_RE.match(text):
        return text
    match = _STR_SIGNAL_RE.match(text)
    if match:
        return match.group(1)
    match = PARAM_SIGNAL_RE.match(text)
    if match and _is_balanced(match.group(2)):
        args = _split_args(f"({match.group(2)})")
        return f"{match.group(1)}({', '.join(' '.join(item.split()) for item in args)})"
    return None


def _is_balanced(text: str) -> bool:
    """False when a parenthesis closes one opened before ``text``: `a) + b(c`."""
    depth = 0
    for char in _QUOTED_RE.sub("", text):
        depth += (char == "(") - (char == ")")
        if depth < 0:
            return False
    return depth == 0


def _signal_names(arg: str) -> list[str]:
    """Extract one or more signal constants from a RegisterSignal(s) argument."""
    text = (arg or "").strip()
    if not text:
        return []
    list_match = _LIST_ARG_RE.match(text)
    if list_match:
        names: list[str] = []
        for item in _split_args(list_match.group(1)):
            name = _signal_name(item)
            if name and name not in names:
                names.append(name)
        return names
    single = _signal_name(text)
    return [single] if single else []


def _split_args(text: str) -> list[str]:
    """Split a call's argument text on top-level commas.

    Strings and nested parentheses keep their commas; DM has no
    comma operator, so depth tracking is exact enough for macro args.
    """
    inner = text.strip()
    if inner.startswith("(") and inner.endswith(")"):
        inner = inner[1:-1]
    parts: list[str] = []
    current: list[str] = []
    depth = 0
    quote: str | None = None
    escaped = False
    for char in inner:
        if quote is not None:
            current.append(char)
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == quote:
                quote = None
            continue
        if char in {'"', "'"}:
            quote = char
            current.append(char)
            continue
        if char == "(":
            depth += 1
        elif char == ")":
            depth = max(0, depth - 1)
        if char == "," and depth == 0:
            parts.append("".join(current).strip())
            current = []
            continue
        current.append(char)
    tail = "".join(current).strip()
    if tail or parts:
        parts.append(tail)
    return parts


def _call_target(node: Node, source: bytes) -> str | None:
    children = _named_children(node)
    if not children:
        return None
    first = children[0]
    if first.type == "argument_list" or first.type == "ERROR":
        return None
    target = _strip_call_args(_text(first, source))
    if not target or "\n" in target or "\r" in target:
        return None
    return target


def _add_call(
    out: ParsedFile,
    proc_paths: dict[int, str],
    seen: set[tuple[str, int, int, str | None]],
    target: str,
    kind: str,
    node: Node,
) -> None:
    line = node.start_point[0] + 1
    col = node.start_point[1] + 1
    caller_path = _enclosing_proc(node, proc_paths)
    key = (target, line, col, caller_path)
    # A call on a call result (`call(src, "x")(1)`) nests two call nodes at
    # the same position; the normalised target is identical.
    if key in seen:
        return
    seen.add(key)
    out.calls.append(
        ParsedCall(
            callee_raw=target,
            kind=kind,
            line=line,
            col=col,
            caller_path=caller_path,
        )
    )


def _record_signal(
    out: ParsedFile,
    proc_paths: dict[int, str],
    kind: str,
    signal: str,
    target_raw: str | None,
    handler_raw: str | None,
    node: Node,
) -> None:
    out.signals.append(
        ParsedSignal(
            kind=kind,
            signal=signal,
            target_raw=target_raw,
            handler_raw=handler_raw,
            line=node.start_point[0] + 1,
            col=node.start_point[1] + 1,
            caller_path=_enclosing_proc(node, proc_paths),
        )
    )


def _args_of(node: Node, source: bytes) -> list[str]:
    args_node = _first_child_of_type(node, {"argument_list"})
    if args_node is None:
        return []
    return _split_args(_text(args_node, source))


def _mark_consumed_proc_ref(
    node: Node,
    handler_idx: int,
    source: bytes,
    consumed_refs: set[tuple[int, int]],
) -> None:
    args_node = _first_child_of_type(node, {"argument_list"})
    if args_node is None:
        return
    arg_nodes = _named_children(args_node)
    if not (0 <= handler_idx < len(arg_nodes)):
        return
    stack = [arg_nodes[handler_idx]]
    while stack:
        curr = stack.pop()
        if curr.type in CALL_NODES:
            target = _call_target(curr, source)
            if target and target.rsplit(".", 1)[-1].lower().strip() == "global_proc_ref":
                consumed_refs.add((curr.start_byte, curr.end_byte))
        stack.extend(curr.children)


def _record_trait_signals(
    out: ParsedFile,
    proc_paths: dict[int, str],
    func: str,
    receiver: str | None,
    args: list[str],
    node: Node,
) -> None:
    """Record the signals that adding or removing traits sends.

    Only traits written as a constant count. A trait held in a variable would
    link its proc to the handlers of every trait.
    """
    if func in _TRAIT_EMITS:
        macro, target = _TRAIT_EMITS[func], args[0] if args else None
        traits = args[1:2]
    else:
        macro, target = _TRAIT_LIST_EMITS[func], receiver or "src"
        match = _LIST_ARG_RE.match(args[0]) if args else None
        traits = _split_args(f"({match.group(1)})") if match else []
    for trait in traits:
        if _CONSTANT_RE.match(trait):
            _record_signal(out, proc_paths, "emit", f"{macro}({trait})", target, None, node)


def _indirect(
    target: str,
    node: Node,
    source: bytes,
    out: ParsedFile,
    proc_paths: dict[int, str],
    seen: set[tuple[str, int, int, str | None]],
    consumed_refs: set[tuple[int, int]] | None = None,
) -> bool:
    """Handle indirect invocation macros. True when the node is consumed.

    Matching uses the last path segment of the target, so the member form
    ``src.RegisterSignal(...)`` is recognised next to the bare macro. In the
    member form the receiver is the object and the argument list is one item
    shorter: ``src.RegisterSignal(signal, handler)``.
    """
    if "." in target:
        recv_part, func = target.rsplit(".", 1)
        recv_part = recv_part.strip()
    else:
        recv_part, func = None, target
    lowered = func.lower().strip()
    args = _args_of(node, source)

    if lowered in _PROC_REF_FUNCS:
        # A pure proc reference: the enclosing CALLBACK/RegisterSignal (if
        # any) emits the edge, so this node is never a call of its own.
        return True

    if lowered == "global_proc_ref":
        if consumed_refs is not None and (node.start_byte, node.end_byte) in consumed_refs:
            return True
        handler = _handler_target(_text(node, source))
        if handler:
            _add_call(out, proc_paths, seen, handler, "callback", node)
        return True

    if lowered in _REGISTER_FUNCS:
        if recv_part is not None:
            target_raw = recv_part
            signals = _signal_names(args[0]) if args else []
            handler_idx = 1
        else:
            target_raw = args[0] if args else None
            signals = _signal_names(args[1]) if len(args) >= 2 else []
            handler_idx = 2
        handler_raw = _handler_target(args[handler_idx]) if len(args) > handler_idx else None
        if not signals:
            return False
        for signal in signals:
            _record_signal(out, proc_paths, "register", signal, target_raw, handler_raw, node)
        if handler_raw:
            if consumed_refs is not None:
                _mark_consumed_proc_ref(node, handler_idx, source, consumed_refs)
            _add_call(out, proc_paths, seen, handler_raw, "signal", node)
            return True
        # A dynamic handler still records the registration, but the plain
        # macro edge stays so the call site is not lost.
        return False

    if lowered in _EMIT_FUNCS:
        if recv_part is not None:
            target_raw, signal = recv_part, (_signal_name(args[0]) if args else None)
        else:
            target_raw = args[0] if args else None
            signal = _signal_name(args[1]) if len(args) >= 2 else None
        if not signal:
            return False
        _record_signal(out, proc_paths, "emit", signal, target_raw, None, node)
        return True

    if func in _TRAIT_EMITS or func in _TRAIT_LIST_EMITS:
        _record_trait_signals(out, proc_paths, func, recv_part, args, node)
        # The call itself stays: `ADD_TRAIT` is a macro, `add_traits` a proc.
        return False

    if recv_part is None and lowered in _FIXED_TARGET_EMITS:
        signal = _signal_name(args[0]) if args else None
        if not signal:
            return False
        _record_signal(
            out, proc_paths, "emit", signal, _FIXED_TARGET_EMITS[lowered], None, node
        )
        return True

    if lowered in _CALLBACK_FUNCS:
        receiver = args[0] if args else None
        handler = _handler_target(args[1] if len(args) >= 2 else "", receiver)
        if handler:
            if consumed_refs is not None:
                _mark_consumed_proc_ref(node, 1, source, consumed_refs)
            _add_call(out, proc_paths, seen, handler, "callback", node)
            return True
        return False

    return False


def collect_calls(root: Node, source: bytes, proc_paths: dict[int, str], out: ParsedFile) -> None:
    """Single pass over the tree; each call is attributed to its enclosing proc.

    Signal registrations/emissions and callback constructions are recognised
    here as well: they are the main way SS13 code invokes procs indirectly, and
    without them the call graph stops at the macro. A signal registration gets
    an edge to its handler; an emission only records the fact (the emitting proc
    is linked to the handlers at resolve time, once the whole index is known).
    """
    stack: list[Node] = [root]
    seen: set[tuple[str, int, int, str | None]] = set()
    consumed_refs: set[tuple[int, int]] = set()

    while stack:
        node = stack.pop()
        if node.type in CALL_NODES:
            target = _call_target(node, source)
            if target and not _indirect(target, node, source, out, proc_paths, seen, consumed_refs):
                _add_call(out, proc_paths, seen, target, "call", node)
        elif node.type in NEW_NODES:
            literal = _first_child_of_type(node, {"type_literal"})
            if literal is not None:
                _add_call(out, proc_paths, seen, _text(literal, source).strip(), "new", node)
        stack.extend(node.children)


def _enclosing_proc(node: Node, proc_paths: dict[int, str]) -> str | None:
    current = node.parent
    while current is not None:
        path = proc_paths.get(current.start_byte)
        if path:
            return path
        current = current.parent
    return None


def parse_source(
    source: bytes,
    rel: str = "<memory>",
    defines: dict[str, str] | None = None,
) -> ParsedFile:
    """Parse DM source that has no file on disk.

    `ci` uses this on the old side of a deletion: the diff carries the text, but
    the file is gone, so there is nothing to read.
    """
    parsed = ParsedFile(path=rel, source=source)
    if defines is not None:
        # Only the branches that the chosen build defines activate reach the parser.
        from .preprocess import blank_inactive

        text_in = source.decode("utf-8", "surrogateescape")
        source = blank_inactive(text_in, defines).encode("utf-8", "surrogateescape")
        parsed.source = source
    if b"VAR_" in source:
        source = _VAR_ACCESS_MACRO.sub(lambda m: m.group(1) + b"var/" + m.group(2).lower(), source)
        parsed.source = source
    try:
        trees = parse_trees(_shorten_deep_headers(source), make_parser().parse)
        roots = [tree.root_node for tree in trees]
        proc_paths: dict[int, str] = {}
        text = source.decode("utf-8", "replace")
        lines = text.splitlines()
        # One walk in source order: whether a type is already declared depends
        # on what came before it.
        top_level = [child for root in roots for child in _named_children(root)]
        if len(roots) > 1:
            top_level.sort(key=lambda child: child.start_byte)
        _walk(
            roots[0], source, None, parsed, proc_paths, lines, children_override=top_level
        )
        # `#define` is line-oriented and the grammar drops some of them, so the
        # text scan is the authoritative source.
        parsed.defines = _scan_defines(text)
        for root in roots:
            collect_calls(root, source, proc_paths, parsed)
    except Exception as exc:  # pragma: no cover - defensive
        parsed.error = f"{type(exc).__name__}: {exc}"
    return parsed


def parse_file(path: Path, root: Path, defines: dict[str, str] | None = None) -> ParsedFile:
    source = path.read_bytes()
    rel = path.relative_to(root).as_posix()
    return parse_source(source, rel, defines)
