"""A full index run: which files and which symbols it stores."""

from __future__ import annotations

from pathlib import Path

import pytest

from helpers import build_index, rows, write
from oracle import ci, store
from oracle.config import RepoPaths
from oracle.indexer import run_index


def test_reindex_replaces_params_and_locals(tmp_path: Path) -> None:
    write(
        tmp_path,
        "a.dm",
        "/obj/child/proc/act(mob/user)\n"
        "\tvar/mob/living/target = user\n"
        "\treturn target\n",
    )
    paths = build_index(tmp_path)
    assert rows(paths, "SELECT proc_path, name, type FROM params") == [
        ("/obj/child/proc/act", "user", "/mob")
    ]
    assert rows(paths, "SELECT proc_path, name, type FROM locals") == [
        ("/obj/child/proc/act", "target", "/mob/living")
    ]

    # Drop the local and retype the parameter.
    write(tmp_path, "a.dm", "/obj/child/proc/act(obj/item/tool)\n\treturn tool\n")
    run_index(paths, quiet=True)

    assert rows(paths, "SELECT proc_path, name, type FROM params") == [
        ("/obj/child/proc/act", "tool", "/obj/item")
    ]
    assert rows(paths, "SELECT proc_path, name, type FROM locals") == []


def test_deleting_a_file_removes_derived_rows(tmp_path: Path) -> None:
    write(
        tmp_path,
        "a.dm",
        "/obj/child\n"
        "\tparent_type = /obj/base\n"
        "/obj/child/proc/act(mob/user)\n"
        "\tvar/mob/living/target = user\n"
        "\treturn target\n",
    )
    paths = build_index(tmp_path)
    assert rows(paths, "SELECT child, parent FROM inherits") == [("/obj/child", "/obj/base")]

    (tmp_path / "a.dm").unlink()
    run_index(paths, quiet=True)

    assert rows(paths, "SELECT child, parent FROM inherits") == []
    assert rows(paths, "SELECT proc_path FROM params") == []
    assert rows(paths, "SELECT proc_path FROM locals") == []


def test_changing_parent_type_replaces_the_edge(tmp_path: Path) -> None:
    paths = build_index(tmp_path, {"a.dm": "/obj/child\n\tparent_type = /obj/base\n\tvar/x = 1\n"})
    assert rows(paths, "SELECT child, parent, explicit FROM inherits") == [
        ("/obj/child", "/obj/base", 1)
    ]

    write(tmp_path, "a.dm", "/obj/child\n\tparent_type = /obj/other\n\tvar/x = 1\n")
    run_index(paths, quiet=True)
    assert rows(paths, "SELECT child, parent, explicit FROM inherits") == [
        ("/obj/child", "/obj/other", 1)
    ]


def test_old_schema_requires_force(tmp_path: Path) -> None:
    paths = build_index(tmp_path, {"a.dm": "/obj/thing\n\tvar/x = 1\n"})

    conn = store.connect(paths.db_path)
    store.set_meta(conn, "schema_version", "2")
    conn.commit()
    conn.close()

    with pytest.raises(store.SchemaMismatch):
        run_index(paths, quiet=True)

    run_index(paths, quiet=True, force=True)
    conn = store.connect(paths.db_path)
    assert store.schema_version(conn) == store.SCHEMA_VERSION
    conn.close()


def test_incremental_skip_does_not_duplicate_rows(tmp_path: Path) -> None:
    paths = build_index(tmp_path, {"a.dm": "/obj/child/proc/act(mob/user)\n\treturn user\n"})
    run_index(paths, quiet=True)
    run_index(paths, quiet=True)
    assert rows(paths, "SELECT proc_path, name FROM params") == [
        ("/obj/child/proc/act", "user")
    ]


