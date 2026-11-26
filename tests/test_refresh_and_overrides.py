from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from helpers import add_symbol
from oracle import store
from oracle.config import RepoPaths
from oracle.indexer import ensure_fresh, run_index
from oracle.query import overrides

pytest.importorskip("mcp")

from oracle.mcp_server import create_server  # noqa: E402


def _write(root: Path, name: str, text: str) -> None:
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _repo(tmp_path: Path) -> RepoPaths:
    return RepoPaths.discover(tmp_path)


SOURCE = (
    "/obj/item/thing\n"
    "\tvar/name = \"thing\"\n"
    "\n"
    "/obj/item/thing/proc/base()\n"
    "\treturn\n"
)


def test_ensure_fresh_is_a_noop_when_nothing_changed(tmp_path: Path) -> None:
    _write(tmp_path, "code/a.dm", SOURCE)
    paths = _repo(tmp_path)
    run_index(paths, quiet=True)

    assert ensure_fresh(paths) is None


def test_ensure_fresh_picks_up_edits_and_deletions(tmp_path: Path) -> None:
    _write(tmp_path, "code/a.dm", SOURCE)
    _write(tmp_path, "code/b.dm", "/obj/item/other\n\tvar/x = 1\n")
    paths = _repo(tmp_path)
    run_index(paths, quiet=True)

    _write(tmp_path, "code/a.dm", SOURCE + "/obj/item/thing/proc/added()\n\treturn\n")
    (tmp_path / "code" / "b.dm").unlink()

    report = ensure_fresh(paths)
    assert report is not None
    assert report.files_indexed == 1
    assert report.files_removed == 1

    conn = store.connect(paths.db_path)
    try:
        assert conn.execute(
            "SELECT 1 FROM symbols WHERE path = '/obj/item/thing/proc/added'"
        ).fetchone()
        assert conn.execute(
            "SELECT 1 FROM symbols WHERE path = '/obj/item/other'"
        ).fetchone() is None
    finally:
        conn.close()

    # A second call is a no-op: the refresh is idempotent.
    assert ensure_fresh(paths) is None


def test_ensure_fresh_treats_a_touch_without_change_as_fresh(tmp_path: Path) -> None:
    _write(tmp_path, "code/a.dm", SOURCE)
    paths = _repo(tmp_path)
    run_index(paths, quiet=True)

    # Rewrite the same content: mtime and size change, the SHA-1 does not.
    _write(tmp_path, "code/a.dm", SOURCE)
    assert ensure_fresh(paths) is None

    conn = store.connect(paths.db_path)
    try:
        # The fingerprint was refreshed from the walk, so the stored size
        # matches the file on disk (not the in-memory string).
        size = conn.execute("SELECT size FROM files").fetchone()["size"]
        assert size == (tmp_path / "code" / "a.dm").stat().st_size
    finally:
        conn.close()


def test_run_index_skips_unchanged_files_without_reading(tmp_path: Path) -> None:
    _write(tmp_path, "code/a.dm", SOURCE)
    paths = _repo(tmp_path)
    first = run_index(paths, quiet=True)
    assert first.files_indexed == 1

    second = run_index(paths, quiet=True)
    assert second.files_indexed == 0
    assert second.files_skipped == 1


def test_ensure_fresh_rejects_an_old_schema(tmp_path: Path) -> None:
    _write(tmp_path, "code/a.dm", SOURCE)
    paths = _repo(tmp_path)
    run_index(paths, quiet=True)

    conn = store.connect(paths.db_path)
    store.set_meta(conn, "schema_version", "2")
    conn.commit()
    conn.close()

    with pytest.raises(store.SchemaMismatch):
        ensure_fresh(paths)


OVERRIDE_SOURCE = """\
/obj/item
\tvar/force = 0

/obj/item/proc/attack_self(mob/user)
\treturn

/obj/item/sword
\tforce = 10

/obj/item/sword/attack_self(mob/user)
\t..()
\tuser.adjust_stamina(force)

/obj/item/shield/attack_self(mob/user)
\treturn

/obj/item/sword/flaming/attack_self(mob/user)
\t..()

/obj/machinery/proc/attack_self(mob/user)
\treturn
"""


def test_overrides_lists_descendants_with_parent_call_status(tmp_path: Path) -> None:
    _write(tmp_path, "code/item.dm", OVERRIDE_SOURCE)
    paths = _repo(tmp_path)
    run_index(paths, quiet=True)

    conn = store.connect(paths.db_path)
    try:
        items = overrides(conn, "/obj/item/proc/attack_self")
        assert [item.path for item in items] == [
            "/obj/item/shield/proc/attack_self",
            "/obj/item/sword/flaming/proc/attack_self",
            "/obj/item/sword/proc/attack_self",
        ]
        by_path = {item.path: item for item in items}
        assert by_path["/obj/item/sword/proc/attack_self"].calls_parent is True
        assert by_path["/obj/item/sword/proc/attack_self"].breaks_chain is False
        # The shield override never calls ..(): the chain is broken.
        assert by_path["/obj/item/shield/proc/attack_self"].calls_parent is False
        assert by_path["/obj/item/shield/proc/attack_self"].breaks_chain is True
        # /obj/machinery is not a descendant of /obj/item.
    finally:
        conn.close()


