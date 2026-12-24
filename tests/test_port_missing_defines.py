"""`port` reports the macros and types a ported symbol uses that the target lacks."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from oracle.cli import app
from oracle.config import RepoPaths
from oracle.dm_text import code_only, without_directives
from oracle.indexer import run_index

runner = CliRunner()


def _run(
    tmp_path: Path, source_code: str, target_code: str, symbol: str, *options: str, target_file: str = "a.dm"
) -> str:
    """*target_code* is the content of *target_file*; the source is always in ``a.dm``."""
    roots = []
    for name, file, text in (("source", "a.dm", source_code), ("target", target_file, target_code)):
        root = tmp_path / name
        (root / "code").mkdir(parents=True)
        (root / "code" / file).write_text(text, encoding="utf-8")
        run_index(RepoPaths.discover(root), quiet=True)
        roots.append(root)
    source, target = roots
    res = runner.invoke(
        app, ["-r", str(target), "port", symbol, "--from", str(source), "--no-source", *options]
    )
    assert res.exit_code == 0, res.output
    return res.stdout


def _port(tmp_path: Path, source_code: str, target_code: str, symbol: str = "/obj/item/proc/ported") -> dict:
    return json.loads(_run(tmp_path, source_code, target_code, symbol, "--json"))


def _names(payload: dict) -> list[str]:
    return [define["name"] for define in payload["missing_defines"]]


def test_a_missing_define_is_reported_with_where_it_is_defined(tmp_path: Path) -> None:
    payload = _port(
        tmp_path,
        "#define SHARED 1\n#define ONLY_UPSTREAM 2\n"
        "/obj/item/proc/ported()\n\treturn SHARED + ONLY_UPSTREAM\n",
        "#define SHARED 1\n/obj/item\n",
    )

    assert payload["missing_defines"] == [
        {"name": "ONLY_UPSTREAM", "file": "code/a.dm", "line": 2, "used_by": "", "only_in": ""}
    ]


def test_a_define_named_only_in_text_or_a_condition_is_not_used(tmp_path: Path) -> None:
    payload = _port(
        tmp_path,
        "#define UPSTREAM_FLAG 1\n"
        "/obj/item/proc/ported()\n"
        "\t// UPSTREAM_FLAG\n"
        "\tvar/text = \"UPSTREAM_FLAG\"\n"
        "#ifdef UPSTREAM_FLAG\n\ttext = null\n#endif\n"
        "\treturn text\n",
        "/obj/item\n",
    )

    assert payload["missing_defines"] == []


def test_a_define_inside_an_interpolated_string_is_used(tmp_path: Path) -> None:
    payload = _port(
        tmp_path,
        '#define UPSTREAM_FLAG 1\n/obj/item/proc/ported()\n\treturn "is [UPSTREAM_FLAG]"\n',
        "/obj/item\n",
    )

    assert _names(payload) == ["UPSTREAM_FLAG"]


def test_a_macro_that_is_a_proc_in_the_target_is_not_missing(tmp_path: Path) -> None:
    payload = _port(
        tmp_path,
        "#define twice(x) ((x) * 2)\n/obj/item/proc/ported()\n\treturn twice(4)\n",
        "/obj/item\n/proc/twice(x)\n\treturn x * 2\n",
    )

    assert payload["missing_defines"] == []


def _users(payload: dict) -> dict[str, str]:
    return {define["name"]: define["used_by"] for define in payload["missing_defines"]}


def test_a_missing_macro_is_followed_through_the_macros_it_uses(tmp_path: Path) -> None:
    payload = _port(
        tmp_path,
        "#define SHARED 1\n#define OUTER(x) (INNER(x) + SHARED)\n#define INNER(x) \\\n\t(x + \\\n\tDEEP)\n"
        "#define DEEP 2\n#define UNRELATED 3\n"
        "/obj/item/proc/ported(a)\n\treturn OUTER(a)\n",
        "#define SHARED 1\n/obj/item\n",
    )

    assert _users(payload) == {"OUTER": "", "INNER": "OUTER", "DEEP": "INNER"}


def test_a_macro_the_symbol_uses_itself_has_no_user(tmp_path: Path) -> None:
    payload = _port(
        tmp_path,
        "#define OUTER (INNER + 1)\n#define INNER 2\n/obj/item/proc/ported()\n\treturn OUTER + INNER\n",
        "/obj/item\n",
    )

    assert _users(payload) == {"OUTER": "", "INNER": ""}


def test_macros_that_name_each_other_end(tmp_path: Path) -> None:
    payload = _port(
        tmp_path,
        "#define PING PONG\n#define PONG PING\n/obj/item/proc/ported()\n\treturn PING\n",
        "/obj/item\n",
    )

    assert _users(payload) == {"PING": "", "PONG": "PING"}


@pytest.mark.parametrize(
    ("define", "used"),
    [
        ("OUTER(INNER) (INNER + 1)", False),
        ("OUTER (INNER) + 1", True),
        ("OUTER(x) x##INNER", False),
        ("OUTER(x) (##x + INNER)", True),
        ('OUTER(x) "INNER"', False),
        ('OUTER(x) "[INNER]"', True),
    ],
    ids=["parameter", "no parameters", "joined name", "plain ##", "string", "embedded in a string"],
)
def test_what_counts_as_a_use_in_a_macro(tmp_path: Path, define: str, used: bool) -> None:
    payload = _port(
        tmp_path,
        f"#define {define}\n#define INNER 2\n/obj/item/proc/ported(a)\n\treturn OUTER(a)\n",
        "/obj/item\n",
    )

    assert _names(payload) == (["OUTER", "INNER"] if used else ["OUTER"])


def test_every_branch_of_a_macro_counts(tmp_path: Path) -> None:
    payload = _port(
        tmp_path,
        "#ifdef TESTING\n#define OUTER FIRST\n#else\n#define OUTER SECOND\n#endif\n"
        "#define FIRST 1\n#define SECOND 2\n/obj/item/proc/ported()\n\treturn OUTER\n",
        "/obj/item\n",
    )

    assert _names(payload) == ["OUTER", "FIRST", "SECOND"]


def test_types_procs_and_globals_in_a_missing_macro_are_reported(tmp_path: Path) -> None:
    payload = _port(
        tmp_path,
        "#define isthing(A) (istype(A, /datum/thing) && check_thing(A) && GLOB.things && SSthings.ready)\n"
        "/datum/thing\n/proc/check_thing(thing)\n\treturn\nGLOBAL_LIST_EMPTY(things)\n"
        "SUBSYSTEM_DEF(things)\n\tname = \"Things\"\n"
        "/obj/item/proc/ported(a)\n\treturn isthing(a)\n",
        "/obj/item\n",
    )

    assert payload["missing_types"] == ["/datum/thing"]
    assert payload["missing_callees"] == ["/proc/check_thing"]
    assert {"GLOB.things", "SSthings"} <= set(payload["missing_vars"])


def _macro_members(tmp_path: Path, target_code: str) -> tuple[list[str], list[str]]:
    source = (
        "#define SHOOT(gun) gun.pull(gun?.shots)\n"
        "/obj/item\n\tvar/shots = 1\n/obj/item/proc/pull(amount)\n/obj/item/big/pull(amount)\n"
        "/obj/item/proc/ported()\n\tSHOOT(src)\n"
    )
    payload = _port(tmp_path, source, target_code)
    return payload["missing_callees"], payload["missing_vars"]


def test_procs_and_vars_of_a_macro_argument_are_reported(tmp_path: Path) -> None:
    assert _macro_members(tmp_path, "/obj/item\n") == (["/obj/item/proc/pull"], ["/obj/item/var/shots"])


def test_a_macro_argument_counts_only_when_no_type_has_the_name(tmp_path: Path) -> None:
    """What the argument is, is unknown: it may be the target's `/mob`."""
    assert _macro_members(tmp_path, "/obj/item\n/mob\n\tvar/shots\n/mob/proc/pull()\n") == ([], [])


