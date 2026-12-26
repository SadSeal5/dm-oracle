"""The parts of a proc: which nodes are one, its parameters, local vars and `istype` narrowings."""

from __future__ import annotations

import re

from tree_sitter import Node

from .nodes import first_child, named_children, text_of, type_from_var_type, var_name

_CODE_HEADER_RE = re.compile(r"([\w/]+)\s*\(")
_ALL_CAPS_PROC_RE = re.compile(r"^[A-Z][A-Z0-9]*_[A-Z0-9_]*$")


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


class BlockProc:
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


def block_procs(node: Node, source: bytes) -> list[Node]:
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
    return [BlockProc(node, part) for part in parts] if len(parts) > 1 else [node]  # type: ignore[misc]


def stands_in_code(name: str, lines: list[str], index: int) -> bool:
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


def is_bogus_proc_override(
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
            stripped = text_of(gc, source).lstrip(" \t")
            if stripped and not stripped.startswith(("\n", "\r")):
                return True
    return False


def extract_params(node: Node, source: bytes, proc_path: str) -> list[tuple[str, str, str | None, int]]:
    """Extract typed proc parameters: (proc_path, name, declared_type, position)."""
    rows: list[tuple[str, str, str | None, int]] = []
    position = 0
    for child in named_children(node):
        if child.type != "proc_parameter":
            continue
        position += 1
        inline = first_child(child, {"inline_var_definition"})
        target = inline if inline is not None else child
        type_node = first_child(target, {"type"})
        name: str | None = None
        declared: str | None = None
        if type_node is not None:
            text = text_of(type_node, source).strip()
            head, sep, tail = text.rpartition("/")
            if sep and tail:
                declared = "/" + head.lstrip("/")
                name = tail
            else:
                name = text
        else:
            ident = first_child(target, {"identifier"})
            if ident is not None:
                name = text_of(ident, source).strip()
        if name:
            rows.append((proc_path, name, declared, position))
    return rows


def extract_locals(body: Node, source: bytes, proc_path: str) -> list[tuple[str, str, str | None, int]]:
    """Collect typed local variables and ``for(var/type/name in ...)`` bindings."""
    rows: list[tuple[str, str, str | None, int]] = []
    stack: list[Node] = [body]
    while stack:
        node = stack.pop()
        if node.type == "var_definition":
            name = var_name(node, source)
            if name:
                rows.append(
                    (
                        proc_path,
                        name,
                        type_from_var_type(node, source, name),
                        node.start_point[0] + 1,
                    )
                )
        elif node.type == "inline_var_definition":
            type_node = first_child(node, {"type"})
            if type_node is not None:
                text = text_of(type_node, source).strip()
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


def extract_narrowings(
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
                (child for child in named_children(node) if child.type != "block"),
                None,
            )
            block = first_child(node, {"block"})
            if condition is not None and block is not None:
                text = text_of(condition, source)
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
