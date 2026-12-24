"""`port` reports the signals a ported symbol uses that do not work in the target."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

from typer.testing import CliRunner

from oracle import port_deps
from oracle.cli import app
from oracle.config import RepoPaths
from oracle.indexer import run_index

runner = CliRunner()

DEFINE = '#define COMSIG_PING "ping"\n'
SENDER = "/obj/machine/proc/fire()\n\tSEND_SIGNAL(src, COMSIG_PING)\n"
LISTENER = (
    "/obj/item/proc/on_ping()\n\treturn\n"
    "/obj/item/proc/ported(obj/machine/M)\n\tRegisterSignal(M, COMSIG_PING, PROC_REF(on_ping))\n"
)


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


def _signals(tmp_path: Path, source_code: str, target_code: str, symbol: str = "/obj/item/proc/ported") -> list:
    return json.loads(_run(tmp_path, source_code, target_code, symbol, "--json"))["missing_signals"]


def test_an_undefined_signal_that_the_body_sends_is_reported(tmp_path: Path) -> None:
    signals = _signals(
        tmp_path, DEFINE + "/obj/item/proc/ported()\n\tSEND_SIGNAL(src, COMSIG_PING)\n", "/obj/item\n"
    )

    assert signals == [
        {"signal": "COMSIG_PING", "defined": False, "sends": True, "registers": False, "senders": []}
    ]


def test_a_registered_signal_that_nothing_sends_names_the_upstream_sender(tmp_path: Path) -> None:
    signals = _signals(tmp_path, DEFINE + SENDER + LISTENER, DEFINE + "/obj/item\n/obj/machine\n")

    assert signals == [
        {
            "signal": "COMSIG_PING",
            "defined": True,
            "sends": False,
            "registers": True,
            "senders": ["/obj/machine/proc/fire"],
        }
    ]


def test_a_signal_the_target_defines_and_sends_is_not_reported(tmp_path: Path) -> None:
    assert _signals(tmp_path, DEFINE + SENDER + LISTENER, DEFINE + SENDER) == []


def test_a_target_that_sends_the_string_value_counts_as_sending(tmp_path: Path) -> None:
    target = DEFINE + '/obj/machine/proc/fire()\n\tSEND_SIGNAL(src, "ping")\n'

    assert _signals(tmp_path, DEFINE + SENDER + LISTENER, target) == []


def test_no_sender_is_claimed_when_the_source_index_knows_none(tmp_path: Path) -> None:
    sender = "/obj/machine/proc/fire(signal_type = COMSIG_PING)\n\tSEND_SIGNAL(src, signal_type)\n"

    assert _signals(tmp_path, DEFINE + sender + LISTENER, DEFINE + "/obj/item\n") == []


def test_a_type_that_sends_its_own_signal_needs_no_other_sender(tmp_path: Path) -> None:
    source = (
        DEFINE + "/obj/item/widget\n\tname = \"widget\"\n"
        "/obj/item/widget/proc/start()\n\tRegisterSignal(src, COMSIG_PING, PROC_REF(on_ping))\n"
        "/obj/item/widget/proc/on_ping()\n\treturn\n"
        "/obj/item/widget/proc/ping()\n\tSEND_SIGNAL(src, COMSIG_PING)\n"
    )

    assert _signals(tmp_path, source, DEFINE + "/obj/item\n", "/obj/item/widget") == []


def test_a_signal_with_an_argument_is_looked_up_by_its_macro(tmp_path: Path) -> None:
    """An index can record ``COMSIG_TOOL(TOOL_SAW)``; the define is ``COMSIG_TOOL``."""
    roots = []
    for name in ("source", "target"):
        root = tmp_path / name
        (root / "code").mkdir(parents=True)
        (root / "code" / "a.dm").write_text(
            "#define COMSIG_TOOL(tool) (\"tool\" + tool)\n/obj/item/proc/ported()\n\treturn\n", encoding="utf-8"
        )
        run_index(RepoPaths.discover(root), quiet=True)
        roots.append(RepoPaths.discover(root).db_path)
    source, target = (sqlite3.connect(path) for path in roots)
    source.row_factory = target.row_factory = sqlite3.Row
    source.execute(
        "INSERT INTO signals(file_id, kind, signal, caller_symbol_id, line, col) "
        "SELECT file_id, 'emit', 'COMSIG_TOOL(TOOL_SAW)', id, 2, 1 FROM symbols WHERE name = 'ported'"
    )

    symbol = ("/obj/item/proc/ported", "proc")
    assert port_deps._missing_signals(target, source, *symbol) == []

    target.execute("DELETE FROM defines")
    (missing,) = port_deps._missing_signals(target, source, *symbol)
    assert (missing.name, missing.define, missing.defined) == ("COMSIG_TOOL(TOOL_SAW)", "COMSIG_TOOL", False)


def test_a_signal_held_in_a_var_is_not_reported(tmp_path: Path) -> None:
    source = "/obj/item/proc/ported(signal_type)\n\tSEND_SIGNAL(src, signal_type)\n"

    assert _signals(tmp_path, source, "/obj/item\n") == []


def test_the_text_output_says_why_a_signal_does_not_work(tmp_path: Path) -> None:
    output = " ".join(
        _run(tmp_path, DEFINE + SENDER + LISTENER, "/obj/item\n", "/obj/item/proc/ported").split()
    )

    assert "missing signals 1 not working in target yet" in output
    assert "COMSIG_PING: no #define; never sent, upstream sends it from /obj/machine/proc/fire" in output
