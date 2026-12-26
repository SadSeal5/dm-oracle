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


_WRAPPERS = frozenset({"block", "preproc_if", "preproc_ifdef", "preproc_else", "preproc_elif"})


class SymbolWalker:
    """Fills *out* with what the nodes of one file declare.

    *proc_paths* gets the path of each proc by the byte its node starts at, for `collect_calls`.
    """

    def __init__(self, source: bytes, lines: list[str], out: ParsedFile, proc_paths: dict[int, str]) -> None:
        self.source = source
        self.lines = lines
        self.out = out
        self.proc_paths = proc_paths

    def walk(
        self,
        nodes: list[Node],
        owner: str | None = None,
        depth: int = 0,
        in_proc: bool = False,
        decl_start: int | None = None,
        decl_line: int | None = None,
    ) -> None:
        """Record what *nodes* declare on the type *owner*.

        Inside a proc body only defines, includes and macro calls count: DM has no types or
        procs there, so such a node is an artefact of the grammar, and a `var/...` is a local
        (see `extract_locals`). *decl_start* and *decl_line* are where the path chain that
        leads to the nodes begins.
        """
        if depth > 32:
            return
        for node in nodes:
            kind = node.type
            if kind in TYPE_NODES:
                if not in_proc:
                    self._type(node, owner, depth, decl_start, decl_line)
            elif kind in PROC_NODES or kind in VERB_NODES:
                if not in_proc:
                    for proc in block_procs(node, self.source):
                        self._proc(proc, owner, depth)
            elif kind in VAR_NODES:
                if not in_proc:
                    self._var(node, owner)
            elif kind in ASSIGN_NODES and owner:
                ident = None if in_proc else first_child(node, {"identifier"})
                if ident is not None:
                    self.out.symbols.append(
                        _assigned_var(node, text_of(ident, self.source).strip(), owner, self.source)
                    )
            elif kind in INCLUDE_NODES:
                match = re.search(r'[<"]([^>"]+)[>"]', text_of(node, self.source))
                if match:
                    self.out.includes.append(match.group(1))
            elif kind == "preproc_call":
                self._macro(node, owner, depth, in_proc)
            elif kind == "ERROR":
                # A mis-parsed region still contains real nodes: `#define` lines
                # around a construct the grammar cannot handle end up as
                # `preproc_def` children of an ERROR node. Descending with
                # `in_proc=True` recovers the defines without indexing the
                # fragments as types, procs or vars.
                self.walk(named_children(node), owner, depth + 1, True)
            elif kind in _WRAPPERS:
                self.walk(named_children(node), owner, depth + 1, in_proc)

    def _type(
        self, node: Node, owner: str | None, depth: int, decl_start: int | None, decl_line: int | None
    ) -> None:
        raw = type_path_text(node, self.source)
        if not raw:
            return
        first_ident = first_child(node, {"identifier"})
        header_line = first_ident.start_point[0] if first_ident is not None else node.start_point[0]
        same_line_chain = [
            gc
            for gc in named_children(node)
            if gc.start_point[0] == header_line
            and (gc.type == "subtype_definition" or gc.type in MEMBER_NODES)
        ]
        # Broken path fragments (e.g. `/turf/...` wrapped in ERROR on the header
        # line) lack a clean chain child and attach unrelated siblings below.
        if not same_line_chain and any(
            gc.type == "ERROR" and gc.start_point[0] == header_line
            for gc in node.children
        ):
            return

        path = join_path(owner, raw)
        prefix = is_prefix_form(node, self.source)
        body = body_node(node)
        # Type bodies are not wrapped in a `block` node: their members are
        # direct children of the type node. Capture the var declarations so
        # type-level defaults are searchable and comparable across forks.
        body_text = text_of(body, self.source) if body else type_body_text(node, self.source)

        # Every node in a path chain starts at its own segment; a
        # declaration's span starts at the first one (and at the `/`
        # before it for an absolute path).
        start = (
            decl_start
            if decl_start is not None
            and decl_start < node.start_byte
            and decl_line == node.start_point[0]
            else declaration_start(node, self.source)
        )

        # `/obj/item/thing` is a chain of nested nodes. The outermost one
        # only holds the root segment (`obj`); emitting it would add a
        # bogus `/obj` symbol for every declaration in the repository.
        # Intermediate levels are real implicit types in DM, so they stay.
        is_root_segment = node.type == "type_definition" and (
            first_child(node, {"subtype_definition"}) is not None
        )

        parent_type = self._joined_levels(node, owner, start)

        if not prefix and not is_root_segment:
            own_end = type_own_end(node)
            if own_end is None:
                # A chain level: its node also spans the subtype or proc it
                # leads to. Dedupe keeps the largest span, so that span
                # would win over the real declaration. End the span where
                # the next segment begins instead, so it covers only the
                # path up to this level.
                span_end_byte, span_end_line = chain_segment_end(node, self.source)
            else:
                span_end_byte = own_end.end_byte
                span_end_line = own_end.end_point[0] + 1
            symbol = ParsedSymbol(
                kind="type",
                path=path,
                name=path.rstrip("/").rsplit("/", 1)[-1] or path,
                parent=parent_type,
                signature=None,
                start_line=node.start_point[0] + 1,
                end_line=span_end_line,
                start_byte=start,
                end_byte=span_end_byte,
                doc=doc_comment(self.source, node.start_point[0] + 1, self.lines),
                body=body_text,
                node=node,
            )
            self.out.symbols.append(symbol)

            explicit = explicit_parent(node, self.source)
            if explicit:
                self.out.inherits.append((path, explicit, 1))
            else:
                parent_path = path.rstrip("/").rsplit("/", 1)[0]
                if parent_path and parent_path != path:
                    self.out.inherits.append((path, parent_path, 0))
            self.out.declared_types.add(path)
        elif prefix and parent_type and not is_root_segment and path not in self.out.declared_types:
            # A prefix-form chain (`/obj/item/shield/attack_self()`) still
            # declares an implicit subtype: without the inheritance edge,
            # the type is invisible to family-based queries even though
            # the proc on it is indexed. A type that this file already
            # declared keeps its original (possibly explicit) parent.
            self.out.inherits.append((path, parent_type, 0))
            self.out.declared_types.add(path)

        members = same_line_chain or named_children(node)
        self.walk(members, path, depth + 1, False, start, node.start_point[0])

    def _var(self, node: Node, owner: str | None) -> None:
        name = var_name(node, self.source)
        if not name:
            return
        path = join_path(owner, f"{VAR_SEGMENT}/{name}")
        self.out.symbols.append(
            ParsedSymbol(
                kind="var",
                path=path,
                name=name,
                parent=split_owner(path, VAR_SEGMENT) or owner,
                signature=text_of(node, self.source).strip().split("\n", 1)[0][:240],
                start_line=node.start_point[0] + 1,
                end_line=node.end_point[0] + 1,
                start_byte=node.start_byte,
                end_byte=node.end_byte,
                flags=flags_of(node, self.source),
                doc=doc_comment(self.source, node.start_point[0] + 1, self.lines),
            )
        )

    def _proc(self, node: Node, owner: str | None, depth: int) -> None:
        """Record one proc or verb, with its parameters, locals and everything in its body."""
        raw = path_text(node, self.source)
        if not raw:
            return
        name = raw.rsplit("/", 1)[-1]
        name = name.split("(", 1)[0].strip()
        if not name:
            return
        body = body_node(node)
        body_text = text_of(body, self.source) if body else ""
        if is_bogus_proc_override(node, self.source, name, body, body_text, owner) or stands_in_code(
            name, self.lines, node.start_point[0]
        ):
            return
        is_verb = node.type in VERB_NODES
        kind = "verb" if is_verb else "proc"
        segment = VERB_SEGMENT if is_verb else PROC_SEGMENT
        if owner:
            path = join_path(owner, f"{segment}/{name}")
        else:
            path = f"/{segment}/{name}"
        symbol = ParsedSymbol(
            kind=kind,
            path=path,
            name=name,
            parent=split_owner(path, segment) or owner,
            signature=signature_line(node, self.source, body, path),
            start_line=node.start_point[0] + 1,
            end_line=node.end_point[0] + 1,
            start_byte=node.start_byte,
            end_byte=node.end_byte,
            flags=flags_of(node, self.source),
            doc=doc_comment(self.source, node.start_point[0] + 1, self.lines),
            body=body_text,
            node=node,
        )
        self.out.symbols.append(symbol)
        self.proc_paths[node.start_byte] = path
        if isinstance(node, BlockProc):
            # A call looks for its proc among the nodes around it, and the node of the block holds several.
            self.proc_paths.update((child.start_byte, path) for child in node.children)
        self.out.params.extend(extract_params(node, self.source, path))
        if body is not None:
            self.out.locals.extend(extract_locals(body, self.source, path))
            self.out.narrowings.extend(extract_narrowings(body, self.source, path))
        self.walk(named_children(node), owner, depth + 1, True)

    def _macro(self, node: Node, owner: str | None, depth: int, in_proc: bool) -> None:
        # A macro invocation with a body: `SUBSYSTEM_DEF(x)` followed by
        # its assignments, `ADMIN_VERB(...)` followed by its body. The
        # grammar puts that body in a `block` node. Without descending
        # into it, every `#define` and declaration after a multi-line
        # macro call is lost — `code/__DEFINES/food.dm` lost 261 of its
        # 285 lines to one `DEFINE_BITFIELD(...)` call.
        block = first_child(node, {"block"})
        if owner is None and not in_proc:
            self._macro_call(node, block)
            if block is not None and block.named_child_count:
                self._macro_body(node, block)
        if block is not None:
            # The body behaves like a proc body: bare vars and assignments
            # there belong to the macro expansion, not to the enclosing
            # type, so they must not become `/var/name` symbols.
            self.walk(named_children(block), owner, depth + 1, True)

    def _macro_call(self, node: Node, block: Node | None) -> None:
        name_node = first_child(node, {"identifier"})
        args_node = first_child(node, {"argument_list"})
        if name_node is None or args_node is None:
            return
        args = text_of(args_node, self.source).strip()
        if args.startswith("(") and args.endswith(")"):
            args = args[1:-1]
        body_vars: list[str] = []
        for member in named_children(block) if block is not None else ():
            if member.type != "var_definition":
                continue
            name = var_name(member, self.source)
            declared = type_from_var_type(member, self.source, name) if name else None
            if name and declared:
                body_vars.append(f"{name}:{declared}")
        self.out.macro_calls.append(
            (text_of(name_node, self.source), args, node.start_point[0] + 1, ",".join(body_vars))
        )

    def _macro_body(self, node: Node, block: Node) -> None:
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
        name = text_of(name_node, self.source)
        line = node.start_point[0] + 1
        path = macro_body_path(name, line)
        body_text = text_of(block, self.source)
        head = self.source[node.start_byte:block.start_byte].decode("utf-8", "replace")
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
            doc=doc_comment(self.source, line, self.lines),
            body=body_text,
            node=node,
        )
        self.out.symbols.append(symbol)
        # Keyed by the block, not the call: a call at byte 0 of the file would
        # share its start with the root node and claim every call in the file.
        self.proc_paths[block.start_byte] = path
        for member in named_children(block):
            if member.type in VAR_NODES:
                self.walk([member], path)
            elif member.type == "assignment_expression":
                target = member.child_by_field_name("left") or member.children[0]
                if target.type == "identifier":
                    self.out.symbols.append(_assigned_var(member, text_of(target, self.source), path, self.source))
        self.out.locals.extend(extract_locals(block, self.source, path))
        self.out.narrowings.extend(extract_narrowings(block, self.source, path))

    def _joined_levels(self, node: Node, owner: str | None, start: int) -> str | None:
        """Index the levels inside a path segment joined by `shorten_deep_headers`.

        The grammar gives an ordinary chain one node per level, and each level above
        the last becomes an implicit type. A joined segment is one node, so its
        levels are added here. Returns the parent of the last level, which is
        *owner* when the segment was not joined.
        """
        ident = first_child(node, {"identifier"})
        if ident is None or b"/" not in self.source[ident.start_byte : ident.end_byte]:
            return owner
        line = node.start_point[0] + 1
        end = ident.start_byte
        parent = owner
        for segment in text_of(ident, self.source).split("/")[:-1]:
            end += len(segment.encode("utf-8"))
            path = join_path(parent, segment)
            self.out.symbols.append(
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
                    doc=doc_comment(self.source, line, self.lines),
                    body="",
                    node=node,
                )
            )
            if parent:
                self.out.inherits.append((path, parent, 0))
            self.out.declared_types.add(path)
            parent = path
            end += 1  # the slash
        return parent
