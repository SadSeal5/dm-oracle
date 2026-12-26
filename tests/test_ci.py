"""`oracle ci`: reading a diff, finding the changed symbols and following their callers."""

from __future__ import annotations

import hashlib
import sqlite3
from pathlib import Path

from helpers import add_call, add_symbol
from oracle import ci, query, store

PATCH = """\
diff --git a/code/foo.dm b/code/foo.dm
index 1111111..2222222 100644
--- a/code/foo.dm
+++ b/code/foo.dm
@@ -10,2 +10,3 @@
-old line
+new line
+extra line
@@ -40,0 +41,1 @@
+inserted line
diff --git a/code/notes.md b/code/notes.md
--- a/code/notes.md
+++ b/code/notes.md
@@ -1 +1 @@
-a
+b
diff --git a/code/gone.dm b/code/gone.dm
deleted file mode 100644
--- a/code/gone.dm
+++ /dev/null
@@ -1,3 +0,0 @@
-/obj/thing
-	foo()
-	bar()
"""


def _file(conn: sqlite3.Connection, path: str) -> int:
    return store.insert_file(conn, path, 100, "sha", 0.0)


def test_parse_unified_diff_keeps_dm_files_and_hunks() -> None:
    diffs = ci.parse_unified_diff(PATCH)
    assert [item.path for item in diffs] == ["code/foo.dm", "code/gone.dm"]

    foo = diffs[0]
    assert foo.added is False
    assert foo.deleted is False
    assert [(hunk.new_start, hunk.new_count) for hunk in foo.hunks] == [(10, 3), (41, 1)]
    assert foo.hunks[0].new_range == (10, 12)
    assert foo.hunks[1].new_range == (41, 41)

    gone = diffs[1]
    assert gone.deleted is True
    assert gone.path == "code/gone.dm"


def test_changed_symbols_intersect_hunks(conn: sqlite3.Connection) -> None:
    file_id = _file(conn, "code/foo.dm")
    add_symbol(conn, file_id, "proc", "/obj/thing/proc/hit", start_line=5, end_line=12)
    add_symbol(conn, file_id, "proc", "/obj/thing/proc/miss", start_line=20, end_line=30)
    add_symbol(conn, file_id, "type", "/obj/thing", start_line=38, end_line=45)
    conn.commit()

    changed = ci.changed_symbols(conn, ci.parse_unified_diff(PATCH))
    assert {hit.path for hit in changed} == {"/obj/thing/proc/hit", "/obj/thing"}


def test_changed_symbols_anchor_deletions_at_the_new_side(conn: sqlite3.Connection) -> None:
    file_id = _file(conn, "code/foo.dm")
    add_symbol(conn, file_id, "proc", "/obj/thing/proc/hit", start_line=5, end_line=12)
    conn.commit()

    patch = """\
diff --git a/code/foo.dm b/code/foo.dm
--- a/code/foo.dm
+++ b/code/foo.dm
@@ -9,2 +8,0 @@
-gone one
-gone two
"""
    changed = ci.changed_symbols(conn, ci.parse_unified_diff(patch))
    assert [hit.path for hit in changed] == ["/obj/thing/proc/hit"]


def test_expand_walks_transitive_callers(conn: sqlite3.Connection) -> None:
    file_id = _file(conn, "code/foo.dm")
    _leaf = add_symbol(conn, file_id, "proc", "/proc/leaf")
    mid = add_symbol(conn, file_id, "proc", "/proc/mid")
    top = add_symbol(conn, file_id, "proc", "/proc/top")
    add_symbol(conn, file_id, "proc", "/proc/unrelated")
    add_call(conn, file_id, mid, "leaf", line=2)
    add_call(conn, file_id, top, "mid", line=3)
    conn.execute("UPDATE calls SET callee_path = '/proc/leaf' WHERE callee_raw = 'leaf'")
    conn.execute("UPDATE calls SET callee_path = '/proc/mid' WHERE callee_raw = 'mid'")
    conn.commit()

    seed = query.get_symbol(conn, "/proc/leaf")[0]
    affected = ci.expand(conn, [seed], max_depth=3)

    assert set(affected) == {"/proc/mid", "/proc/top"}
    assert affected["/proc/mid"].depth == 1
    assert affected["/proc/top"].depth == 2
    assert affected["/proc/top"].roots == {"/proc/leaf"}


