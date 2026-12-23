"""`port` reports the procs a ported symbol calls or signals that the target lacks."""

from __future__ import annotations

import json
from pathlib import Path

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


def test_port_reports_a_signal_handler_the_target_lacks(tmp_path: Path) -> None:
    source = tmp_path / "source"
    target = tmp_path / "target"
    _write(
        source,
        "code/a.dm",
        '#define COMSIG_PING "ping"\n'
        "/datum/proc/register()\n\tRegisterSignal(src, COMSIG_PING, PROC_REF(on_ping))\n"
        "/datum/proc/on_ping()\n\treturn 1\n"
        "/datum/proc/ported()\n\tSEND_SIGNAL(src, COMSIG_PING)\n",
    )
    _write(
        target,
        "code/a.dm",
        '#define COMSIG_PING "ping"\n'
        "/datum/proc/ported()\n\tSEND_SIGNAL(src, COMSIG_PING)\n",
    )
    _index(source)
    _index(target)

    payload = _port_json(target, source, "/datum/proc/ported")

    assert payload["missing_callees"] == ["/datum/proc/on_ping"]
