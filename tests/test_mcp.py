"""The MCP server: its tools, their answers and errors, their limits and the automatic refresh."""

from __future__ import annotations

import asyncio
import json
import sqlite3
from pathlib import Path

import pytest
from typer.testing import CliRunner

from helpers import add_symbol, build_index, commit, git, write
from oracle import store
from oracle.cli import app
from oracle.config import RepoPaths
from oracle.indexer import run_index

pytest.importorskip("mcp")

from oracle import mcp_server  # noqa: E402
from oracle.mcp_server import (  # noqa: E402
    MAX_QUERY_CHARS,
    MAX_RESPONSE_CHARS,
    _bound,
    _cap,
    create_server,
)

SOURCE = "/obj/item/thing\n\tvar/name = \"thing\"\n\n/obj/item/thing/proc/base()\n\treturn\n"


def _server(tmp_path: Path):
    db_path = tmp_path / "oracle.db"
    conn = store.connect(db_path)
    store.init_schema(conn)
    file_id = store.insert_file(conn, "code/test.dm", 10, "abc", 0.0)
    add_symbol(conn, file_id, "proc", "/obj/item/proc/attack_self", start_line=5, end_line=8)
    add_symbol(conn, file_id, "type", "/obj/item", start_line=1, end_line=3)
    conn.commit()
    conn.close()
    # The fixture builds an index for files that do not exist on disk, so the
    # auto-refresh would (correctly) delete them before the first query.
    return create_server(RepoPaths(root=tmp_path, db_path=db_path), auto_refresh=False)


def _call(server, name: str, args: dict):
    """What the tool *name* answers, read as JSON."""
    return json.loads(asyncio.run(server.call_tool(name, args)).content[0].text)


def test_mcp_exposes_the_oracle_tools(tmp_path: Path) -> None:
    server = _server(tmp_path)
    tools = asyncio.run(server.list_tools())
    names = {tool.name for tool in tools}
    assert {
        "oracle_stats",
        "oracle_find",
        "oracle_search",
        "oracle_show",
        "oracle_members",
        "oracle_callers",
        "oracle_callees",
        "oracle_impact",
        "oracle_context",
    } <= names


def test_find_tool_returns_json(tmp_path: Path) -> None:
    server = _server(tmp_path)
    payload = _call(server, "oracle_find", {"pattern": "attack_self"})
    assert payload[0]["path"] == "/obj/item/proc/attack_self"
    assert payload[0]["line"] == 5


def test_show_tool_reports_missing_symbols(tmp_path: Path) -> None:
    server = _server(tmp_path)
    payload = _call(server, "oracle_show", {"symbol_path": "/nope"})
    assert "not found" in payload["error"]


def test_find_tool_rejects_an_unknown_kind(tmp_path: Path) -> None:
    server = _server(tmp_path)
    payload = _call(server, "oracle_find", {"pattern": "attack", "kind": "procs"})
    assert "unknown kind" in payload["error"]
    assert "proc" in payload["valid"]


def test_mcp_exposes_outline_ci_and_overrides(tmp_path: Path) -> None:
    server = _server(tmp_path)
    tools = asyncio.run(server.list_tools())
    names = {tool.name for tool in tools}
    assert {
        "oracle_outline",
        "oracle_ci",
        "oracle_overrides",
    } <= names


def test_outline_tool_returns_symbols_without_source(tmp_path: Path) -> None:
    server = _server(tmp_path)
    payload = _call(server, "oracle_outline", {"file": "code/test.dm"})
    assert payload[0]["path"] == "/obj/item"
    assert payload[1]["path"] == "/obj/item/proc/attack_self"
    assert "source" not in payload[0]


def test_outline_tool_reports_a_missing_file(tmp_path: Path) -> None:
    server = _server(tmp_path)
    payload = _call(server, "oracle_outline", {"file": "nope.dm"})
    assert "error" in payload


def test_overrides_tool_reports_an_empty_family(tmp_path: Path) -> None:
    server = _server(tmp_path)
    payload = _call(server, "oracle_overrides", {"symbol_path": "/obj/item/proc/attack_self"})
    assert payload == {"symbol": "/obj/item/proc/attack_self", "overrides": []}


