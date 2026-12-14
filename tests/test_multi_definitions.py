"""A proc path declared more than once: impact and show say so, and find every caller."""

from __future__ import annotations

import sqlite3
from pathlib import Path

from typer.testing import CliRunner

from helpers import add_call, add_symbol
from oracle import query, store
from oracle.cli import app
from oracle.config import RepoPaths

runner = CliRunner()
SHARED = "/obj/item/proc/shared"


def _build(conn: sqlite3.Connection) -> None:
    """`shared` is declared in a.dm and b.dm; `use` in c.dm calls it."""
    a = store.insert_file(conn, "a.dm", 50, "a", 0.0)
    b = store.insert_file(conn, "b.dm", 50, "b", 0.0)
    c = store.insert_file(conn, "c.dm", 50, "c", 0.0)
    add_symbol(conn, a, "proc", SHARED, parent="/obj/item", start_line=5, end_line=8)
    add_symbol(conn, b, "proc", SHARED, parent="/obj/item", start_line=3, end_line=6)
    use = add_symbol(conn, c, "proc", "/mob/proc/use", parent="/mob", start_line=1, end_line=4)
    add_call(conn, c, use, "shared", line=2)
    conn.execute(
        "UPDATE calls SET callee_path = ?, resolution = 'exact' WHERE callee_raw = 'shared'",
        (SHARED,),
    )
    conn.commit()


def test_impact_reports_every_declaration_and_finds_their_callers(conn: sqlite3.Connection) -> None:
    _build(conn)
    root = query.impact(conn, SHARED, max_depth=2)
    assert root is not None
    assert [(hit.file, hit.start_line) for hit in root.declarations] == [("a.dm", 5), ("b.dm", 3)]
    assert root.alternatives == []
    assert any(child.symbol.path == "/mob/proc/use" for child in root.children)


def test_a_fallback_match_lists_the_alternatives(conn: sqlite3.Connection) -> None:
    _build(conn)
    # A bare name matches by suffix. The shortest path is the root, and the
    # declarations of the other path are reported as alternatives.
    add_symbol(conn, store.insert_file(conn, "d.dm", 10, "d", 0.0), "proc", "/mob/proc/shared",
               parent="/mob", start_line=1, end_line=2)
    conn.commit()
    root = query.impact(conn, "shared", max_depth=1)
    assert root is not None
    assert root.symbol.path == "/mob/proc/shared"
    assert root.declarations == [root.symbol]
    assert {hit.path for hit in root.alternatives} == {SHARED}
    assert len(root.alternatives) == 2


def _disk_index(tmp_path: Path, conn: sqlite3.Connection) -> None:
    """Copy the in-memory fixture to the database path the CLI reads."""
    db_path = RepoPaths.discover(tmp_path).db_path
    db_path.parent.mkdir(parents=True, exist_ok=True)
    disk = store.connect(db_path)
    store.init_schema(disk)
    conn.backup(disk)
    disk.close()


def test_impact_cli_says_how_many_declarations(tmp_path: Path, conn: sqlite3.Connection) -> None:
    _build(conn)
    _disk_index(tmp_path, conn)
    result = runner.invoke(app, ["-r", str(tmp_path), "impact", SHARED])
    assert result.exit_code == 0, result.output
    assert "2 declarations" in result.output
    assert "callers of all of them" in result.output


def test_show_labels_each_declaration(tmp_path: Path, conn: sqlite3.Connection) -> None:
    _build(conn)
    _disk_index(tmp_path, conn)
    (tmp_path / "a.dm").write_text("x\n" * 10, encoding="utf-8")
    (tmp_path / "b.dm").write_text("x\n" * 10, encoding="utf-8")
    result = runner.invoke(app, ["-r", str(tmp_path), "show", "--no-source", SHARED])
    assert result.exit_code == 0, result.output
    assert "2 declarations of" in result.output
    assert "symbol 1 of 2" in result.output and "symbol 2 of 2" in result.output


def test_mcp_impact_lists_declarations_and_alternatives(tmp_path: Path, conn: sqlite3.Connection) -> None:
    import asyncio
    import json

    import pytest

    pytest.importorskip("mcp")
    from oracle.mcp_server import create_server

    _build(conn)
    _disk_index(tmp_path, conn)
    server = create_server(RepoPaths.discover(tmp_path), auto_refresh=False)
    result = asyncio.run(server.call_tool("oracle_impact", {"symbol_path": SHARED}))
    text = result.content[0].text if hasattr(result, "content") else str(result)
    payload = json.loads(text)
    assert payload["declarations"] == [
        {"file": "a.dm", "line": 5},
        {"file": "b.dm", "line": 3},
    ]
    assert "alternatives" not in payload
