"""A file whose parse fails is quarantined, not recorded as a clean empty file."""

from __future__ import annotations

from pathlib import Path

import pytest
from typer.testing import CliRunner

from oracle import indexer, store
from oracle.cli import app
from oracle.config import RepoPaths
from oracle.indexer import FAILED_DIGEST_PREFIX, run_index
from oracle.parser import ParsedFile

runner = CliRunner()


@pytest.fixture
def broken_parser(monkeypatch: pytest.MonkeyPatch):
    """Make any source containing BROKEN fail to parse, like a parser exception."""
    real = indexer.parse_source

    def fake(data: bytes, rel: str, defines=None) -> ParsedFile:
        if b"BROKEN" in data:
            parsed = ParsedFile(path=rel, source=data)
            parsed.error = "RuntimeError: simulated parser failure"
            return parsed
        return real(data, rel, defines)

    monkeypatch.setattr(indexer, "parse_source", fake)
    return fake


def _write(root: Path, name: str, text: str) -> None:
    (root / name).write_text(text, encoding="utf-8")


def _file_row(paths: RepoPaths, rel: str) -> tuple:
    conn = store.connect(paths.db_path)
    try:
        return tuple(
            conn.execute("SELECT sha1, mtime, size FROM files WHERE path = ?", (rel,)).fetchone()
        )
    finally:
        conn.close()


def _symbol_count(paths: RepoPaths, rel: str) -> int:
    conn = store.connect(paths.db_path)
    try:
        return conn.execute(
            "SELECT COUNT(*) FROM symbols s JOIN files f ON f.id = s.file_id WHERE f.path = ?",
            (rel,),
        ).fetchone()[0]
    finally:
        conn.close()


def test_failed_parse_is_not_recorded_as_indexed(tmp_path: Path, broken_parser) -> None:
    _write(tmp_path, "good.dm", "/obj/thing/proc/act()\n\treturn 1\n")
    _write(tmp_path, "bad.dm", "/obj/other/proc/hurt()\n\treturn 2\n# BROKEN\n")
    paths = RepoPaths.discover(tmp_path)

    report = run_index(paths, quiet=True)

    assert report.files_failed == 1
    assert report.errors[0][0] == "bad.dm"
    sha1, mtime, size = _file_row(paths, "bad.dm")
    assert sha1.startswith(FAILED_DIGEST_PREFIX)
    assert (mtime, size) == (-1.0, -1)
    assert _symbol_count(paths, "bad.dm") == 0
    assert _symbol_count(paths, "good.dm") > 0


def test_failed_file_is_retried_on_next_run(tmp_path: Path, broken_parser) -> None:
    _write(tmp_path, "bad.dm", "/obj/other/proc/hurt()\n\treturn 2\n# BROKEN\n")
    paths = RepoPaths.discover(tmp_path)
    run_index(paths, quiet=True)

    # Unchanged file, same mtime and size: the fast path must not skip it.
    second = run_index(paths, quiet=True)
    assert second.files_failed == 1
    assert second.files_skipped == 0


def test_fixed_file_is_indexed_after_repair(tmp_path: Path, broken_parser) -> None:
    _write(tmp_path, "bad.dm", "/obj/other/proc/hurt()\n\treturn 2\n# BROKEN\n")
    paths = RepoPaths.discover(tmp_path)
    run_index(paths, quiet=True)

    _write(tmp_path, "bad.dm", "/obj/other/proc/hurt()\n\treturn 2\n")
    report = run_index(paths, quiet=True)

    assert report.files_failed == 0
    sha1, _, _ = _file_row(paths, "bad.dm")
    assert not sha1.startswith(FAILED_DIGEST_PREFIX)
    assert _symbol_count(paths, "bad.dm") > 0


def test_failed_file_replaces_old_symbols(tmp_path: Path, broken_parser) -> None:
    _write(tmp_path, "f.dm", "/obj/other/proc/hurt()\n\treturn 2\n")
    paths = RepoPaths.discover(tmp_path)
    run_index(paths, quiet=True)
    assert _symbol_count(paths, "f.dm") > 0

    # The edit breaks the parse: the old symbols must not survive as if current.
    _write(tmp_path, "f.dm", "/obj/other/proc/hurt()\n\treturn 2\n# BROKEN\n")
    run_index(paths, quiet=True)
    assert _symbol_count(paths, "f.dm") == 0


def test_strict_index_exits_nonzero_on_failure(tmp_path: Path, broken_parser) -> None:
    _write(tmp_path, "bad.dm", "/obj/other/proc/hurt()\n\treturn 2\n# BROKEN\n")

    result = runner.invoke(app, ["-r", str(tmp_path), "index", "--quiet", "--strict"])
    assert result.exit_code == 1

    result = runner.invoke(app, ["-r", str(tmp_path), "index", "--quiet"])
    assert result.exit_code == 0
