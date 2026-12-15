"""Parsing in worker processes must build exactly the index a serial build does."""

from __future__ import annotations

import pickle
from pathlib import Path

import pytest

from oracle import indexer, store
from oracle.config import RepoPaths
from oracle.indexer import run_index

FILES = {
    "code/a.dm": (
        "/obj/item\n\tvar/force = 5\n"
        "/obj/item/proc/attack_self(mob/user)\n\tuser.visible_message(\"hi\")\n\treturn use(user)\n"
        "/obj/item/proc/use(mob/user)\n\treturn force\n"
    ),
    "code/b.dm": (
        "#define DAMAGE 10\n"
        "/obj/item/sword\n\tforce = DAMAGE\n"
        "/obj/item/sword/attack_self(mob/user)\n\t..()\n\tRegisterSignal(user, COMSIG_X, PROC_REF(on_x))\n"
        "/obj/item/sword/proc/on_x()\n\tif(istype(loc, /mob/living))\n\t\treturn 1\n"
    ),
    "code/c.dm": "/mob/living/proc/Life()\n\tfor(var/obj/item/I in contents)\n\t\tI.use(src)\n",
    "code/broken.dm": "/obj/proc/broken(\n\tif(\n",
}

TABLES = [
    "symbols", "calls", "inherits", "defines", "params", "locals",
    "signals", "narrowings", "type_declarations", "macro_calls",
]


def _build(root: Path, jobs: int) -> dict[str, list[tuple]]:
    for rel, text in FILES.items():
        target = root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
    paths = RepoPaths.discover(root)
    run_index(paths, quiet=True, jobs=jobs)
    conn = store.connect(paths.db_path)
    conn.row_factory = None
    try:
        dump = {table: conn.execute(f"SELECT * FROM {table} ORDER BY rowid").fetchall() for table in TABLES}
        dump["files"] = conn.execute("SELECT id, path, sha1, loc FROM files ORDER BY id").fetchall()
        return dump
    finally:
        conn.close()


def test_a_parallel_build_matches_a_serial_one(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    serial = _build(tmp_path / "serial", jobs=1)

    calls: list[int] = []
    real_parser = indexer._parser

    def spy(count: int, jobs: int, defines):  # record that the pool path was taken
        calls.append(jobs)
        return real_parser(count, jobs, defines)

    monkeypatch.setattr(indexer, "PARALLEL_MIN_FILES", 1)
    monkeypatch.setattr(indexer, "_parser", spy)
    parallel = _build(tmp_path / "parallel", jobs=2)

    assert calls == [2]
    assert serial["symbols"], "the fixture must produce symbols"
    for table, rows in serial.items():
        assert parallel[table] == rows, table


def test_parsed_files_cross_the_process_boundary() -> None:
    parsed = indexer._parse_job((FILES["code/a.dm"].encode(), "code/a.dm", None))
    assert parsed.symbols
    assert all(symbol.node is None for symbol in parsed.symbols)
    assert pickle.loads(pickle.dumps(parsed)).symbols == parsed.symbols