def test_a_base_call_names_every_changed_override(conn: sqlite3.Connection) -> None:
    file_id = _file(conn, "code/foo.dm")
    overrides = [f"/obj/item/{name}/proc/use" for name in ("axe", "bat", "cup", "dye")]
    add_symbol(conn, file_id, "proc", "/obj/item/proc/use", parent="/obj/item")
    for path in overrides:
        owner = path.removesuffix("/proc/use")
        add_symbol(conn, file_id, "type", owner)
        add_symbol(conn, file_id, "proc", path, parent=owner)
        store.insert_inherits(conn, file_id, [(owner, "/obj/item", 0)])
    caller = add_symbol(conn, file_id, "proc", "/proc/other")
    add_call(conn, file_id, caller, "use", line=4)
    conn.execute("UPDATE calls SET callee_path = '/obj/item/proc/use'")
    conn.commit()

    seeds = [query.get_symbol(conn, path)[0] for path in overrides]
    affected = ci.expand(conn, seeds, max_depth=1)

    assert affected["/proc/other"].roots == set(overrides)


def test_expand_pulls_in_members_of_a_changed_type(conn: sqlite3.Connection) -> None:
    file_id = _file(conn, "code/foo.dm")
    add_symbol(conn, file_id, "type", "/obj/item")
    member = add_symbol(conn, file_id, "proc", "/obj/item/proc/use", parent="/obj/item")
    caller = add_symbol(conn, file_id, "proc", "/proc/other")
    add_call(conn, file_id, caller, "use", line=4)
    conn.execute("UPDATE calls SET callee_path = '/obj/item/proc/use' WHERE callee_raw = 'use'")
    conn.commit()

    seed = query.get_symbol(conn, "/obj/item")[0]
    affected = ci.expand(conn, [seed], max_depth=2)

    assert "/proc/other" in affected
    assert affected["/proc/other"].roots == {"/obj/item"}
    assert member is not None


def test_suggest_tests_reports_the_test_datum(conn: sqlite3.Connection) -> None:
    file_id = _file(conn, "code/foo.dm")
    add_symbol(conn, file_id, "proc", "/proc/leaf")
    test_proc = add_symbol(
        conn, file_id, "proc", "/datum/unit_test/leaf_check/proc/Run",
        parent="/datum/unit_test/leaf_check",
    )
    add_call(conn, file_id, test_proc, "leaf", line=7)
    conn.execute("UPDATE calls SET callee_path = '/proc/leaf' WHERE callee_raw = 'leaf'")
    conn.commit()

    suggestions = ci.suggest_tests(conn, {"/proc/leaf"}, ["code/foo.dm"])
    assert [item.path for item in suggestions] == ["/datum/unit_test/leaf_check"]
    assert suggestions[0].reason == "calls affected /proc/leaf (depth 1)"


def test_suggest_tests_falls_back_to_file_mentions(conn: sqlite3.Connection) -> None:
    file_id = _file(conn, "code/foo_behaviour.dm")
    test_proc = add_symbol(
        conn, file_id, "proc", "/datum/unit_test/foo_behaviour/proc/Run",
        parent="/datum/unit_test/foo_behaviour",
    )
    store.insert_fts(
        conn, test_proc, "/datum/unit_test/foo_behaviour/proc/Run", "Run",
        "Run()", None, "checks foo behaviour in the game loop",
    )
    conn.commit()

    suggestions = ci.suggest_tests(conn, set(), ["code/foo_behaviour.dm"])
    assert [item.path for item in suggestions] == ["/datum/unit_test/foo_behaviour"]
    assert suggestions[0].reason.startswith("mentions")

DELETED = """\
diff --git a/code/gone.dm b/code/gone.dm
deleted file mode 100644
--- a/code/gone.dm
+++ /dev/null
@@ -1,4 +0,0 @@
-/obj/item/proc/gone_proc(mob/user)
-	var/mob/living/target = user
-	target.attack_self()
-	return
"""


def test_parse_unified_diff_keeps_the_removed_text() -> None:
    diffs = ci.parse_unified_diff(DELETED)
    gone = diffs[0]
    assert gone.deleted is True
    # The index has no rows for a deleted file, so this is the only record of
    # what it used to declare.
    assert [line for _number, line in gone.removed_lines] == [
        "/obj/item/proc/gone_proc(mob/user)",
        "\tvar/mob/living/target = user",
        "\ttarget.attack_self()",
        "\treturn",
    ]
    assert [number for number, _line in gone.removed_lines] == [1, 2, 3, 4]


