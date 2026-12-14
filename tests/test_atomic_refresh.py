"""A half-built index must refuse to answer, not report a partial graph."""

from __future__ import annotations

from pathlib import Path

import pytest
from typer.testing import CliRunner

from oracle import indexer, store
from oracle.cli import app
from oracle.config import RepoPaths
from oracle.indexer import run_index

runner = CliRunner()


def _write(tmp_path: Path) -> RepoPaths:
    (tmp_path / "a.dm").write_text("/obj/item/proc/attack_self()\n\treturn 0\n", encoding="utf-8")
    paths = RepoPaths.discover(tmp_path)
    run_index(paths, quiet=True)
    return paths


def test_a_completed_index_answers(tmp_path: Path) -> None:
    _write(tmp_path)
    result = runner.invoke(app, ["-r", str(tmp_path), "find", "attack_self"])
    assert result.exit_code == 0


def test_an_interrupted_refresh_refuses_to_answer(tmp_path: Path, monkeypatch) -> None:
    paths = _write(tmp_path)
    (tmp_path / "a.dm").write_text("/obj/item/proc/attack_self()\n\treturn 1\n", encoding="utf-8")

    def crash(conn):
        raise RuntimeError("simulated crash during call resolution")

    monkeypatch.setattr(indexer, "resolve_all", crash)
    with pytest.raises(RuntimeError):
        run_index(paths, quiet=True)

    conn = store.connect(paths.db_path)
    try:
        with pytest.raises(store.IndexIncomplete):
            store.ensure_complete(conn)
    finally:
        conn.close()

    result = runner.invoke(app, ["-r", str(tmp_path), "find", "attack_self"])
    assert result.exit_code == 2
    assert "refreshed" in result.output or "interrupted" in result.output


def test_a_later_full_index_restores_answers(tmp_path: Path, monkeypatch) -> None:
    paths = _write(tmp_path)
    monkeypatch.setattr(indexer, "resolve_all", lambda conn: (_ for _ in ()).throw(RuntimeError("x")))
    (tmp_path / "a.dm").write_text("/obj/item/proc/attack_self()\n\treturn 1\n", encoding="utf-8")
    with pytest.raises(RuntimeError):
        run_index(paths, quiet=True)
    monkeypatch.undo()

    run_index(paths, quiet=True)
    result = runner.invoke(app, ["-r", str(tmp_path), "find", "attack_self"])
    assert result.exit_code == 0
