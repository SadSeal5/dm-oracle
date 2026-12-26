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

from pathlib import Path

import tree_sitter_dm
from tree_sitter import Language, Parser

from ..recover import parse_trees
from .calls import ALL_CAPS_WORD_RE, PARAM_SIGNAL_RE, TRAIT_SIGNALS, collect_calls, split_args
from .model import IMPLICIT_TYPE_FLAG, MACRO_BODY_FLAG, MACRO_BODY_PREFIX, ParsedFile, ParsedSymbol
from .nodes import VAR_MODIFIERS, named_children
from .source import VAR_ACCESS_MACRO, blank_block_comments, scan_defines, shorten_deep_headers
from .symbols import walk

__all__ = [
    "ALL_CAPS_WORD_RE", "IMPLICIT_TYPE_FLAG", "MACRO_BODY_FLAG", "MACRO_BODY_PREFIX", "PARAM_SIGNAL_RE", "ParsedFile",
    "ParsedSymbol", "TRAIT_SIGNALS", "VAR_MODIFIERS", "blank_block_comments", "make_parser", "parse_file",
    "parse_source", "split_args",
]

_LANGUAGE: Language | None = None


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
        from ..preprocess import blank_inactive

        text_in = source.decode("utf-8", "surrogateescape")
        source = blank_inactive(text_in, defines).encode("utf-8", "surrogateescape")
        parsed.source = source
    if b"VAR_" in source:
        source = VAR_ACCESS_MACRO.sub(lambda m: m.group(1) + b"var/" + m.group(2).lower(), source)
        parsed.source = source
    try:
        trees = parse_trees(shorten_deep_headers(source), make_parser().parse)
        roots = [tree.root_node for tree in trees]
        proc_paths: dict[int, str] = {}
        text = source.decode("utf-8", "replace")
        lines = text.splitlines()
        # One walk in source order: whether a type is already declared depends
        # on what came before it.
        top_level = [child for root in roots for child in named_children(root)]
        if len(roots) > 1:
            top_level.sort(key=lambda child: child.start_byte)
        walk(
            roots[0], source, None, parsed, proc_paths, lines, children_override=top_level
        )
        # `#define` is line-oriented and the grammar drops some of them, so the
        # text scan is the authoritative source.
        parsed.defines = scan_defines(text)
        for root in roots:
            collect_calls(root, source, proc_paths, parsed)
    except Exception as exc:  # pragma: no cover - defensive
        parsed.error = f"{type(exc).__name__}: {exc}"
    return parsed


def parse_file(path: Path, root: Path, defines: dict[str, str] | None = None) -> ParsedFile:
    source = path.read_bytes()
    rel = path.relative_to(root).as_posix()
    return parse_source(source, rel, defines)