def test_removed_symbols_reports_the_callers_of_a_deleted_file(
    conn: sqlite3.Connection,
) -> None:
    file_id = _file(conn, "code/caller.dm")
    add_symbol(conn, file_id, "type", "/obj/item")
    add_symbol(conn, file_id, "type", "/obj/item/weapon")
    add_symbol(conn, file_id, "proc", "/obj/item/proc/caller", parent="/obj/item")
    add_symbol(conn, file_id, "proc", "/obj/item/weapon/proc/other", parent="/obj/item/weapon")
    add_symbol(conn, file_id, "proc", "/proc/unrelated")
    store.insert_inherits(conn, file_id, [("/obj/item/weapon", "/obj/item", 0)])
    for caller in ("/obj/item/proc/caller", "/obj/item/weapon/proc/other", "/proc/unrelated"):
        caller_id = query.get_symbol(conn, caller)[0].id
        add_call(conn, file_id, caller_id, "gone_proc", line=3)
    conn.commit()

    removed = ci.removed_symbols(conn, ci.parse_unified_diff(DELETED))

    assert [symbol.path for symbol in removed] == ["/obj/item/proc/gone_proc"]
    # The bare name is matched literally and restricted to the owner family, so
    # an unrelated `gone_proc()` elsewhere is not blamed.
    assert {edge.caller_path for edge in removed[0].callers} == {
        "/obj/item/proc/caller",
        "/obj/item/weapon/proc/other",
    }


def _call_resolved(
    conn: sqlite3.Connection, file_id: int, caller: str, raw: str, target: str | None, resolution: str
) -> None:
    add_call(conn, file_id, query.get_symbol(conn, caller)[0].id, raw, line=3)
    conn.execute(
        "UPDATE calls SET callee_path = ?, resolution = ? WHERE id = (SELECT MAX(id) FROM calls)",
        (target, resolution),
    )


def test_a_removed_proc_is_not_blamed_on_calls_that_reach_another_one(
    conn: sqlite3.Connection,
) -> None:
    file_id = _file(conn, "code/caller.dm")
    add_symbol(conn, file_id, "type", "/obj/item")
    for name in ("lost", "parent", "other", "builtin", "case"):
        add_symbol(conn, file_id, "proc", f"/obj/item/proc/{name}", parent="/obj/item")
    store.insert_inherits(conn, file_id, [("/obj/item", "/obj", 0)])
    for caller, raw, target, resolution in (
        ("lost", "src.gone_proc", None, "unresolved"),
        ("parent", "gone_proc", "/obj/proc/gone_proc", "inherited"),  # what the removed one overrode
        ("other", "lamp.gone_proc", "/datum/lamp/proc/gone_proc", "receiver"),
        ("builtin", "names.gone_proc", None, "builtin"),
        ("case", "src.Gone_Proc", None, "unresolved"),
    ):
        _call_resolved(conn, file_id, f"/obj/item/proc/{caller}", raw, target, resolution)
    conn.commit()

    (removed,) = ci.removed_symbols(conn, ci.parse_unified_diff(DELETED))

    assert [edge.caller_path for edge in removed.callers] == ["/obj/item/proc/lost", "/obj/item/proc/parent"]
    assert removed.callers_total == 2


def test_a_removed_type_is_used_by_its_path_not_by_its_last_word(conn: sqlite3.Connection) -> None:
    file_id = _file(conn, "code/caller.dm")
    for name in ("join_words", "make"):
        add_symbol(conn, file_id, "proc", f"/proc/{name}")
    test_proc = "/datum/unit_test/words/proc/Run"
    add_symbol(conn, file_id, "proc", test_proc, parent="/datum/unit_test/words")
    _call_resolved(conn, file_id, "/proc/join_words", "words.Join", None, "builtin")
    _call_resolved(conn, file_id, "/proc/join_words", "join", "/proc/join", "global")
    _call_resolved(conn, file_id, "/proc/make", "/obj/button/join", "/obj/button/join", "type")
    _call_resolved(conn, file_id, test_proc, "words.Join", None, "builtin")
    conn.commit()
    deletion = """\
diff --git a/code/button.dm b/code/button.dm
deleted file mode 100644
--- a/code/button.dm
+++ /dev/null
@@ -1,2 +0,0 @@
-/obj/button/join
-	name = "join"
"""

    removed = {symbol.path: symbol for symbol in ci.removed_symbols(conn, ci.parse_unified_diff(deletion))}

    assert [edge.caller_path for edge in removed["/obj/button/join"].callers] == ["/proc/make"]
    assert ci.suggest_tests(conn, set(), [], removed_paths={"/obj/button/join"}) == []


