from __future__ import annotations

import asyncio
import json
import sqlite3
from pathlib import Path

import pytest
from typer.testing import CliRunner

from helpers import add_symbol
from oracle import store

pytest.importorskip("mcp")

from oracle.cli import app  # noqa: E402
from oracle.config import RepoPaths  # noqa: E402
from oracle.mcp_server import MAX_QUERY_CHARS, MAX_RESPONSE_CHARS, _bound, _cap, create_server  # noqa: E402

runner = CliRunner()


def _server(tmp_path: Path):
    db_path = tmp_path / "oracle.db"
    conn = store.connect(db_path)
    store.init_schema(conn)
    file_id = store.insert_file(conn, "code/test.dm", 10, "abc", 0.0)
    add_symbol(conn, file_id, "proc", "/obj/item/proc/attack_self", start_line=5, end_line=8)
    conn.commit()
    conn.close()
    return create_server(RepoPaths(root=tmp_path, db_path=db_path), auto_refresh=False)


def _call(server, name: str, args: dict) -> str:
    result = asyncio.run(server.call_tool(name, args))
    return result.content[0].text if hasattr(result, "content") else str(result)


def test_bound_clamps_both_ends() -> None:
    assert _bound(10**9, 1, 200) == 200
    assert _bound(-5, 1, 200) == 1
    assert _bound(7, 1, 200) == 7


def test_cap_leaves_small_output_alone() -> None:
    assert _cap('{"a": 1}') == '{"a": 1}'


def test_cap_turns_oversized_json_into_a_json_error() -> None:
    big = "[" + "x" * (MAX_RESPONSE_CHARS + 10) + "]"
    parsed = json.loads(_cap(big))
    assert "too large" in parsed["error"]


def test_cap_marks_oversized_markdown_as_truncated() -> None:
    big = "# bundle\n" + "x" * (MAX_RESPONSE_CHARS + 10)
    out = _cap(big)
    assert out.startswith("# bundle")
    assert "truncated" in out
    assert len(out) < MAX_RESPONSE_CHARS + 500


def test_search_rejects_an_overlong_query(tmp_path: Path) -> None:
    server = _server(tmp_path)
    out = json.loads(_call(server, "oracle_search", {"query_text": "a" * (MAX_QUERY_CHARS + 1)}))
    assert "longer than" in out["error"]


def test_huge_limits_are_accepted_not_passed_through(tmp_path: Path) -> None:
    server = _server(tmp_path)
    out = _call(server, "oracle_find", {"pattern": "attack_self", "limit": 10**9})
    assert json.loads(out)[0]["path"] == "/obj/item/proc/attack_self"


def test_query_tools_use_a_read_only_connection(tmp_path: Path) -> None:
    db_path = tmp_path / "oracle.db"
    conn = store.connect(db_path)
    store.init_schema(conn)
    conn.commit()
    conn.close()

    ro = store.connect_readonly(db_path)
    try:
        with pytest.raises(sqlite3.OperationalError):
            ro.execute("INSERT INTO meta(key, value) VALUES('x', 'y')")
        ro.execute("SELECT COUNT(*) FROM symbols").fetchone()
    finally:
        ro.close()


def test_network_transport_needs_explicit_opt_in(tmp_path: Path) -> None:
    db_path = tmp_path / "oracle.db"
    conn = store.connect(db_path)
    store.init_schema(conn)
    conn.commit()
    conn.close()

    result = runner.invoke(app, ["-r", str(tmp_path), "mcp", "--transport", "sse"])
    assert result.exit_code == 2
    assert "--allow-network" in result.output

    result = runner.invoke(app, ["-r", str(tmp_path), "mcp", "--transport", "carrier-pigeon"])
    assert result.exit_code == 2


def test_search_ranks_plain_questions_by_default(tmp_path: Path) -> None:
    server = _server(tmp_path)
    # "attack self" has no full-text row in this fixture; only path matching finds it.
    def search(**args: object) -> list[dict]:
        return json.loads(_call(server, "oracle_search", args))

    default = search(query_text="attack self")
    assert default[0]["path"] == "/obj/item/proc/attack_self"
    assert set(default[0]) >= {"path", "snippet"}
    assert search(query_text="attack self", ranked=False) == []
    # One word and FTS5 syntax stay full-text lookups unless asked otherwise.
    assert search(query_text="attack_self") == []
    assert search(query_text="attack AND self") == []
    assert search(query_text="attack_self", ranked=True) == default[:1]
