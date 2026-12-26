"""Read names, paths, spans and comments from the nodes of the syntax tree."""

from __future__ import annotations

import re

from tree_sitter import Node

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


def text_of(node: Node, source: bytes) -> str:
    return source[node.start_byte:node.end_byte].decode("utf-8", "replace")


def named_children(node: Node) -> list[Node]:
    return [child for child in node.children if child.is_named]


def first_child(node: Node, types: set[str]) -> Node | None:
    for child in named_children(node):
        if child.type in types:
            return child
    return None


def _path_node(node: Node) -> Node | None:
    for field_name in ("path", "name", "type", "target"):
        child = node.child_by_field_name(field_name)
        if child is not None:
            return child
    for child in named_children(node):
        if child.type in {"identifier", "type_path", "path", "field_expression"}:
            return child
    return None


def path_text(node: Node, source: bytes) -> str | None:
    path_node = _path_node(node)
    if path_node is None:
        return None
    text = text_of(path_node, source).strip()
    return text or None


def type_path_text(node: Node, source: bytes) -> str | None:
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
            for child in named_children(node)
            if child.type == "identifier"
        ]
        if identifiers:
            segments = [identifiers[0]]
            for previous, following in zip(identifiers, identifiers[1:]):
                between = source[previous.end_byte : following.start_byte]
                if b"/" not in between or between.strip(b"/ \t\r\n"):
                    break
                segments.append(following)
            return "/".join(text_of(child, source).strip() for child in segments)
    return path_text(node, source)


def body_node(node: Node) -> Node | None:
    for field_name in ("body", "block", "definition"):
        child = node.child_by_field_name(field_name)
        if child is not None:
            return child
    for child in named_children(node):
        if child.type == "block":
            return child
    return None


def join_path(base: str | None, raw: str) -> str:
    raw = raw.strip()
    if not raw:
        return base or ""
    if raw.startswith("/"):
        return "/" + raw.lstrip("/")
    if base:
        return f"{base.rstrip('/')}/{raw.lstrip('/')}"
    return "/" + raw.lstrip("/")


def split_owner(path: str, segment: str) -> str | None:
    marker = f"/{segment}/"
    idx = path.find(marker)
    if idx == -1:
        return None
    return path[:idx] or "/"


def doc_comment(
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


def flags_of(node: Node, source: bytes) -> str:
    text = text_of(node, source)
    head = text.split("(", 1)[0]
    flags: list[str] = []
    if re.search(r"\boverride\b", head):
        flags.append("override")
    if re.search(r"\bstatic\b", head):
        flags.append("static")
    if re.search(r"\babstract\b", head):
        flags.append("abstract")
    return ",".join(flags)


def signature_line(node: Node, source: bytes, body: Node | None, path: str) -> str:
    end = body.start_byte if body is not None else node.end_byte
    head = source[node.start_byte:end].decode("utf-8", "replace")
    idx = head.find("(")
    if idx == -1:
        return path
    params = head[idx:].strip()
    # Collapse multi-line parameter lists.
    params = re.sub(r"\s+", " ", params)
    return f"{path}{params}"


def is_prefix_form(node: Node, source: bytes) -> bool:
    """True for ``mob/Destroy()`` style nodes that declare a member on a type."""
    path_node = _path_node(node)
    if node.type in {"type_definition", "subtype_definition"}:
        # ``_path_node`` follows the ``name`` field, which the grammar can point
        # at a stray identifier from a member value (`0 SECONDS`). The
        # declaration itself starts at the first identifier.
        first = first_child(node, {"identifier"})
        if first is not None:
            path_node = first
    if path_node is None:
        return False
    for child in named_children(node):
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


def var_name(node: Node, source: bytes) -> str | None:
    assign = _find_descendant(node, ASSIGN_NODES)
    if assign is not None:
        ident = first_child(assign, {"identifier"})
        if ident is not None:
            return text_of(ident, source).strip()
    path_node = _path_node(node)
    if path_node is not None:
        text = text_of(path_node, source).strip()
        return text.rsplit("/", 1)[-1]
    return None


def declaration_start(node: Node, source: bytes) -> int:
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


def type_own_end(node: Node) -> Node | None:
    """The node that ends this type's own declaration, or None for a chain level.

    A type declared as a block ends at its last direct var member, or at the
    node itself when it has none. A chain level (the `/obj/item` in
    `/obj/item/sword/proc/hit`) has a subtype or proc as a child, and its node
    spans that child. It owns only its path segment, so it returns None.
    """
    named = named_children(node)
    members = [gc for gc in named if gc.type in VAR_NODES | ASSIGN_NODES]
    if members:
        return max(members, key=lambda gc: gc.end_byte)
    if any(gc.type == "subtype_definition" or gc.type in PROC_NODES | VERB_NODES for gc in named):
        return None
    return node


def chain_segment_end(node: Node, source: bytes) -> tuple[int, int]:
    """End byte and line of a chain level's own path segment.

    The segment ends where the earliest nested subtype or proc starts (the
    `/` before it belongs to that child, so the declaration start helper gives
    the cut point). Only called for a level that `type_own_end` returned None
    for, which always has such a child.
    """
    nested = [
        gc
        for gc in named_children(node)
        if gc.type == "subtype_definition" or gc.type in PROC_NODES | VERB_NODES
    ]
    anchor = min(nested, key=lambda gc: gc.start_byte)
    return declaration_start(anchor, source), anchor.start_point[0] + 1


def type_body_text(node: Node, source: bytes) -> str:
    """Type-level members only: var declarations and ``parent_type``.

    Nested procs and subtypes have their own symbols, so including their text
    here would duplicate the whole file under every ancestor type.
    """
    parts: list[str] = []
    for child in named_children(node):
        if child.type in {"var_definition", "var_assignment"}:
            parts.append(text_of(child, source).strip())
    return "\n".join(part for part in parts if part)


def explicit_parent(node: Node, source: bytes) -> str | None:
    """Read ``parent_type = /obj/base`` from a type's direct members."""
    for child in named_children(node):
        if child.type != "var_assignment":
            continue
        ident = first_child(child, {"identifier"})
        if ident is None or text_of(ident, source).strip() != "parent_type":
            continue
        literal = first_child(child, {"type_literal"})
        if literal is not None:
            return text_of(literal, source).strip()
    return None


def type_from_var_type(node: Node, source: bytes, name: str) -> str | None:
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