def test_removed_symbols_ignores_paths_still_defined_elsewhere(
    conn: sqlite3.Connection,
) -> None:
    file_id = _file(conn, "code/still_here.dm")
    add_symbol(conn, file_id, "type", "/obj/item")
    add_symbol(conn, file_id, "proc", "/obj/item/proc/gone_proc", parent="/obj/item")
    conn.commit()

    # The deleted file declared the same paths, but the index still has them.
    assert ci.removed_symbols(conn, ci.parse_unified_diff(DELETED)) == []


def test_removed_impact_marks_callers_as_first_order_breakage(
    conn: sqlite3.Connection,
) -> None:
    file_id = _file(conn, "code/caller.dm")
    add_symbol(conn, file_id, "type", "/obj/item")
    caller = add_symbol(conn, file_id, "proc", "/obj/item/proc/caller", parent="/obj/item")
    add_call(conn, file_id, caller, "gone_proc", line=3)
    conn.commit()

    removed = ci.removed_symbols(conn, ci.parse_unified_diff(DELETED))
    affected = ci.removed_impact(conn, removed)

    assert set(affected) == {"/obj/item/proc/caller"}
    assert affected["/obj/item/proc/caller"].depth == 1
    assert affected["/obj/item/proc/caller"].roots == {"/obj/item/proc/gone_proc"}


def test_suggest_tests_finds_tests_that_called_a_removed_proc(
    conn: sqlite3.Connection,
) -> None:
    file_id = _file(conn, "code/tests.dm")
    add_symbol(conn, file_id, "type", "/obj/item")
    test_proc = add_symbol(
        conn, file_id, "proc", "/datum/unit_test/gone_check/proc/Run",
        parent="/datum/unit_test/gone_check",
    )
    add_call(conn, file_id, test_proc, "gone_proc", line=7)
    conn.commit()

    suggestions = ci.suggest_tests(
        conn,
        set(),
        [],
        removed_paths={"/obj/item/proc/gone_proc"},
    )

    assert [item.path for item in suggestions] == ["/datum/unit_test/gone_check"]
    assert "removes" in suggestions[0].reason

GLOBAL_DELETION = """\
diff --git a/code/gone_global.dm b/code/gone_global.dm
deleted file mode 100644
--- a/code/gone_global.dm
+++ /dev/null
@@ -1,2 +0,0 @@
-/proc/gone_global()
-	return
"""


def test_removed_global_proc_matches_callers_without_a_type_family(
    conn: sqlite3.Connection,
) -> None:
    file_id = _file(conn, "code/caller.dm")
    caller = add_symbol(conn, file_id, "proc", "/proc/other")
    add_call(conn, file_id, caller, "gone_global", line=2)
    conn.commit()

    removed = ci.removed_symbols(conn, ci.parse_unified_diff(GLOBAL_DELETION))

    assert [symbol.path for symbol in removed] == ["/proc/gone_global"]
    # `/proc/...` has no owner type, so the family restriction must not apply.
    assert [edge.caller_path for edge in removed[0].callers] == ["/proc/other"]

SURVIVING_PATCH = """\
diff --git a/code/thing.dm b/code/thing.dm
--- a/code/thing.dm
+++ b/code/thing.dm
@@ -1,3 +1,2 @@
 /obj/item
-/obj/item/proc/gone_proc()
-	return
 /obj/item/proc/caller()
"""

OLD_THING = (
    "/obj/item\n"
    "/obj/item/proc/gone_proc()\n"
    "\treturn\n"
    "/obj/item/proc/caller()\n"
    "\tgone_proc()\n"
)


