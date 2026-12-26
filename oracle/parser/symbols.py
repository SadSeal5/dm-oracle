"""Walk the syntax tree and record the types, procs and vars it declares."""

from __future__ import annotations

import re

from tree_sitter import Node

from .model import MACRO_BODY_FLAG, PROC_SEGMENT, VAR_SEGMENT, VERB_SEGMENT, ParsedFile, ParsedSymbol, macro_body_path
from .nodes import (
    ASSIGN_NODES,
    INCLUDE_NODES,
    MEMBER_NODES,
    PROC_NODES,
    TYPE_NODES,
    VAR_NODES,
    VERB_NODES,
    body_node,
    chain_segment_end,
    declaration_start,
    doc_comment,
    explicit_parent,
    first_child,
    flags_of,
    is_prefix_form,
    join_path,
    named_children,
    path_text,
    signature_line,
    split_owner,
    text_of,
    type_body_text,
    type_from_var_type,
    type_own_end,
    type_path_text,
    var_name,
)
from .procs import (
    BlockProc,
    block_procs,
    extract_locals,
    extract_narrowings,
    extract_params,
    is_bogus_proc_override,
    stands_in_code,
)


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
    raw = path_text(node, source)
    if not raw:
        return
    name = raw.rsplit("/", 1)[-1]
    name = name.split("(", 1)[0].strip()
    if not name:
        return
    body = body_node(node)
    body_text = text_of(body, source) if body else ""
    if is_bogus_proc_override(node, source, name, body, body_text, current_type) or stands_in_code(
        name, lines, node.start_point[0]
    ):
        return
    is_verb = node.type in VERB_NODES
    kind = "verb" if is_verb else "proc"
    segment = VERB_SEGMENT if is_verb else PROC_SEGMENT
    if current_type:
        path = join_path(current_type, f"{segment}/{name}")
    else:
        path = f"/{segment}/{name}"
    symbol = ParsedSymbol(
        kind=kind,
        path=path,
        name=name,
        parent=split_owner(path, segment) or current_type,
        signature=signature_line(node, source, body, path),
        start_line=node.start_point[0] + 1,
        end_line=node.end_point[0] + 1,
        start_byte=node.start_byte,
        end_byte=node.end_byte,
        flags=flags_of(node, source),
        doc=doc_comment(source, node.start_point[0] + 1, lines),
        body=body_text,
        node=node,
    )
    out.symbols.append(symbol)
    proc_paths[node.start_byte] = path
    if isinstance(node, BlockProc):
        # A call looks for its proc among the nodes around it, and the node of the block holds several.
        proc_paths.update((child.start_byte, path) for child in node.children)
    out.params.extend(extract_params(node, source, path))
    if body is not None:
        out.locals.extend(extract_locals(body, source, path))
        out.narrowings.extend(extract_narrowings(body, source, path))
    walk(node, source, current_type, out, proc_paths, lines, depth + 1, True)


