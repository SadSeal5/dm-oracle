"""The calls in a file, with the callbacks and signals behind them."""

from __future__ import annotations

import re

from tree_sitter import Node

from .model import ParsedCall, ParsedFile, ParsedSignal
from .nodes import CALL_NODES, NEW_NODES, first_child, named_children, text_of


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
        args = split_args(f"({match.group(2)})")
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
        for item in split_args(list_match.group(1)):
            name = _signal_name(item)
            if name and name not in names:
                names.append(name)
        return names
    single = _signal_name(text)
    return [single] if single else []


def split_args(text: str) -> list[str]:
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
    children = named_children(node)
    if not children:
        return None
    first = children[0]
    if first.type == "argument_list" or first.type == "ERROR":
        return None
    target = _strip_call_args(text_of(first, source))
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
    args_node = first_child(node, {"argument_list"})
    if args_node is None:
        return []
    return split_args(text_of(args_node, source))


def _mark_consumed_proc_ref(
    node: Node,
    handler_idx: int,
    source: bytes,
    consumed_refs: set[tuple[int, int]],
) -> None:
    args_node = first_child(node, {"argument_list"})
    if args_node is None:
        return
    arg_nodes = named_children(args_node)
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
        traits = split_args(f"({match.group(1)})") if match else []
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
        handler = _handler_target(text_of(node, source))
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
            literal = first_child(node, {"type_literal"})
            if literal is not None:
                _add_call(out, proc_paths, seen, text_of(literal, source).strip(), "new", node)
        stack.extend(node.children)


def _enclosing_proc(node: Node, proc_paths: dict[int, str]) -> str | None:
    current = node.parent
    while current is not None:
        path = proc_paths.get(current.start_byte)
        if path:
            return path
        current = current.parent
    return None
