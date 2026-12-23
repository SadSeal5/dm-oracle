"""`port` reports the procs and types a ported symbol uses that the target lacks."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from oracle.cli import app
from oracle.config import RepoPaths
from oracle.indexer import run_index

runner = CliRunner()


def _write(root: Path, rel: str, text: str) -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _index(root: Path) -> None:
    run_index(RepoPaths.discover(root), quiet=True)


def _port_json(target: Path, source: Path, symbol: str) -> dict:
    res = runner.invoke(
        app, ["-r", str(target), "port", symbol, "--from", str(source), "--no-source", "--json"]
    )
    assert res.exit_code == 0, res.output
    return json.loads(res.stdout)


def test_port_lists_callees_the_target_does_not_define(tmp_path: Path) -> None:
    source = tmp_path / "source"
    target = tmp_path / "target"
    _write(
        source,
        "code/a.dm",
        "/obj/item/proc/shared()\n\treturn 1\n"
        "/obj/item/proc/helper()\n\treturn 2\n"
        "/obj/item/proc/ported()\n\tshared()\n\thelper()\n\tported()\n\treturn\n",
    )
    _write(
        target,
        "code/a.dm",
        "/obj/item/proc/shared()\n\treturn 1\n"
        "/obj/item/proc/ported()\n\treturn\n",
    )
    _index(source)
    _index(target)

    payload = _port_json(target, source, "/obj/item/proc/ported")

    # `shared` exists in the target, `ported` is the symbol itself, and
    # `helper` is the only dependency the target lacks.
    assert payload["missing_callees"] == ["/obj/item/proc/helper"]


def test_port_reports_no_missing_callees_when_the_target_has_them_all(tmp_path: Path) -> None:
    source = tmp_path / "source"
    target = tmp_path / "target"
    body = (
        "/obj/item/proc/helper()\n\treturn 2\n"
        "/obj/item/proc/ported()\n\thelper()\n\treturn\n"
    )
    _write(source, "code/a.dm", body)
    _write(target, "code/a.dm", body.replace("return 2", "return 3"))
    _index(source)
    _index(target)

    payload = _port_json(target, source, "/obj/item/proc/ported")

    assert payload["missing_callees"] == []


def test_port_text_output_names_the_missing_callees(tmp_path: Path) -> None:
    source = tmp_path / "source"
    target = tmp_path / "target"
    _write(
        source,
        "code/a.dm",
        "/obj/item/proc/shared()\n\treturn 1\n"
        "/obj/item/proc/helper()\n\treturn 2\n"
        "/obj/item/proc/ported()\n\tshared()\n\thelper()\n\treturn\n",
    )
    _write(target, "code/a.dm", "/obj/item/proc/shared()\n\treturn 1\n/obj/item/proc/ported()\n\treturn\n")
    _index(source)
    _index(target)

    res = runner.invoke(
        app, ["-r", str(target), "port", "/obj/item/proc/ported", "--from", str(source), "--no-source"]
    )

    assert res.exit_code == 0, res.output
    assert "missing callees" in res.output
    assert "/obj/item/proc/helper" in res.output
    assert "/obj/item/proc/shared" not in res.output


def _port(tmp_path: Path, source_code: str, target_code: str, symbol: str = "/obj/item/proc/ported") -> dict:
    source, target = tmp_path / "source", tmp_path / "target"
    _write(source, "code/a.dm", source_code)
    _write(target, "code/a.dm", target_code)
    _index(source)
    _index(target)
    return _port_json(target, source, symbol)


def test_port_does_not_report_the_listeners_of_a_sent_signal(tmp_path: Path) -> None:
    """Sending a signal works without a listener, so nothing dangles."""
    define = '#define COMSIG_PING "ping"\n'
    payload = _port(
        tmp_path,
        define + "/datum/proc/register()\n\tRegisterSignal(src, COMSIG_PING, PROC_REF(on_ping))\n"
        "/datum/proc/on_ping()\n\treturn 1\n"
        "/datum/proc/ported()\n\tSEND_SIGNAL(src, COMSIG_PING)\n",
        define + "/datum/proc/ported()\n\tSEND_SIGNAL(src, COMSIG_PING)\n",
        "/datum/proc/ported",
    )

    assert payload["missing_callees"] == []


def test_port_reports_the_handler_the_ported_body_registers(tmp_path: Path) -> None:
    """PROC_REF(on_ping) needs the proc to exist: that is a compile error without it."""
    define = '#define COMSIG_PING "ping"\n'
    payload = _port(
        tmp_path,
        define + "/obj/item/proc/on_ping()\n\treturn 1\n"
        "/obj/item/proc/ported()\n\tRegisterSignal(src, COMSIG_PING, PROC_REF(on_ping))\n",
        define + "/obj/item\n",
    )

    assert payload["missing_callees"] == ["/obj/item/proc/on_ping"]


def test_port_of_a_type_reports_what_its_members_need(tmp_path: Path) -> None:
    payload = _port(
        tmp_path,
        "/proc/helper()\n\treturn 1\n"
        "/obj/item/widget\n\tname = \"widget\"\n"
        "/obj/item/widget/proc/start()\n\thelper()\n\tstop()\n"
        "/obj/item/widget/proc/stop()\n\treturn new /obj/item/widget\n",
        "/obj/item\n",
        "/obj/item/widget",
    )

    # `stop` and the type itself come along with the port.
    assert payload["missing_callees"] == ["/proc/helper"]


def test_port_reads_every_declaration_of_the_proc(tmp_path: Path) -> None:
    payload = _port(
        tmp_path,
        "/obj/item/proc/helper()\n\treturn 1\n"
        "#ifdef FAST\n/obj/item/proc/ported()\n\treturn\n"
        "#else\n/obj/item/proc/ported()\n\thelper()\n#endif\n",
        "/obj/item\n",
    )

    assert payload["missing_callees"] == ["/obj/item/proc/helper"]


def test_port_checks_calls_past_the_five_hundredth(tmp_path: Path) -> None:
    calls = "\tcommon()\n" * 510
    payload = _port(
        tmp_path,
        "/obj/item/proc/common()\n\treturn\n/obj/item/proc/last()\n\treturn\n"
        f"/obj/item/proc/ported()\n{calls}\tlast()\n",
        "/obj/item/proc/common()\n\treturn\n",
    )

    assert payload["missing_callees"] == ["/obj/item/proc/last"]


@pytest.mark.parametrize(
    ("source_helper", "target_helper", "found"),
    [
        ("/obj/item/proc/helper()", "/obj/proc/helper()", "/obj/proc/helper"),
        ("/obj/item/verb/helper()", "/obj/item/proc/helper()", "/obj/item/proc/helper"),
        ("/proc/helper()", "/datum/proc/helper()", "/datum/proc/helper"),
        ("/obj/item/proc/helper()", "/proc/helper()", "/proc/helper"),
    ],
    ids=["moved to the parent type", "verb became a proc", "global became a datum proc", "became global"],
)
def test_port_accepts_a_callee_the_target_answers_from_elsewhere(
    tmp_path: Path, source_helper: str, target_helper: str, found: str
) -> None:
    body = "/obj/item/proc/ported()\n\thelper()\n"
    payload = _port(tmp_path, f"{source_helper}\n\treturn 1\n{body}", f"/obj/item\n{target_helper}\n\treturn 1\n")

    assert payload["missing_callees"] == []
    assert payload["substituted_callees"] == [
        {"callee": source_helper.removesuffix("()"), "target": found}
    ]


def test_port_reports_a_helper_that_only_an_unrelated_type_has(tmp_path: Path) -> None:
    payload = _port(
        tmp_path,
        "/obj/item/proc/helper()\n\treturn 1\n/obj/item/proc/ported()\n\thelper()\n",
        "/obj/item\n/turf/proc/helper()\n\treturn 1\n",
    )

    assert payload["missing_callees"] == ["/obj/item/proc/helper"]


def test_port_reports_a_call_through_a_type_the_target_lacks(tmp_path: Path) -> None:
    """The base proc exists, but `var/obj/gadget/G` does not compile without the type."""
    payload = _port(
        tmp_path,
        "/obj/proc/ping()\n\treturn\n/obj/gadget/ping()\n\treturn 1\n"
        "/obj/item/proc/ported(obj/gadget/G)\n\tG.ping()\n",
        "/obj/item\n/obj/proc/ping()\n\treturn\n",
    )

    assert payload["missing_callees"] == ["/obj/gadget/proc/ping"]


def test_port_separates_a_parent_call_that_lands_on_another_override(tmp_path: Path) -> None:
    payload = _port(
        tmp_path,
        "/obj/proc/use()\n\treturn\n/obj/item/use()\n\treturn ..()\n/obj/item/pen/use()\n\treturn ..()\n",
        "/obj/proc/use()\n\treturn\n/obj/item/pen/use()\n\treturn 5\n",
        "/obj/item/pen/proc/use",
    )

    assert payload["missing_callees"] == []
    assert payload["substituted_callees"] == [{"callee": "/obj/item/proc/use", "target": "/obj/proc/use"}]


def test_port_never_reports_engine_types_and_accepts_macros(tmp_path: Path) -> None:
    payload = _port(
        tmp_path,
        "/proc/twice(x)\n\treturn x * 2\n"
        "/obj/item/proc/ported()\n\tvar/list/L = new /list(5)\n\treturn twice(length(L))\n",
        "#define twice(x) ((x) * 2)\n/obj/item\n",
    )

    assert payload["missing_callees"] == []


def test_port_accepts_a_type_that_only_its_members_declare(tmp_path: Path) -> None:
    payload = _port(
        tmp_path,
        "/obj/gadget\n\tname = \"gadget\"\n/obj/item/proc/ported()\n\treturn new /obj/gadget(src)\n",
        "/obj/item\n/obj/gadget/proc/ping()\n\treturn\n",
    )

    assert payload["missing_callees"] == []


def test_port_text_output_names_the_different_definition(tmp_path: Path) -> None:
    source, target = tmp_path / "source", tmp_path / "target"
    body = "/obj/item/proc/ported()\n\thelper()\n"
    _write(source, "code/a.dm", f"/obj/item/proc/helper()\n\treturn 1\n{body}")
    _write(target, "code/a.dm", "/obj/item\n/obj/proc/helper()\n\treturn 1\n")
    _index(source)
    _index(target)

    res = runner.invoke(
        app, ["-r", str(target), "port", "/obj/item/proc/ported", "--from", str(source), "--no-source"]
    )

    assert res.exit_code == 0, res.output
    assert "missing callees" not in res.output
    assert "/obj/item/proc/helper → /obj/proc/helper" in res.output