@pytest.mark.parametrize("macro", ["CONFIG_GET(flag/fast)", "CONFIG_SET(flag/fast, 1)"])
def test_a_missing_config_entry_is_reported(tmp_path: Path, macro: str) -> None:
    code = (
        "#define CONFIG_GET(X) get_entry(/datum/config_entry/##X)\n"
        "#define CONFIG_SET(X, Y) set_entry(/datum/config_entry/##X, ##Y)\n"
        "/proc/get_entry(path)\n/proc/set_entry(path, value)\n/datum/config_entry/flag\n"
    )
    source = f"{code}/datum/config_entry/flag/fast\n/obj/item/proc/ported()\n\t{macro}\n"

    assert _port(tmp_path, source, f"{code}/obj/item\n")["missing_types"] == ["/datum/config_entry/flag/fast"]


def test_a_macro_the_target_has_is_not_followed(tmp_path: Path) -> None:
    payload = _port(
        tmp_path,
        "#define OUTER INNER\n#define INNER 2\n/obj/item/proc/ported()\n\treturn OUTER\n",
        "#define OUTER 3\n/obj/item\n",
    )

    assert payload["missing_defines"] == []


def test_an_undefined_signal_is_followed(tmp_path: Path) -> None:
    payload = _port(
        tmp_path,
        '#define COMSIG_THING(x) (SIGNAL_PREFIX + x)\n#define SIGNAL_PREFIX "thing"\n'
        "/obj/item/proc/ported()\n\tSEND_SIGNAL(src, COMSIG_THING(1))\n",
        "/obj/item\n",
    )

    assert _users(payload)["SIGNAL_PREFIX"] == "COMSIG_THING"
    assert "COMSIG_THING" not in _users(payload)