def test_overrides_accepts_a_name_and_rejects_unrelated_families(tmp_path: Path) -> None:
    _write(tmp_path, "code/item.dm", OVERRIDE_SOURCE)
    paths = _repo(tmp_path)
    run_index(paths, quiet=True)

    conn = store.connect(paths.db_path)
    try:
        # A bare name resolves through get_symbol to the canonical base.
        items = overrides(conn, "attack_self")
        assert {item.path for item in items} >= {"/obj/item/sword/proc/attack_self"}
        assert all("/obj/item" in item.path for item in items)
        assert overrides(conn, "/obj/item/proc/nothing_here") == []
    finally:
        conn.close()


def test_overrides_command_json_round_trips(tmp_path: Path) -> None:
    from typer.testing import CliRunner

    from oracle.cli import app

    _write(tmp_path, "code/item.dm", OVERRIDE_SOURCE)
    paths = _repo(tmp_path)
    run_index(paths, quiet=True)

    runner = CliRunner()
    result = runner.invoke(
        app, ["-r", str(tmp_path), "overrides", "/obj/item/proc/attack_self", "--json"]
    )
    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert {item["path"] for item in payload} == {
        "/obj/item/shield/proc/attack_self",
        "/obj/item/sword/flaming/proc/attack_self",
        "/obj/item/sword/proc/attack_self",
    }
    breaking = [item for item in payload if item["breaks_chain"]]
    assert [item["path"] for item in breaking] == ["/obj/item/shield/proc/attack_self"]
    assert breaking[0]["calls_parent"] is False


def test_overrides_command_exits_nonzero_without_overrides(tmp_path: Path) -> None:
    from typer.testing import CliRunner

    from oracle.cli import app

    _write(tmp_path, "code/a.dm", SOURCE)
    paths = _repo(tmp_path)
    run_index(paths, quiet=True)

    runner = CliRunner()
    # /obj/item/thing has no descendant types, so nothing can override it.
    result = runner.invoke(
        app, ["-r", str(tmp_path), "overrides", "/obj/item/thing/proc/base"]
    )
    assert result.exit_code == 1
    assert "no overrides" in result.output


def _server(tmp_path: Path):
    db_path = tmp_path / "oracle.db"
    conn = store.connect(db_path)
    store.init_schema(conn)
    file_id = store.insert_file(conn, "code/test.dm", 10, "abc", 0.0, size=-1)
    add_symbol(conn, file_id, "proc", "/obj/item/proc/attack_self", start_line=5, end_line=8)
    add_symbol(conn, file_id, "type", "/obj/item", start_line=1, end_line=3)
    conn.commit()
    conn.close()
    return create_server(
        RepoPaths(root=tmp_path, db_path=db_path), auto_refresh=False
    )


def test_mcp_exposes_the_phase2_tools(tmp_path: Path) -> None:
    import asyncio

    server = _server(tmp_path)
    tools = asyncio.run(server.list_tools())
    names = {tool.name for tool in tools}
    assert {
        "oracle_outline",
        "oracle_port",
        "oracle_ci",
        "oracle_overrides",
    } <= names


def test_outline_tool_returns_symbols_without_source(tmp_path: Path) -> None:
    import asyncio

    server = _server(tmp_path)
    result = asyncio.run(server.call_tool("oracle_outline", {"file": "code/test.dm"}))
    payload = json.loads(result.content[0].text)
    assert payload[0]["path"] == "/obj/item"
    assert payload[1]["path"] == "/obj/item/proc/attack_self"
    assert "source" not in payload[0]


def test_outline_tool_reports_a_missing_file(tmp_path: Path) -> None:
    import asyncio

    server = _server(tmp_path)
    result = asyncio.run(server.call_tool("oracle_outline", {"file": "nope.dm"}))
    payload = json.loads(result.content[0].text)
    assert "error" in payload


def test_overrides_tool_reports_an_empty_family(tmp_path: Path) -> None:
    import asyncio

    server = _server(tmp_path)
    result = asyncio.run(
        server.call_tool("oracle_overrides", {"symbol_path": "/obj/item/proc/attack_self"})
    )
    payload = json.loads(result.content[0].text)
    assert payload == {"symbol": "/obj/item/proc/attack_self", "overrides": []}


def test_ci_tool_returns_json_for_a_clean_tree(tmp_path: Path) -> None:
    import asyncio

    server = _server(tmp_path)
    result = asyncio.run(server.call_tool("oracle_ci", {"base": "HEAD"}))
    payload = json.loads(result.content[0].text)
    # tmp_path is not a git repo, so git_diff fails and the tool answers with
    # the standard error object — never a traceback.
    assert "error" in payload


def test_mcp_tool_calls_refresh_a_stale_index(tmp_path: Path) -> None:
    """An agent edits code between two tool calls and is answered fresh."""
    import asyncio

    _write(tmp_path, "code/a.dm", SOURCE)
    paths = _repo(tmp_path)
    run_index(paths, quiet=True)

    server = create_server(paths, auto_refresh=True)

    def find(pattern: str) -> list:
        result = asyncio.run(server.call_tool("oracle_find", {"pattern": pattern}))
        return json.loads(result.content[0].text)

    assert find("added_later") == []

    # The edit happens after the index was built.
    _write(tmp_path, "code/a.dm", SOURCE + "/obj/item/thing/proc/added_later()\n\treturn\n")

    hits = find("added_later")
    assert [hit["path"] for hit in hits] == ["/obj/item/thing/proc/added_later"]

    # Deleting the symbol again is picked up too.
    _write(tmp_path, "code/a.dm", SOURCE)
    assert find("added_later") == []