def test_insert_file_upsert_returns_the_same_id(tmp_path: Path) -> None:
    paths = RepoPaths.discover(tmp_path)
    conn = store.connect(paths.db_path)
    try:
        store.init_schema(conn)
        first = store.insert_file(conn, "a.dm", 10, "aaa", 0.0)
        second = store.insert_file(conn, "a.dm", 12, "bbb", 1.0)
        conn.commit()
        assert first == second
        assert rows(paths, "SELECT loc, sha1 FROM files") == [(12, "bbb")]
    finally:
        conn.close()


def test_init_schema_does_not_touch_an_old_database(tmp_path: Path) -> None:
    conn = store.connect(tmp_path / "old.db")
    try:
        store.init_schema(conn)
        store.set_meta(conn, "schema_version", "1")
        conn.commit()
        # Must not raise on the missing `file_id` columns of the old layout.
        store.init_schema(conn)
        assert store.schema_version(conn) == 1
    finally:
        conn.close()


def test_connect_waits_for_a_concurrent_writer(tmp_path: Path) -> None:
    conn = store.connect(tmp_path / "busy.db")
    try:
        # Without a busy timeout a second writer fails instantly with
        # "database is locked"; a CI run can overlap with an index run.
        assert conn.execute("PRAGMA busy_timeout").fetchone()[0] == 5000
    finally:
        conn.close()


def test_verb_unification_across_parser_and_ci(tmp_path: Path) -> None:
    source = (
        "/mob/proc/helper()\n"
        "\treturn\n"
        "\n"
        "/mob/player/verb/inspect_item(obj/item/target)\n"
        "\tvar/mob/living/viewer = src\n"
        "\tif(istype(target, /obj/item/sword))\n"
        "\t\ttarget.swing()\n"
        "\thelper()\n"
    )
    paths = build_index(tmp_path, {"code/verbs.dm": source})

    conn = store.connect(paths.db_path)
    try:
        verb_row = conn.execute(
            "SELECT id, kind FROM symbols WHERE path = '/mob/player/verb/inspect_item'"
        ).fetchone()
        assert verb_row is not None
        assert verb_row["kind"] == "verb"

        params = [
            (r["name"], r["type"])
            for r in conn.execute(
                "SELECT name, type FROM params WHERE proc_path = '/mob/player/verb/inspect_item'"
            )
        ]
        assert params == [("target", "/obj/item")]

        locals_ = [
            (r["name"], r["type"])
            for r in conn.execute(
                "SELECT name, type FROM locals WHERE proc_path = '/mob/player/verb/inspect_item'"
            )
        ]
        assert locals_ == [("viewer", "/mob/living")]

        narrowings = [
            (r["name"], r["type"])
            for r in conn.execute(
                "SELECT name, type FROM narrowings WHERE proc_path = '/mob/player/verb/inspect_item'"
            )
        ]
        assert narrowings == [("target", "/obj/item/sword")]

        callees = [
            (r["callee_raw"], r["callee_path"])
            for r in conn.execute(
                "SELECT callee_raw, callee_path FROM calls WHERE caller_symbol_id = ?",
                (verb_row["id"],),
            )
        ]
        assert ("helper", "/mob/proc/helper") in callees

        patch = (
            "diff --git a/code/verbs.dm b/code/verbs.dm\n"
            "--- a/code/verbs.dm\n"
            "+++ b/code/verbs.dm\n"
            "@@ -5,1 +5,1 @@\n"
            "-old\n"
            "+\tvar/mob/living/viewer = src\n"
        )
        changed = ci.changed_symbols(conn, ci.parse_unified_diff(patch))
        assert "/mob/player/verb/inspect_item" in {hit.path for hit in changed}

    finally:
        conn.close()


def test_run_index_skips_unchanged_files_without_reading(tmp_path: Path) -> None:
    write(tmp_path, "code/a.dm", "/obj/item/thing/proc/base()\n\treturn\n")
    paths = RepoPaths.discover(tmp_path)
    first = run_index(paths, quiet=True)
    assert first.files_indexed == 1

    second = run_index(paths, quiet=True)
    assert second.files_indexed == 0
    assert second.files_skipped == 1