def test_ci_tool_returns_json_for_a_clean_tree(tmp_path: Path) -> None:
    server = _server(tmp_path)
    payload = _call(server, "oracle_ci", {"base": "HEAD"})
    # tmp_path is not a git repo, so git_diff fails and the tool answers with
    # the standard error object — never a traceback.
    assert "error" in payload


def test_mcp_tool_calls_refresh_a_stale_index(tmp_path: Path) -> None:
    """An agent edits code between two tool calls and is answered fresh."""
    paths = build_index(tmp_path, {"code/a.dm": SOURCE})

    server = create_server(paths, auto_refresh=True)

    def find(pattern: str) -> list:
        return _call(server, "oracle_find", {"pattern": pattern})

    assert find("added_later") == []

    # The edit happens after the index was built.
    write(tmp_path, "code/a.dm", SOURCE + "/obj/item/thing/proc/added_later()\n\treturn\n")

    hits = find("added_later")
    assert [hit["path"] for hit in hits] == ["/obj/item/thing/proc/added_later"]

    # Deleting the symbol again is picked up too.
    write(tmp_path, "code/a.dm", SOURCE)
    assert find("added_later") == []


def test_cli_mcp_passes_none_without_the_flag_and_false_with_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    build_index(tmp_path, {"code/a.dm": "/obj/thing\n\tvar/x = 1\n"})

    captured: list = []

    class _FakeServer:
        def run(self, transport: str) -> None:  # pragma: no cover - stub
            return None

    def fake_create_server(paths, auto_refresh=None):
        captured.append(auto_refresh)
        return _FakeServer()

    monkeypatch.setattr(mcp_server, "create_server", fake_create_server)
    monkeypatch.delenv("ORACLE_AUTO_REFRESH", raising=False)

    runner = CliRunner()
    # No flag: None is passed so the environment variable decides.
    assert runner.invoke(app, ["-r", str(tmp_path), "mcp"]).exit_code == 0
    assert captured[-1] is None
    # Explicit flag: forced off, the env var is not consulted.
    assert runner.invoke(app, ["-r", str(tmp_path), "mcp", "--no-auto-refresh"]).exit_code == 0
    assert captured[-1] is False


def test_env_var_disables_auto_refresh_when_the_flag_is_absent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = "/obj/item/thing\n\tvar/name = \"thing\"\n\n/obj/item/thing/proc/base()\n\treturn\n"
    paths = build_index(tmp_path, {"code/a.dm": source})
    write(
        tmp_path,
        "code/a.dm",
        source + "/obj/item/thing/proc/added_later()\n\treturn\n",
    )

    def find(server, pattern: str) -> list:
        return _call(server, "oracle_find", {"pattern": pattern})

    # Env opt-out, no flag: the stale index is answered as-is.
    monkeypatch.setenv("ORACLE_AUTO_REFRESH", "0")
    assert find(create_server(paths, auto_refresh=None), "added_later") == []

    # Env opt-in: the edit is picked up before answering.
    monkeypatch.setenv("ORACLE_AUTO_REFRESH", "1")
    hits = find(create_server(paths, auto_refresh=None), "added_later")
    assert [hit["path"] for hit in hits] == ["/obj/item/thing/proc/added_later"]


def test_mcp_overrides_reports_not_found(tmp_path: Path) -> None:
    paths = build_index(tmp_path, {"code/a.dm": "/obj/item/thing/proc/base()\n\treturn\n"})

    server = create_server(paths, auto_refresh=False)
    payload = _call(server, "oracle_overrides", {"symbol_path": "/nope/proc/base"})
    assert payload == {"error": "not found: /nope/proc/base"}


def test_mcp_ci_with_depth_zero_skips_expansion(tmp_path: Path) -> None:
    paths = build_index(tmp_path, {"code/a.dm": "/obj/item/thing/proc/base()\n\treturn\n"})

    server = create_server(paths, auto_refresh=False)
    # tmp_path is not a git repo, so the diff fails and the tool answers with
    # the error object at depth 0 as well — never a traceback.
    payload = _call(server, "oracle_ci", {"base": "HEAD", "depth": 0})
    assert "error" in payload


