"""A construct the grammar cannot read costs only the statement that holds it.

The parser's error recovery runs on after one, so the procs behind it used to
disappear from the index or to keep only their header line, and `ci` reported
nothing for an edit inside them.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from oracle import ci, recover, store
from oracle.config import RepoPaths
from oracle.indexer import run_index
from oracle.parser import ParsedFile, parse_source

NEXT = "\n/datum/thing/proc/next_one(mob/user)\n\tafter(user)\n\treturn TRUE\n"


def _parse(source: str) -> ParsedFile:
    return parse_source(source.encode(), "x.dm")


def _spans(parsed: ParsedFile) -> dict[str, tuple[int, int]]:
    return {s.path: (s.start_line, s.end_line) for s in parsed.symbols if s.kind == "proc"}


def _calls(parsed: ParsedFile) -> set[tuple[str, int, str | None]]:
    return {(c.callee_raw, c.line, c.caller_path) for c in parsed.calls}


# Each body is six lines: a call on the first and the last, the hard part between.
HARD = {
    "unit before an operator": "\tvar/a = 4 SECONDS * power\n\tif(a > 10 SECONDS / b)\n\t\ta = 1.5 SECONDS\n\ta++\n",
    "unit after a bracket": "\tvar/a = (b / c) SECONDS + d + PING - FADE\n\ta++\n\ta++\n\ta++\n",
    "multi-line define": "\t#define HANDLE(x) \\\n\t\tif(x) { \\\n\t\t\tvar/y = x; \\\n\t\t}\n",
    "raw string": '\tvar/static/regex/r = regex(@@[^"]\\s{2}[aeiou]"(@, "g")\n\ta++\n\ta++\n\ta++\n',
    "local named final": "\tvar/final = \"\"\n\tfinal += \"a\"\n\tif(final)\n\t\tfinal = null\n",
    "macro with a body": "\tFOR_DVIEW(var/turf/t, 3, src, INVISIBILITY)\n\t\tif(t)\n\t\t\tcontinue\n\tFOR_DVIEW_END\n",
}


@pytest.mark.parametrize("hard", HARD.values(), ids=HARD.keys())
def test_the_proc_and_the_ones_after_it_are_whole(hard: str) -> None:
    parsed = _parse("/datum/thing/proc/hard_one(power)\n\tfirst(power)\n" + hard + "\tlast(power)\n" + NEXT)

    one, two = "/datum/thing/proc/hard_one", "/datum/thing/proc/next_one"
    assert _spans(parsed) == {one: (1, 7), two: (9, 11)}
    assert {("first", 2, one), ("last", 7, one), ("after", 10, two)} <= _calls(parsed)
    assert {s.path for s in parsed.symbols if s.kind == "type"} <= {"/datum", "/datum/thing"}


def test_a_comment_at_column_0_does_not_end_the_proc() -> None:
    parsed = _parse("/proc/teleport(turf/T)\n/*\nWhere to go, and why\n*/\n\n\tmove(T)\n\treturn T\n" + NEXT)

    assert _spans(parsed)["/proc/teleport"] == (1, 7)
    assert ("move", 6, "/proc/teleport") in _calls(parsed)


def test_a_parameter_with_an_absolute_path() -> None:
    parsed = _parse("/datum/thing/InheritComponent(/datum/thing/other, amount = 0)\n\tuse(other)\n" + NEXT)

    assert _spans(parsed)["/datum/thing/proc/InheritComponent"] == (1, 2)
    assert ("use", 2, "/datum/thing/proc/InheritComponent") in _calls(parsed)


def test_a_type_with_a_trailing_slash() -> None:
    parsed = _parse("/obj/item/bundle/ //So the subtype works\n\n/obj/item/bundle/proc/fill()\n\tadd()\n")

    assert ("/obj/item/bundle", 1) in {(s.path, s.start_line) for s in parsed.symbols if s.kind == "type"}
    assert _spans(parsed) == {"/obj/item/bundle/proc/fill": (3, 4)}


def test_an_argument_list_at_column_0_belongs_to_its_proc() -> None:
    body = "\tvar/a = 4 SECONDS * b\n\treturn list(\nround(a, 1), 0,\nround(b, 1))\n"
    parsed = _parse("/proc/matrix(b)\n" + body + NEXT)

    assert _spans(parsed)["/proc/matrix"] == (1, 5)
    assert {("round", 4, "/proc/matrix"), ("round", 5, "/proc/matrix")} <= _calls(parsed)


def test_text_and_offsets_come_from_the_real_source() -> None:
    source = "/proc/wait(x)\n\tsleep(10 SECONDS * x) // slow\n\tif(4 SECONDS / x)\n\t\tdone()\n"
    symbol = next(s for s in _parse(source + NEXT).symbols if s.path == "/proc/wait")

    assert source.encode()[symbol.start_byte:symbol.end_byte].decode().strip().startswith("proc/wait(x)")
    assert "10 SECONDS * x) // slow" in symbol.body
    assert symbol.signature is not None and "wait(x)" in symbol.signature


def test_types_behind_a_multi_line_string_define() -> None:
    page = (
        '#define PAGE(url) {"\n\t<html>\n\t<script type="text/javascript">\n'
        "\t\tfunction loaded(frame) {\n\t\t\tframe.style.display = \"inline\";\n\t}\n\t</script>\n\t</html>\n\t\"}\n"
    )
    parsed = _parse(
        page + '\n/obj/item/book/wiki\n\tname = "wiki"\n\tvar/link = ""\n\n/obj/item/book/wiki/law\n\tname = "law"\n'
    )

    paths = {s.path for s in parsed.symbols}
    assert {"/obj/item/book/wiki", "/obj/item/book/wiki/law", "/obj/item/book/wiki/var/link"} <= paths


def test_an_explicit_parent_is_still_the_only_edge() -> None:
    parsed = _parse(
        "/datum/thing/proc/hard_one(power)\n\tsleep(4 SECONDS * power)\n\n"
        "/datum/thing/sub\n\tparent_type = /datum/other\n" + NEXT
    )

    assert [edge for edge in parsed.inherits if edge[0] == "/datum/thing/sub"] == [
        ("/datum/thing/sub", "/datum/other", 1)
    ]


def test_code_without_errors_is_parsed_once() -> None:
    from oracle.parser import make_parser

    texts: list[bytes] = []

    def parse(text: bytes) -> object:
        texts.append(text)
        return make_parser().parse(text)

    source = NEXT.encode()
    assert len(recover.parse_trees(source, parse)) == 1
    assert texts == [source]


def test_every_text_keeps_length_and_lines() -> None:
    from oracle.parser import make_parser

    texts: list[bytes] = []

    def parse(text: bytes) -> object:
        texts.append(text)
        return make_parser().parse(text)

    source = "".join(
        f"/proc/p{i}(power)\n\tfirst()\n{hard}\tlast()\n" for i, hard in enumerate(HARD.values())
    ).encode()
    recover.parse_trees(source, parse)

    whole = [text for text in texts if len(text) == len(source)]
    assert len(whole) > 2
    assert {text.count(b"\n") for text in whole} == {source.count(b"\n")}


def _declared(source: str) -> list[str]:
    data = source.encode()
    return [data[d.start:d.end].decode() for d in recover.declarations(data)]


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ("/obj/a\n\tx = 1\n\n// note\n/obj/b\n", ["/obj/a\n\tx = 1", "/obj/b"]),
        ("/*\n/obj/a\n/* in */\n/obj/b\n*/\n/obj/c\n", ["/obj/c"]),
        ('#define X {"\n/obj/a\n"}\n/obj/b\n', ["/obj/b"]),
        ("#define X(a) \\\n/obj/##a \\\n\tx = 1\n/obj/b\n", ["/obj/b"]),
        ('/obj/a\n\tdesc = "http://x"\n/obj/b\n', ['/obj/a\n\tdesc = "http://x"', "/obj/b"]),
        ('/obj/a\n\tdesc = {"see [f("a")]\n/obj/no\n"}\n/obj/b\n',
         ['/obj/a\n\tdesc = {"see [f("a")]\n/obj/no\n"}', "/obj/b"]),
        ("/obj/a\n\tx = list(\n/obj/b\n", ["/obj/a\n\tx = list(", "/obj/b"]),
        ("/proc/a()\n#ifdef X\n\tb()\n#endif\n#ifdef Y\n/proc/c()\n\td()\n#endif\n",
         ["/proc/a()\n#ifdef X\n\tb()\n#endif", "/proc/c()\n\td()"]),
        ("/proc/a()\n\tb()\nMACRO(x)\n\ty = 1\n", ["/proc/a()\n\tb()"]),
    ],
)
def test_declarations(source: str, expected: list[str]) -> None:
    assert _declared(source) == expected


def test_a_file_full_of_damage_stays_affordable() -> None:
    from oracle.parser import make_parser

    count = 0

    def parse(text: bytes) -> object:
        nonlocal count
        count += len(text)
        return make_parser().parse(text)

    source = "".join(
        f"/proc/p{i}(x)\n\tFOR_DVIEW(var/turf/t, 3, x)\n\t\tuse(t)\n\tdone()\n" for i in range(300)
    ).encode()
    recover.parse_trees(source, parse)

    # Not a parse of the whole file for each of its procs.
    assert count < 40 * len(source)


def test_ci_sees_an_edit_behind_the_damage(tmp_path: Path) -> None:
    text = "/datum/thing/proc/hard_one(power)\n" + HARD["multi-line define"] + "\tlast(power)\n" + NEXT
    (tmp_path / "a.dm").write_text(text)
    paths = RepoPaths.discover(tmp_path)
    run_index(paths, quiet=True)

    line = text.split("\n").index("\treturn TRUE") + 1
    diff = ci.parse_unified_diff(
        f"--- a/a.dm\n+++ b/a.dm\n@@ -{line} +{line} @@\n-\treturn FALSE\n+\treturn TRUE\n"
    )
    conn = store.connect(paths.db_path)
    try:
        report = ci.analyze_diff(conn, paths.root, diff, depth=0)
    finally:
        conn.close()

    assert [hit.path for hit in report.changed] == ["/datum/thing/proc/next_one"]
