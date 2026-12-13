from __future__ import annotations

from pathlib import Path

import pytest

from oracle import store
from oracle.config import RepoPaths
from oracle.indexer import run_index
from oracle.preprocess import blank_inactive, evaluate, parse_define_args

SRC = (
    "#ifdef TESTING\n"
    "/proc/helper()\n"
    "\treturn 1\n"
    "#else\n"
    "/proc/helper()\n"
    "\treturn 2\n"
    "#endif\n"
)


@pytest.mark.parametrize(
    "expr, defines, expected",
    [
        ("defined(FOO)", {"FOO": ""}, True),
        ("defined FOO", {}, False),
        ("FOO", {}, False),
        ("FOO", {"FOO": "1"}, True),
        ("FOO > 2", {"FOO": "3"}, True),
        ("!defined(FOO) && BAR == 2", {"BAR": "2"}, True),
        ("0 || (1 && 0)", {}, False),
        ("A", {"A": "B", "B": "5"}, True),
        ("FOO + 1 == 2", {"FOO": "1"}, True),
    ],
)
def test_conditions(expr: str, defines: dict[str, str], expected: bool) -> None:
    assert evaluate(expr, defines) is expected


def test_unparsable_condition_keeps_the_branch() -> None:
    assert evaluate("FOO @@ 3", {}) is True


def test_blank_inactive_keeps_line_count_and_byte_length() -> None:
    text = "a\n#ifdef X\nb\n#else\nc\n#endif\nd"
    out = blank_inactive(text, {"X": ""})
    assert out.count("\n") == text.count("\n")
    assert [len(line) for line in out.split("\n")] == [len(line) for line in text.split("\n")]
    assert out.split("\n")[2] == "b"
    assert out.split("\n")[4].strip() == ""


def test_blank_inactive_handles_elif_chain() -> None:
    text = "#if MODE == 1\none\n#elif MODE == 2\ntwo\n#else\nthree\n#endif\n"
    assert "two" in blank_inactive(text, {"MODE": "2"}).split("\n")
    assert "three" in blank_inactive(text, {"MODE": "9"}).split("\n")
    assert "one" in blank_inactive(text, {"MODE": "1"}).split("\n")


def test_nested_inactive_blocks_stay_inactive() -> None:
    text = "#ifdef OUTER\n#ifdef INNER\nx\n#endif\n#endif\n"
    out = blank_inactive(text, {"INNER": ""})
    assert "x" not in out.split("\n")


def test_define_args_parse_name_and_value() -> None:
    assert parse_define_args(["A", "B=2"]) == {"A": "", "B": "2"}
    with pytest.raises(ValueError):
        parse_define_args(["not valid"])


def _helper_lines(paths: RepoPaths) -> list[int]:
    conn = store.connect(paths.db_path)
    try:
        return [row[0] for row in conn.execute(
            "SELECT start_line FROM symbols WHERE path = '/proc/helper' ORDER BY start_line"
        )]
    finally:
        conn.close()


def test_index_keeps_only_the_active_branch(tmp_path: Path) -> None:
    (tmp_path / "a.dm").write_text(SRC, encoding="utf-8")
    paths = RepoPaths.discover(tmp_path)

    run_index(paths, quiet=True, defines=None)
    assert _helper_lines(paths) == [2, 5]

    run_index(paths, quiet=True, defines={"TESTING": ""})
    assert _helper_lines(paths) == [2]


def test_changing_defines_rebuilds_and_keep_reuses_them(tmp_path: Path) -> None:
    (tmp_path / "a.dm").write_text(SRC, encoding="utf-8")
    paths = RepoPaths.discover(tmp_path)

    run_index(paths, quiet=True, defines={"TESTING": ""})
    assert _helper_lines(paths) == [2]

    # Default mode keeps the stored defines, so a plain refresh still uses them.
    run_index(paths, quiet=True)
    assert _helper_lines(paths) == [2]

    run_index(paths, quiet=True, defines={})
    assert _helper_lines(paths) == [5]  # TESTING not defined: the #else branch

    run_index(paths, quiet=True, defines=None)
    assert _helper_lines(paths) == [2, 5]