def test_an_undefined_signal_is_listed_once(tmp_path: Path) -> None:
    payload = _port(
        tmp_path,
        '#define COMSIG_PING "ping"\n/obj/item/proc/ported()\n\tSEND_SIGNAL(src, COMSIG_PING)\n',
        "/obj/item\n",
    )

    assert [signal["signal"] for signal in payload["missing_signals"]] == ["COMSIG_PING"]
    assert payload["missing_defines"] == []


@pytest.mark.parametrize(
    "body",
    [
        "/obj/item/proc/ported()\n\treturn new /obj/gadget(src)\n",
        "/obj/item/proc/ported()\n\treturn istype(src, /obj/gadget)\n",
        "/obj/item/proc/ported()\n\tvar/obj/gadget/G = locate() in src\n\treturn G\n",
        "/obj/item/proc/ported(obj/gadget/G)\n\treturn G\n",
    ],
    ids=["new", "path literal", "typed local", "typed param"],
)
def test_a_missing_type_is_reported_however_it_is_named(tmp_path: Path, body: str) -> None:
    payload = _port(tmp_path, '/obj/gadget\n\tname = "gadget"\n' + body, "/obj/item\n")

    assert payload["missing_types"] == ["/obj/gadget"]
    assert payload["missing_callees"] == []


def test_a_division_is_not_a_type(tmp_path: Path) -> None:
    payload = _port(
        tmp_path,
        "/obj/gadget\n\tname = \"gadget\"\n/obj/item/proc/ported(obj, gadget)\n\treturn (1)/obj/gadget\n",
        "/obj/item\n",
    )

    assert payload["missing_types"] == []


def test_a_type_port_reads_its_vars_and_skips_itself(tmp_path: Path) -> None:
    payload = _port(
        tmp_path,
        "#define WIDGET_POWER 5\n/obj/gadget\n\tname = \"gadget\"\n"
        "/obj/item/widget\n\tvar/power = WIDGET_POWER\n\tvar/part = /obj/gadget\n"
        "/obj/item/widget/proc/copy()\n\treturn new /obj/item/widget(loc)\n",
        "/obj/item\n",
        "/obj/item/widget",
    )

    assert _names(payload) == ["WIDGET_POWER"]
    assert payload["missing_types"] == ["/obj/gadget"]


def test_a_type_port_reports_the_types_its_vars_are_declared_with(tmp_path: Path) -> None:
    source = (
        "/datum/team\n/datum/known\n"
        "/obj/item/gun\n\tvar/datum/team/owners\n\tvar/static/list/datum/team/all\n"
        "\tvar/datum/known/other\n\tvar/size = 1\n"
    )

    assert _port(tmp_path, source, "/datum/known\n", symbol="/obj/item/gun")["missing_types"] == ["/datum/team"]


def test_the_text_output_lists_defines_and_types(tmp_path: Path) -> None:
    output = _run(
        tmp_path,
        "#define POWER 5\n/obj/gadget\n\tname = \"gadget\"\n"
        "/obj/item/proc/ported()\n\treturn new /obj/gadget(src, POWER)\n",
        "/obj/item\n",
        "/obj/item/proc/ported",
    )

    assert "missing defines 1" in output
    assert "POWER (code/a.dm:1)" in output
    assert "missing types 1" in output
    assert "/obj/gadget" in output


