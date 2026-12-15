"""Readers never see a half-built index (RISKS R8).

The indexer writes files, dedupes repeated type declarations and resolves call
edges in one transaction. These tests pause the writer between those phases
and read the database from a second connection and from a second process:
every reader must see the previous complete index, never duplicate type rows
or call edges that have not been resolved yet.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest
from typer.testing import CliRunner

from oracle import indexer, store
from oracle.cli import app
from oracle.config import RepoPaths
from oracle.indexer import ensure_fresh, run_index

runner = CliRunner()

BASE = "/proc/helper()\n\treturn 0\n\n/obj/item/proc/go()\n\thelper()\n"
# Re-declares /obj/item (and so /obj): duplicate type rows until dedupe runs.
# Its call is unresolved until resolve_all runs.
ADDED = "/obj/item\n\tvar/x = 1\n\n/obj/item/proc/later()\n\thelper()\n"

# Runs in a separate Python process against a read-only handle.
PROBE = r"""
import json, sqlite3, sys
conn = sqlite3.connect(f"file:{sys.argv[1]}?mode=ro", uri=True)
conn.execute("PRAGMA busy_timeout = 5000")
print(json.dumps({
    "dup_types": conn.execute(
        "SELECT COUNT(*) FROM (SELECT path FROM symbols WHERE kind = 'type' "
        "GROUP BY path HAVING COUNT(*) > 1)").fetchone()[0],
    "null_helper_calls": conn.execute(
        "SELECT COUNT(*) FROM calls WHERE callee_raw = 'helper' AND callee_path IS NULL"
    ).fetchone()[0],
    "procs": sorted(r[0] for r in conn.execute("SELECT path FROM symbols WHERE kind = 'proc'")),
    "needs_resolve": (conn.execute(
        "SELECT value FROM meta WHERE key = 'needs_resolve'").fetchone() or ["0"])[0],
}))
"""

OLD_PROCS = ["/obj/item/proc/go", "/proc/helper"]
NEW_PROCS = ["/obj/item/proc/go", "/obj/item/proc/later", "/proc/helper"]


def _indexed(tmp_path: Path) -> RepoPaths:
    (tmp_path / "a.dm").write_text(BASE, encoding="utf-8")
    paths = RepoPaths.discover(tmp_path)
    run_index(paths, quiet=True)
    return paths


def _probe_in_process(db_path: Path) -> dict:
    conn = store.connect_readonly(db_path)
    try:
        store.begin_read(conn)
        return {
            "dup_types": conn.execute(
                "SELECT COUNT(*) FROM (SELECT path FROM symbols WHERE kind = 'type' "
                "GROUP BY path HAVING COUNT(*) > 1)"
            ).fetchone()[0],
            "null_helper_calls": conn.execute(
                "SELECT COUNT(*) FROM calls WHERE callee_raw = 'helper' AND callee_path IS NULL"
            ).fetchone()[0],
            "procs": sorted(
                r[0] for r in conn.execute("SELECT path FROM symbols WHERE kind = 'proc'")
            ),
        }
    finally:
        conn.close()


def _probe_in_subprocess(db_path: Path) -> dict:
    out = subprocess.run(
        [sys.executable, "-c", PROBE, str(db_path)],
        check=True, capture_output=True, text=True, timeout=60,
    )
    return json.loads(out.stdout)


def _pause_between_phases(monkeypatch: pytest.MonkeyPatch, reader) -> list[str]:
    """Run *reader* at every phase boundary after the file writes."""
    seen: list[str] = []
    real_dedupe = indexer._dedupe
    real_resolve = indexer.resolve_all

    def dedupe(conn, *args, **kwargs):
        reader()
        seen.append("before dedupe")
        return real_dedupe(conn, *args, **kwargs)

    def resolve(conn, *args, **kwargs):
        reader()
        seen.append("before resolve")
        result = real_resolve(conn, *args, **kwargs)
        reader()
        seen.append("after resolve")
        return result

    monkeypatch.setattr(indexer, "_dedupe", dedupe)
    monkeypatch.setattr(indexer, "resolve_all", resolve)
    return seen


@pytest.mark.parametrize("refresh", ["run_index", "ensure_fresh"])
def test_a_concurrent_reader_sees_only_complete_indexes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, refresh: str
) -> None:
    paths = _indexed(tmp_path)
    (tmp_path / "b.dm").write_text(ADDED, encoding="utf-8")

    def reader() -> None:
        for probe in (_probe_in_process, _probe_in_subprocess):
            state = probe(paths.db_path)
            assert state["dup_types"] == 0
            assert state["null_helper_calls"] == 0
            # The previous index, whole: the new file is not visible yet.
            assert state["procs"] == OLD_PROCS
        # A CLI reader answers from that index instead of refusing.
        result = runner.invoke(app, ["-r", str(tmp_path), "find", "/obj/item/proc/"])
        assert result.exit_code == 0, result.output
        assert "/obj/item/proc/go" in result.output
        assert "/obj/item/proc/later" not in result.output

    seen = _pause_between_phases(monkeypatch, reader)
    if refresh == "run_index":
        run_index(paths, quiet=True)
    else:
        assert ensure_fresh(paths) is not None
    assert seen == ["before dedupe", "before resolve", "after resolve"]

    monkeypatch.undo()
    state = _probe_in_subprocess(paths.db_path)
    assert state["dup_types"] == 0
    assert state["null_helper_calls"] == 0
    assert state["procs"] == NEW_PROCS
    assert state["needs_resolve"] == "0"


def test_a_forced_rebuild_keeps_serving_the_old_index(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths = _indexed(tmp_path)
    (tmp_path / "b.dm").write_text(ADDED, encoding="utf-8")

    def reader() -> None:
        # Not the dropped, empty tables: the previous index, complete.
        state = _probe_in_subprocess(paths.db_path)
        assert state["procs"] == OLD_PROCS
        assert state["dup_types"] == 0
        assert state["null_helper_calls"] == 0

    seen = _pause_between_phases(monkeypatch, reader)
    run_index(paths, force=True, quiet=True)
    assert seen == ["before dedupe", "before resolve", "after resolve"]
    monkeypatch.undo()
    assert _probe_in_subprocess(paths.db_path)["procs"] == NEW_PROCS


def test_a_first_build_in_progress_refuses_with_a_clear_message(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "a.dm").write_text(BASE, encoding="utf-8")
    paths = RepoPaths.discover(tmp_path)

    def reader() -> None:
        result = runner.invoke(app, ["-r", str(tmp_path), "find", "helper"])
        assert result.exit_code == 2
        assert "still being built" in result.output

    seen = _pause_between_phases(monkeypatch, reader)
    run_index(paths, quiet=True)
    assert seen == ["before dedupe", "before resolve", "after resolve"]
    monkeypatch.undo()
    result = runner.invoke(app, ["-r", str(tmp_path), "find", "helper"])
    assert result.exit_code == 0


@pytest.mark.parametrize("refresh", ["run_index", "ensure_fresh"])
def test_a_failed_refresh_rolls_back_to_the_previous_index(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, refresh: str
) -> None:
    paths = _indexed(tmp_path)
    (tmp_path / "b.dm").write_text(ADDED, encoding="utf-8")

    def crash(conn, *args, **kwargs):
        raise RuntimeError("simulated crash during call resolution")

    monkeypatch.setattr(indexer, "resolve_all", crash)
    with pytest.raises(RuntimeError, match="simulated crash"):
        run_index(paths, quiet=True) if refresh == "run_index" else ensure_fresh(paths)
    monkeypatch.undo()

    state = _probe_in_subprocess(paths.db_path)
    assert state == {
        "dup_types": 0, "null_helper_calls": 0, "procs": OLD_PROCS, "needs_resolve": "0",
    }
    result = runner.invoke(app, ["-r", str(tmp_path), "find", "go"])
    assert result.exit_code == 0

    # The rolled-back file rows left b.dm unknown, so the next refresh retries it.
    assert ensure_fresh(paths) is not None
    assert _probe_in_subprocess(paths.db_path)["procs"] == NEW_PROCS


def test_a_marker_from_an_older_build_still_refuses_then_is_cleared(tmp_path: Path) -> None:
    # Builds before the one-transaction indexer committed file rows and
    # `needs_resolve = 1` before resolving; a crash left that state behind.
    paths = _indexed(tmp_path)
    conn = store.connect(paths.db_path)
    store.set_meta(conn, "needs_resolve", "1")
    conn.execute("UPDATE calls SET callee_path = NULL, resolution = 'unresolved'")
    conn.commit()
    conn.close()

    result = runner.invoke(app, ["-r", str(tmp_path), "find", "go"])
    assert result.exit_code == 2
    assert "interrupted" in result.output

    assert ensure_fresh(paths) is not None
    state = _probe_in_subprocess(paths.db_path)
    assert state["needs_resolve"] == "0"
    assert state["null_helper_calls"] == 0
    result = runner.invoke(app, ["-r", str(tmp_path), "find", "go"])
    assert result.exit_code == 0
