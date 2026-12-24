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


def _run(tmp_path: Path, source_code: str, target_code: str, symbol: str, *options: str) -> str:
    roots = []
    for name, text in (("source", source_code), ("target", target_code)):
        root = tmp_path / name
        (root / "code").mkdir(parents=True)
        (root / "code" / "a.dm").write_text(text, encoding="utf-8")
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

    assert payload["missing_defines"] == [{"name": "ONLY_UPSTREAM", "file": "code/a.dm", "line": 2}]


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