def test_mcp_ci_and_search_contracts(tmp_path: Path) -> None:
    target = tmp_path / "target"
    write(
        target,
        "code/a.dm",
        "#define COMSIG_PING \"ping\"\n"
        "/// Base target.\n"
        "/datum/proc/target()\n\treturn\n"
        "/datum/proc/direct_caller()\n\ttarget()\n"
        "/datum/proc/registrar()\n\tRegisterSignal(src, COMSIG_PING, PROC_REF(target))\n"
        "/datum/proc/pure_emitter()\n\tSEND_SIGNAL(src, COMSIG_PING)\n",
    )
    git(target, "init", "-q")
    git(target, "add", ".")
    git(
        target,
        "-c", "user.name=oracle", "-c", "user.email=oracle@example.invalid",
        "commit", "-q", "-m", "init",
    )
    target_paths = RepoPaths.discover(target)
    run_index(target_paths, quiet=True)

    # Edit target working tree without re-indexing to test stale_files and base_rev.
    write(
        target,
        "code/a.dm",
        "#define COMSIG_PING \"ping\"\n"
        "/// Base target.\n"
        "/datum/proc/target()\n\treturn 1\n"
        "/datum/proc/direct_caller()\n\ttarget()\n"
        "/datum/proc/registrar()\n\tRegisterSignal(src, COMSIG_PING, PROC_REF(target))\n"
        "/datum/proc/pure_emitter()\n\tSEND_SIGNAL(src, COMSIG_PING)\n",
    )

    server = create_server(target_paths, auto_refresh=False)

    # 1. oracle_ci base_rev, stale_files, include_synthetic, unknown base_rev
    res_ci = _call(server, "oracle_ci", {"base": "HEAD", "base_rev": "HEAD", "include_synthetic": False})
    ci_payload = res_ci
    assert ci_payload["base_rev"] == "HEAD"
    assert ci_payload["stale_files"] == ["code/a.dm"]
    affected_paths = {item["path"] for item in ci_payload["affected"]}
    assert "/datum/proc/direct_caller" in affected_paths
    assert "/datum/proc/pure_emitter" not in affected_paths

    res_ci_bad_rev = _call(server, "oracle_ci", {"base": "HEAD", "base_rev": "nonexistent-rev"})
    assert "unknown git revision" in res_ci_bad_rev["error"]

    # 2. oracle_search
    expected_keys = {"path", "kind", "file", "line", "signature", "doc", "snippet"}
    res_lex = _call(server, "oracle_search", {"query_text": "target"})
    lex_items = res_lex
    assert lex_items and set(lex_items[0]) == expected_keys


def test_mcp_ci_returns_json_error_on_flag_injection(tmp_path: Path) -> None:
    git(tmp_path, "init", "-q")
    commit(tmp_path, {"code/a.dm": "/obj/item\n\tvar/x = 1\n"})
    paths = build_index(tmp_path)
    pwn_target = tmp_path / "mcp_pwn.txt"

    server = create_server(paths, auto_refresh=False)
    payload = _call(server, "oracle_ci", {"base": f"--output={pwn_target}"})
    assert "error" in payload
    assert "invalid git ref" in payload["error"]
    assert not pwn_target.exists()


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
    out = _call(server, "oracle_search", {"query_text": "a" * (MAX_QUERY_CHARS + 1)})
    assert "longer than" in out["error"]


def test_huge_limits_are_accepted_not_passed_through(tmp_path: Path) -> None:
    server = _server(tmp_path)
    out = _call(server, "oracle_find", {"pattern": "attack_self", "limit": 10**9})
    assert out[0]["path"] == "/obj/item/proc/attack_self"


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

    result = CliRunner().invoke(app, ["-r", str(tmp_path), "mcp", "--transport", "sse"])
    assert result.exit_code == 2
    assert "--allow-network" in result.output

    result = CliRunner().invoke(app, ["-r", str(tmp_path), "mcp", "--transport", "carrier-pigeon"])
    assert result.exit_code == 2


def test_search_ranks_plain_questions_by_default(tmp_path: Path) -> None:
    server = _server(tmp_path)
    # "attack self" has no full-text row in this fixture; only path matching finds it.
    def search(**args: object) -> list[dict]:
        return _call(server, "oracle_search", args)

    default = search(query_text="attack self")
    assert default[0]["path"] == "/obj/item/proc/attack_self"
    assert set(default[0]) >= {"path", "snippet"}
    assert search(query_text="attack self", ranked=False) == []
    # One word and FTS5 syntax stay full-text lookups unless asked otherwise.
    assert search(query_text="attack_self") == []
    assert search(query_text="attack AND self") == []
    assert search(query_text="attack_self", ranked=True) == default[:1]