def walk(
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

    for child in (children_override if children_override is not None else named_children(node)):
        ntype = child.type

        if ntype in TYPE_NODES:
            # A type cannot be declared inside a proc body; if the grammar ever
            # produces one there, indexing it under the proc's owner would
            # invent a path.
            if in_proc:
                continue
            raw = type_path_text(child, source)
            if not raw:
                continue
            first_ident = first_child(child, {"identifier"})
            header_line = first_ident.start_point[0] if first_ident is not None else child.start_point[0]
            same_line_chain = [
                gc
                for gc in named_children(child)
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

            path = join_path(current_type, raw)
            prefix = is_prefix_form(child, source)
            body = body_node(child)
            # Type bodies are not wrapped in a `block` node: their members are
            # direct children of the type node. Capture the var declarations so
            # type-level defaults are searchable and comparable across forks.
            body_text = text_of(body, source) if body else type_body_text(child, source)

            # Every node in a path chain starts at its own segment; a
            # declaration's span starts at the first one (and at the `/`
            # before it for an absolute path).
            start = (
                decl_start
                if decl_start is not None
                and decl_start < child.start_byte
                and node.start_point[0] == child.start_point[0]
                else declaration_start(child, source)
            )

            # `/obj/item/thing` is a chain of nested nodes. The outermost one
            # only holds the root segment (`obj`); emitting it would add a
            # bogus `/obj` symbol for every declaration in the repository.
            # Intermediate levels are real implicit types in DM, so they stay.
            is_root_segment = child.type == "type_definition" and (
                first_child(child, {"subtype_definition"}) is not None
            )

            parent_type = _add_joined_levels(child, source, current_type, out, lines, start)

            if not prefix and not is_root_segment:
                own_end = type_own_end(child)
                if own_end is None:
                    # A chain level: its node also spans the subtype or proc it
                    # leads to. Dedupe keeps the largest span, so that span
                    # would win over the real declaration. End the span where
                    # the next segment begins instead, so it covers only the
                    # path up to this level.
                    span_end_byte, span_end_line = chain_segment_end(child, source)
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
                    doc=doc_comment(source, child.start_point[0] + 1, lines),
                    body=body_text,
                    node=child,
                )
                out.symbols.append(symbol)

                explicit = explicit_parent(child, source)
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

            walk(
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
            for proc in block_procs(child, source):
                _record_proc(proc, source, current_type, out, proc_paths, lines, depth)
            continue

        if ntype in VAR_NODES:
            # A `var/...` inside a proc body is a local. `extract_locals`
            # records it against its proc; indexing it as a type member would
            # put every local variable on the owner type.
            if in_proc:
                continue
            name = var_name(child, source)
            if not name:
                continue
            path = join_path(current_type, f"{VAR_SEGMENT}/{name}")
            out.symbols.append(
                ParsedSymbol(
                    kind="var",
                    path=path,
                    name=name,
                    parent=split_owner(path, VAR_SEGMENT) or current_type,
                    signature=text_of(child, source).strip().split("\n", 1)[0][:240],
                    start_line=child.start_point[0] + 1,
                    end_line=child.end_point[0] + 1,
                    start_byte=child.start_byte,
                    end_byte=child.end_byte,
                    flags=flags_of(child, source),
                    doc=doc_comment(source, child.start_point[0] + 1, lines),
                )
            )
            continue

        if ntype in ASSIGN_NODES and current_type:
            if in_proc:
                continue
            ident = first_child(child, {"identifier"})
            if ident is None:
                continue
            out.symbols.append(
                _assigned_var(child, text_of(ident, source).strip(), current_type, source)
            )
            continue

        if ntype in INCLUDE_NODES:
            match = re.search(r'[<"]([^>"]+)[>"]', text_of(child, source))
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
            block = first_child(child, {"block"})
            if current_type is None and not in_proc:
                _record_macro_call(child, block, source, out)
                if block is not None and block.named_child_count:
                    record_macro_body(child, block, source, out, proc_paths, lines)
            if block is not None:
                # The body behaves like a proc body: bare vars and assignments
                # there belong to the macro expansion, not to the enclosing
                # type, so they must not become `/var/name` symbols.
                walk(block, source, current_type, out, proc_paths, lines, depth + 1, True)
            continue

        if ntype == "ERROR":
            # A mis-parsed region still contains real nodes: `#define` lines
            # around a construct the grammar cannot handle end up as
            # `preproc_def` children of an ERROR node. Descending with
            # `in_proc=True` recovers the defines without indexing the
            # fragments as types, procs or vars.
            walk(child, source, current_type, out, proc_paths, lines, depth + 1, True)
            continue

        if ntype in {"block", "preproc_if", "preproc_ifdef", "preproc_else", "preproc_elif"}:
            walk(child, source, current_type, out, proc_paths, lines, depth + 1, in_proc)


def _assigned_var(node: Node, name: str, owner: str, source: bytes) -> ParsedSymbol:
    """The symbol of a type member such as `name = "torch"`, which sets an inherited var."""
    return ParsedSymbol(
        kind="var",
        path=join_path(owner, f"{VAR_SEGMENT}/{name}"),
        name=name,
        parent=owner,
        signature=text_of(node, source).strip().split("\n", 1)[0][:240],
        start_line=node.start_point[0] + 1,
        end_line=node.end_point[0] + 1,
        start_byte=node.start_byte,
        end_byte=node.end_byte,
        flags="assignment",
    )


def _record_macro_call(node: Node, block: Node | None, source: bytes, out: ParsedFile) -> None:
    name_node = first_child(node, {"identifier"})
    args_node = first_child(node, {"argument_list"})
    if name_node is None or args_node is None:
        return
    args = text_of(args_node, source).strip()
    if args.startswith("(") and args.endswith(")"):
        args = args[1:-1]
    body_vars: list[str] = []
    for member in named_children(block) if block is not None else ():
        if member.type != "var_definition":
            continue
        name = var_name(member, source)
        declared = type_from_var_type(member, source, name) if name else None
        if name and declared:
            body_vars.append(f"{name}:{declared}")
    out.macro_calls.append(
        (text_of(name_node, source), args, node.start_point[0] + 1, ",".join(body_vars))
    )


def record_macro_body(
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
    name_node = first_child(node, {"identifier"})
    if name_node is None or first_child(node, {"argument_list"}) is None:
        return
    name = text_of(name_node, source)
    line = node.start_point[0] + 1
    path = macro_body_path(name, line)
    body_text = text_of(block, source)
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
        doc=doc_comment(source, line, lines),
        body=body_text,
        node=node,
    )
    out.symbols.append(symbol)
    # Keyed by the block, not the call: a call at byte 0 of the file would
    # share its start with the root node and claim every call in the file.
    proc_paths[block.start_byte] = path
    for member in named_children(block):
        if member.type in VAR_NODES:
            walk(block, source, path, out, proc_paths, lines, children_override=[member])
        elif member.type == "assignment_expression":
            target = member.child_by_field_name("left") or member.children[0]
            if target.type == "identifier":
                out.symbols.append(_assigned_var(member, text_of(target, source), path, source))
    out.locals.extend(extract_locals(block, source, path))
    out.narrowings.extend(extract_narrowings(block, source, path))


def _add_joined_levels(
    node: Node,
    source: bytes,
    current_type: str | None,
    out: ParsedFile,
    lines: list[str],
    start: int,
) -> str | None:
    """Index the levels inside a path segment joined by `shorten_deep_headers`.

    The grammar gives an ordinary chain one node per level, and each level above
    the last becomes an implicit type. A joined segment is one node, so its
    levels are added here. Returns the parent of the last level, which is
    *current_type* when the segment was not joined.
    """
    ident = first_child(node, {"identifier"})
    if ident is None or b"/" not in source[ident.start_byte : ident.end_byte]:
        return current_type
    line = node.start_point[0] + 1
    end = ident.start_byte
    parent = current_type
    for segment in text_of(ident, source).split("/")[:-1]:
        end += len(segment.encode("utf-8"))
        path = join_path(parent, segment)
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
                doc=doc_comment(source, line, lines),
                body="",
                node=node,
            )
        )
        if parent:
            out.inherits.append((path, parent, 0))
        out.declared_types.add(path)
        parent = path
        end += 1  # the slash
    return parent
