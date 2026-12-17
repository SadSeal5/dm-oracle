from __future__ import annotations

import sqlite3
from pathlib import Path

from oracle import context, store


def _conn() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    store.init_schema(conn)
    return conn


def test_function_macro_keeps_its_parenthesis_attached(tmp_path: Path) -> None:
    (tmp_path / "code").mkdir()
    source = (
        "#define HAS_TRAIT(target, trait) (target?._status_traits?[trait] ? TRUE : FALSE)\n"
        "#define COMPONENT_IGNORE_CHANGE (1<<0)\n"
        "#define SEND_SIGNAL(target, sigtype, arguments...) \\\n"
        "\t( !target._listen_lookup?[sigtype] ? NONE : target._SendSignal(sigtype) )\n"
    )
    (tmp_path / "code" / "signals.dm").write_text(source, encoding="utf-8")
    conn = _conn()
    file_id = store.insert_file(conn, "code/signals.dm", 4, "abc", 0.0)
    store.insert_defines(
        conn,
        [
            (file_id, "HAS_TRAIT", "(target, trait) (target?._status_traits?[trait] ? TRUE : FALSE)", 1),
            (file_id, "COMPONENT_IGNORE_CHANGE", "(1<<0)", 2),
            (file_id, "SEND_SIGNAL", "(target, sigtype, arguments...) ( !target._listen_lookup?[sigtype] ? NONE : target._SendSignal(sigtype) )", 3),
        ],
    )
    body = "if(HAS_TRAIT(src, TRAIT_X)) return SEND_SIGNAL(src, COMSIG) & COMPONENT_IGNORE_CHANGE"
    lines = context._referenced_defines(conn, body, tmp_path)
    conn.close()
    assert lines[0] == source.splitlines()[0]
    # Source order of the body: SEND_SIGNAL comes before COMPONENT_IGNORE_CHANGE.
    assert lines[1].splitlines() == [
        "#define SEND_SIGNAL(target, sigtype, arguments...) \\",
        "\t( !target._listen_lookup?[sigtype] ? NONE : target._SendSignal(sigtype) )",
    ]
    assert lines[2] == "#define COMPONENT_IGNORE_CHANGE (1<<0)"


def test_missing_file_falls_back_to_stored_value() -> None:
    conn = _conn()
    file_id = store.insert_file(conn, "code/gone.dm", 1, "abc", 0.0)
    store.insert_defines(conn, [(file_id, "TRAIT_X", '"x"', 1)])
    lines = context._referenced_defines(conn, "TRAIT_X", None)
    conn.close()
    assert lines == ['#define TRAIT_X "x"']