def test_removed_symbols_reads_a_surviving_file_from_the_base_revision(
    conn: sqlite3.Connection,
) -> None:
    file_id = _file(conn, "code/thing.dm")
    add_symbol(conn, file_id, "type", "/obj/item")
    caller = add_symbol(conn, file_id, "proc", "/obj/item/proc/caller", parent="/obj/item")
    add_call(conn, file_id, caller, "gone_proc", line=5)
    conn.commit()

    # The file still exists, so the hunk alone cannot say what it used to
    # declare; the old text comes from the base revision instead.
    removed = ci.removed_symbols(
        conn,
        ci.parse_unified_diff(SURVIVING_PATCH),
        old_sources={"code/thing.dm": OLD_THING},
    )

    assert [symbol.path for symbol in removed] == ["/obj/item/proc/gone_proc"]
    assert removed[0].file == "code/thing.dm"
    assert removed[0].line == 2
    assert [edge.caller_path for edge in removed[0].callers] == ["/obj/item/proc/caller"]


def test_removed_symbols_ignores_a_surviving_file_without_a_base_revision(
    conn: sqlite3.Connection,
) -> None:
    file_id = _file(conn, "code/thing.dm")
    add_symbol(conn, file_id, "type", "/obj/item")
    conn.commit()

    # Without the old text there is nothing to compare against: the hunk only
    # says which line changed, not which symbols disappeared.
    assert ci.removed_symbols(conn, ci.parse_unified_diff(SURVIVING_PATCH)) == []


def test_removed_symbols_prefers_the_base_revision_over_the_removed_lines(
    conn: sqlite3.Connection,
) -> None:
    file_id = _file(conn, "code/caller.dm")
    add_symbol(conn, file_id, "type", "/obj/item")
    add_symbol(conn, file_id, "proc", "/obj/item/proc/caller", parent="/obj/item")
    conn.commit()

    removed = ci.removed_symbols(
        conn,
        ci.parse_unified_diff(DELETED),
        old_sources={"code/gone.dm": OLD_THING},
    )

    # The diff's removed lines describe one proc; the base revision is the
    # whole file, so this is the authoritative list.
    assert [symbol.path for symbol in removed] == ["/obj/item/proc/gone_proc"]
    assert removed[0].line == 2


def _diff_for(path: str, deleted: bool = False) -> list[ci.FileDiff]:
    if deleted:
        text = (
            f"diff --git a/{path} b/{path}\n"
            "deleted file mode 100644\n"
            f"--- a/{path}\n"
            "+++ /dev/null\n"
            "@@ -1,1 +0,0 @@\n"
            "-/obj/item\n"
        )
    else:
        text = (
            f"diff --git a/{path} b/{path}\n"
            f"--- a/{path}\n"
            f"+++ b/{path}\n"
            "@@ -1,1 +1,1 @@\n"
            "-old\n"
            "+new\n"
        )
    return ci.parse_unified_diff(text)


def test_stale_files_is_empty_when_the_index_matches(
    conn: sqlite3.Connection, tmp_path: Path
) -> None:
    (tmp_path / "code").mkdir()
    source = tmp_path / "code" / "thing.dm"
    source.write_text("/obj/item\n", encoding="utf-8")
    digest = hashlib.sha1(source.read_bytes()).hexdigest()
    store.insert_file(conn, "code/thing.dm", 1, digest, 0.0)
    conn.commit()

    assert ci.stale_files(conn, tmp_path, _diff_for("code/thing.dm")) == []


def test_stale_files_reports_a_changed_file(
    conn: sqlite3.Connection, tmp_path: Path
) -> None:
    (tmp_path / "code").mkdir()
    source = tmp_path / "code" / "thing.dm"
    source.write_text("/obj/item\n", encoding="utf-8")
    # The index still has the old content.
    store.insert_file(conn, "code/thing.dm", 1, "old-sha", 0.0)
    conn.commit()

    assert ci.stale_files(conn, tmp_path, _diff_for("code/thing.dm")) == ["code/thing.dm"]


def test_stale_files_reports_a_deleted_file_still_in_the_index(
    conn: sqlite3.Connection, tmp_path: Path
) -> None:
    store.insert_file(conn, "code/gone.dm", 1, "sha", 0.0)
    conn.commit()

    # The file is gone from disk but the index still has it.
    assert ci.stale_files(conn, tmp_path, _diff_for("code/gone.dm", deleted=True)) == [
        "code/gone.dm"
    ]


