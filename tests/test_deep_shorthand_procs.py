"""Procs on type paths of seven or more segments are indexed whole.

The grammar loses the body of `/obj/a/b/c/d/e/f/Initialize(mapload)`: the proc
kept only its header line or got no symbol at all, so `ci` reported nothing for
an edit inside it.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from oracle import ci, store
from oracle.config import RepoPaths
from oracle.indexer import run_index
from oracle.parser import ParsedFile, parse_source
from oracle.parser.source import shorten_deep_headers

BODY = """\
\tswitch(dir)
\t\tif(NORTH)
\t\t\tspawn_list = list(/obj/a)
\tvar/mob/living/target = find_target()
\tnew /obj/item/thing(src)
\treturn ..()
"""


def _parse(source: str) -> ParsedFile:
    return parse_source(source.encode(), "x.dm")


def _spans(parsed: ParsedFile) -> dict[str, tuple[int, int]]:
    return {s.path: (s.start_line, s.end_line) for s in parsed.symbols if s.kind in {"proc", "verb"}}


def _type(depth: int) -> str:
    """A type path of *depth* segments, the root included."""
    return "/obj/" + "/".join(f"s{i}" for i in range(1, depth))


@pytest.mark.parametrize("depth", [3, 6, 7, 8, 10, 14])
@pytest.mark.parametrize("keyword", ["", "proc/", "verb/"])
def test_a_proc_owns_its_body_at_any_depth(depth: int, keyword: str) -> None:
    parsed = _parse(f"{_type(depth)}/{keyword}Setup(mapload)\n{BODY}")
    owner = f"{_type(depth)}/{keyword or 'proc/'}Setup"

    assert _spans(parsed) == {owner: (1, 7)}
    assert {(c.callee_raw, c.line) for c in parsed.calls} == {
        ("list", 4), ("find_target", 5), ("/obj/item/thing", 6), ("..", 7),
    }
    assert {c.caller_path for c in parsed.calls} == {owner}
    assert len(parsed.locals) == 1


@pytest.mark.parametrize(
    "header",
    ["Check(is_moving = FALSE)", "Populate()", "Check(datum/source, atom/target) // why", "proc/Check(list/items = list())"],
)
def test_header_forms(header: str) -> None:
    parsed = _parse(f"{_type(8)}/{header}\n\tnew /obj/item/x(src)\n\tfoo()\n")
    ((owner, span),) = _spans(parsed).items()
    assert span == (1, 3)
    assert {c.callee_raw for c in parsed.calls if c.caller_path == owner and c.line > 1} == {"/obj/item/x", "foo"}


def test_the_procs_after_a_deep_one_survive() -> None:
    deep = _type(9)
    parsed = _parse(f"{deep}/Setup(mapload)\n{BODY}\n{deep}/proc/second()\n\tfoo()\n\n/obj/x/third()\n\tbar()\n")
    assert _spans(parsed) == {
        f"{deep}/proc/Setup": (1, 7), f"{deep}/proc/second": (9, 10), "/obj/x/proc/third": (12, 13),
    }


def test_an_empty_deep_proc_does_not_take_the_next_one() -> None:
    deep = _type(9)
    assert _spans(_parse(f"{deep}/proc/a()\n{deep}/proc/b()\n\treturn 1\n")) == {
        f"{deep}/proc/a": (1, 1), f"{deep}/proc/b": (2, 3),
    }


def test_the_levels_of_a_deep_path_are_types_that_inherit_in_order() -> None:
    parsed = _parse(f"/// Sets up.\n{_type(8)}/Setup()\n\tfoo()\n")
    levels = [_type(depth) for depth in range(2, 9)]

    # Like a shorter chain, every level above the proc's own type is a symbol.
    types = {s.path: s for s in parsed.symbols if s.kind == "type"}
    assert list(types) == levels[:-1]
    for path, symbol in types.items():
        assert symbol.name == path.rsplit("/", 1)[-1]
        assert parsed.source[symbol.start_byte : symbol.end_byte].decode() == path
    assert parsed.inherits == [(child, parent, 0) for parent, child in zip(["/obj", *levels], levels)]


def test_the_shortened_text_never_reaches_the_index() -> None:
    parsed = _parse(f"/// Sets up.\n{_type(8)}/Setup(mapload)\n\tfoo()\n")
    (proc,) = [s for s in parsed.symbols if s.kind == "proc"]
    assert proc.doc == "Sets up."
    assert "s1_s2" not in repr([(s.path, s.name, s.parent, s.signature, s.body) for s in parsed.symbols])
    assert "s1_s2" not in repr(parsed.inherits) + parsed.source.decode()


def test_only_deep_proc_headers_are_shortened() -> None:
    kept = "\n".join(
        [
            f"{_type(6)}/Setup()",  # shallow enough for the grammar
            f"{_type(9)}",  # a type, not a proc
            f"\tvar/x = list({_type(9)}, 1)",
            f"\tnew {_type(9)}(src)",
            f"\t{_type(9)}/Setup()",
        ]
    ).encode()
    assert shorten_deep_headers(kept) == kept

    deep = f"{_type(7)}/proc/Setup()\n".encode()
    shortened = shorten_deep_headers(deep)
    assert shortened == b"/obj/s1_s2_s3_s4_s5_s6/proc/Setup()\n"
    assert len(shortened) == len(deep)


def test_ci_sees_an_edit_inside_a_deep_proc(tmp_path: Path) -> None:
    deep = _type(9)
    (tmp_path / "deep.dm").write_text(
        f"{deep}/proc/Setup()\n\tvar/a = 1\n\treturn a\n\n/proc/caller()\n\tvar{deep}/T = new()\n\tT.Setup()\n"
    )
    paths = RepoPaths.discover(tmp_path)
    run_index(paths, quiet=True)
    diffs = ci.parse_unified_diff("--- a/deep.dm\n+++ b/deep.dm\n@@ -3 +3 @@\n-\treturn 0\n+\treturn a\n")
    conn = store.connect(paths.db_path)
    try:
        report = ci.analyze_diff(conn, paths.root, diffs)
    finally:
        conn.close()
    assert [hit.path for hit in report.changed] == [f"{deep}/proc/Setup"]
    assert "/proc/caller" in {entry.symbol.path for entry in report.affected.values() if entry.symbol}