@pytest.mark.parametrize(
    ("text", "code"),
    [
        ('a("x // y [b("in [c[1]]")] z") // d\ne', "a( b( c[1]  \"\")  \"\") \ne"),
        ('{"many\n [f()] "quoted"\n"} + g()', "\n f() \n \"\" + g()"),
        ("a /* b /* c */ d\n */ e", "a \n e"),
        ("icon('a//b.dmi')", 'icon( "")'),
        (r'"it is \"q\" \[n]" + a', ' "" + a'),
        ('"never closed\nb()', "\nb()"),
    ],
    ids=["nested embeds", "document string", "nested comment", "resource", "escapes", "unbalanced quote"],
)
def test_code_only(text: str, code: str) -> None:
    assert code_only(text) == code


def test_without_directives_drops_continued_lines() -> None:
    assert without_directives("a\n#define B \\\n\tC\nd") == "a\n\nd"


def test_the_text_output_names_the_macro_that_needs_another(tmp_path: Path) -> None:
    output = _run(
        tmp_path,
        "#define OUTER INNER\n#define INNER 2\n/obj/item/proc/ported()\n\treturn OUTER\n",
        "/obj/item\n",
        "/obj/item/proc/ported",
    )

    assert "OUTER (code/a.dm:1)" in output
    assert "INNER (code/a.dm:2, used by OUTER)" in output


_USES_MW = "#define MW *1000000\n/obj/machinery/laser/proc/ported()\n\treturn 5 MW\n"
_LASER = "/obj/machinery/laser/proc/ported"


@pytest.mark.parametrize(
    ("target_code", "missing"),
    [
        ("#define MW *1000000\n/obj/tap\n#undef MW\n", True),
        ("#define MW *1000000\n/obj/tap\n", False),
        # Defined again after the #undef: other files see the last one.
        ("#define MW 1\n#undef MW\n#define MW *1000000\n/obj/tap\n", False),
        ("#define MW *1000000\n/obj/tap\n// #undef MW\n", False),
        ("#define MW *1000000\n/obj/tap\n#undef GW\n", False),
    ],
)
def test_a_macro_another_target_file_undefines_again_is_missing(
    tmp_path: Path, target_code: str, missing: bool
) -> None:
    text = _run(tmp_path, _USES_MW, target_code, _LASER, "--json", target_file="tap.dm")

    expected = [{"name": "MW", "file": "code/a.dm", "line": 1, "used_by": "", "only_in": "code/tap.dm"}]
    assert json.loads(text)["missing_defines"] == (expected if missing else [])


@pytest.mark.parametrize(
    ("target_code", "target_file"),
    [
        # The same file in both forks.
        ("#define MW *1000000\n/obj/tap\n#undef MW\n", "a.dm"),
        # The target keeps the ported type in the file with the macro.
        ("#define MW *1000000\n/obj/machinery/laser\n#undef MW\n", "moved.dm"),
    ],
)
def test_a_file_local_macro_is_there_for_code_that_goes_into_its_file(
    tmp_path: Path, target_code: str, target_file: str
) -> None:
    text = _run(tmp_path, _USES_MW, target_code, _LASER, "--json", target_file=target_file)

    assert json.loads(text)["missing_defines"] == []


def test_the_text_report_says_where_the_target_keeps_a_file_local_macro(tmp_path: Path) -> None:
    text = _run(
        tmp_path, _USES_MW, "#define MW *1000000\n/obj/tap\n#undef MW\n", _LASER, target_file="tap.dm"
    )

    assert "target has it only inside code/tap.dm" in " ".join(text.split())


def test_a_subtype_is_not_part_of_its_parent_type(tmp_path: Path) -> None:
    payload = _port(
        tmp_path,
        "#define USED 1\n#define ONLY_SUBTYPE 2\n"
        "/obj/item/gun\n\tvar/shots = USED\n"
        "/obj/item/gun/proc/upgrade()\n\treturn new /obj/item/gun/better(src)\n"
        "/obj/item/gun/better\n\tshots = ONLY_SUBTYPE\n"
        "/obj/item/gun/unrelated\n\tshots = ONLY_SUBTYPE\n",
        "/obj/item\n",
        "/obj/item/gun",
    )

    assert _names(payload) == ["USED"]
    # Only the subtype that a member of the ported type names.
    assert payload["missing_types"] == ["/obj/item/gun/better"]
    assert payload["source_members"] == 2