def test_changed_symbols_suppresses_enclosing_type_when_hunk_hits_child(
    conn: sqlite3.Connection,
) -> None:
    fid = store.insert_file(conn, "code/item.dm", 40, "sha", 0.0)
    add_symbol(conn, fid, "type", "/obj/item", start_line=1, end_line=35)
    add_symbol(conn, fid, "var", "/obj/item/var/force", parent="/obj/item", start_line=2, end_line=2)
    add_symbol(conn, fid, "proc", "/obj/item/proc/hit", parent="/obj/item", start_line=10, end_line=20)
    add_symbol(conn, fid, "verb", "/obj/item/verb/inspect", parent="/obj/item", start_line=25, end_line=30)
    conn.commit()

    # Hunk inside /obj/item/proc/hit only -> /obj/item must NOT be added.
    patch_proc = (
        "diff --git a/code/item.dm b/code/item.dm\n"
        "--- a/code/item.dm\n"
        "+++ b/code/item.dm\n"
        "@@ -12,1 +12,1 @@\n"
        "-old\n+new\n"
    )
    assert [h.path for h in ci.changed_symbols(conn, ci.parse_unified_diff(patch_proc))] == [
        "/obj/item/proc/hit"
    ]

    # Hunk inside /obj/item/verb/inspect only -> /obj/item must NOT be added.
    patch_verb = (
        "diff --git a/code/item.dm b/code/item.dm\n"
        "--- a/code/item.dm\n"
        "+++ b/code/item.dm\n"
        "@@ -26,1 +26,1 @@\n"
        "-old\n+new\n"
    )
    assert [h.path for h in ci.changed_symbols(conn, ci.parse_unified_diff(patch_verb))] == [
        "/obj/item/verb/inspect"
    ]

    # Hunk on var/force: with include_vars=True -> var only; with include_vars=False -> /obj/item.
    patch_var = (
        "diff --git a/code/item.dm b/code/item.dm\n"
        "--- a/code/item.dm\n"
        "+++ b/code/item.dm\n"
        "@@ -2,1 +2,1 @@\n"
        "-old\n+new\n"
    )
    assert [
        h.path for h in ci.changed_symbols(conn, ci.parse_unified_diff(patch_var), include_vars=True)
    ] == ["/obj/item/var/force"]
    assert [
        h.path for h in ci.changed_symbols(conn, ci.parse_unified_diff(patch_var), include_vars=False)
    ] == ["/obj/item"]


def test_ci_expand_include_synthetic_and_chunk_limit_break(conn: sqlite3.Connection) -> None:
    fid = store.insert_file(conn, "code/ci.dm", 1000, "sha", 0.0)
    _seed_id = add_symbol(conn, fid, "proc", "/proc/seed")
    real_caller = add_symbol(conn, fid, "proc", "/proc/real_caller")
    syn_caller = add_symbol(conn, fid, "proc", "/proc/syn_caller")
    store.insert_calls(
        conn,
        [
            store.CallRow(real_caller, fid, "seed", "/proc/seed", "global", "call", 1, 1, synthetic=0),
            store.CallRow(syn_caller, fid, "SIG", "/proc/seed", "signal", "signal", 2, 1, synthetic=1),
        ],
    )
    conn.commit()

    seed_hit = query.get_symbol(conn, "/proc/seed")[0]
    with_syn = ci.expand(conn, [seed_hit], max_depth=1, include_synthetic=True)
    without_syn = ci.expand(conn, [seed_hit], max_depth=1, include_synthetic=False)
    assert set(with_syn) == {"/proc/real_caller", "/proc/syn_caller"}
    assert set(without_syn) == {"/proc/real_caller"}

    # Outer chunk loop must stop once limit is reached across >400 frontier items.
    type_id = add_symbol(conn, fid, "type", "/obj/many")
    assert type_id > 0
    big_seeds: list[query.SymbolHit] = []
    for idx in range(450):
        _mid = add_symbol(conn, fid, "proc", f"/obj/many/proc/m_{idx}", parent="/obj/many")
        top = add_symbol(conn, fid, "proc", f"/proc/top_{idx}")
        store.insert_calls(
            conn,
            [store.CallRow(top, fid, f"m_{idx}", f"/obj/many/proc/m_{idx}", "global", "call", idx + 1, 1)],
        )
        big_seeds.append(query.get_symbol(conn, f"/obj/many/proc/m_{idx}")[0])
    conn.commit()

    executed_sql: list[str] = []
    conn.set_trace_callback(executed_sql.append)
    try:
        limited = ci.expand(conn, big_seeds, max_depth=1, limit=5)
    finally:
        conn.set_trace_callback(None)

    assert len(limited) == 5
    expand_queries = [sql for sql in executed_sql if "FROM calls c JOIN symbols cs" in sql]
    assert len(expand_queries) == 1
