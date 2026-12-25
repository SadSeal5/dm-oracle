"""Procs declared by top-level macros (`ADMIN_VERB(...)`, `GAME_VERB(...)`).

The indented lines under such a call are the body of a proc that only the
macro's `#define` names. The parser indexes the body under a provisional path,
and the resolver renames it to the proc that the expansion's trailing header
declares, so its calls have a caller and the verb itself is a symbol.
"""

from __future__ import annotations

from oracle import ci, query, store
from oracle.config import RepoPaths
from oracle.indexer import run_index
from oracle.parser import MACRO_BODY_PREFIX, parse_source
from oracle.resolve import MacroProcs, _trailing_declaration

# Shaped like tgstation's code/__DEFINES/admin_verb.dm and verb.dm.
DEFINES = """\
#define _ADMIN_VERB(verb_path_name, verb_permissions, verb_name, verb_desc, verb_category, show_in_context_menu) \\
/datum/admin_verb/##verb_path_name \\
{ \\
\tname = ##verb_name; \\
\tverb_path = /client/proc/__avd_##verb_path_name; \\
}; \\
/client/proc/__avd_##verb_path_name() \\
{ \\
\tset name = ##verb_name; \\
\tSSadmin_verbs.dynamic_invoke_verb(usr, /datum/admin_verb/##verb_path_name); \\
}; \\
/datum/admin_verb/##verb_path_name/__avd_do_verb(client/user, list/structured_args)

#define ADMIN_VERB(verb_path_name, verb_permissions, verb_name, verb_desc, verb_category) \\
_ADMIN_VERB(verb_path_name, verb_permissions, verb_name, verb_desc, verb_category, FALSE)

#define _GAME_VERB(owner_type, verb_path_name, verb_name, verb_category) \\
##owner_type/verb/##verb_path_name() \\
{ \\
\tset name = ##verb_name; \\
}; \\
##owner_type/proc/__gvb_##verb_path_name(list/structured_args)

#define GAME_VERB(owner_type, verb_path_name, verb_name, verb_category) \\
_GAME_VERB(owner_type, verb_path_name, verb_name, verb_category)

#define _GAME_VERB_NATIVE(owner_type, verb_path_name, verb_name, is_instant, verb_args...) \\
##owner_type/verb/##verb_path_name(##verb_args) \\
{ \\
\t__gvb_##verb_path_name(arglist(args)); \\
}; \\
##owner_type/proc/__gvb_##verb_path_name(##verb_args)

#define GAME_VERB_NATIVE(owner_type, verb_path_name, verb_name, verb_args...) \\
_GAME_VERB_NATIVE(owner_type, verb_path_name, verb_name, FALSE, ##verb_args)

#define SUBSYSTEM_DEF(X) /datum/controller/subsystem/##X/New(){ PreInit(); }\\
/datum/controller/subsystem/##X
"""

CODE = """\
/datum/admins/proc/Game()
\treturn

/datum/other/proc/Game()
\treturn

/client/proc/reload()
\treturn

/datum/thing/proc/reload()
\treturn

/mob/proc/ping()
\treturn

/obj/proc/ping()
\treturn

/proc/log_admin(text)
\treturn

/client
\tvar/datum/admins/holder

/// Look at the state of the game.
ADMIN_VERB(game_panel, R_ADMIN, "Game Panel", "Look at the state of the game.", "Game")
\tuser.holder.Game()
\tvar/client/other = user
\tother.reload()
\tlog_admin("game panel")

GAME_VERB(/mob, ping_verb, "Ping", "IC")

\tping()

GAME_VERB_NATIVE(/client, uiclose, "uiclose", window_id as text)
\treload()

SUBSYSTEM_DEF(tgui)
\tname = "tgui"
\tinit_list = list()

UNKNOWN_MACRO(thing)
\tlog_admin("orphan")
"""


def _indexed(tmp_path, files: dict[str, str]) -> RepoPaths:
    for name, text in files.items():
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    paths = RepoPaths.discover(tmp_path)
    run_index(paths, quiet=True)
    return paths


def _fixture(tmp_path) -> RepoPaths:
    return _indexed(tmp_path, {"code/__DEFINES/verbs.dm": DEFINES, "code/game.dm": CODE})


def _calls(conn, caller: str) -> list[tuple[str, str | None, str]]:
    return [
        (row["callee_raw"], row["callee_path"], row["resolution"])
        for row in conn.execute(
            "SELECT c.callee_raw, c.callee_path, c.resolution FROM calls c "
            "JOIN symbols s ON s.id = c.caller_symbol_id WHERE s.path = ? ORDER BY c.line, c.col",
            (caller,),
        )
    ]


def test_only_a_bodiless_last_declaration_counts() -> None:
    assert _trailing_declaration("/t { x = 1; }; /t/proc/a() { b(); }; /t/c(client/user)") == (
        "/t/c(client/user)"
    )
    bodies = {
        "PROC(x)": "/t/proc/a() { b(); }; /t/x/c(client/user)",
        "TYPE(x)": "var/global/x; /datum/subsystem/x/New() { a(); } /datum/subsystem/x",
        "BRACED(x)": "/t/proc/a() { b(); }",
        "SUM(x)": "/t/c(a) + 1",
        "ONE_SEGMENT(x)": "a(); /x",
        "EMPTY(x)": "",
    }
    declared = {}
    for macro, body in bodies.items():
        name = macro.split("(")[0]
        found = MacroProcs([{"name": name, "value": f"(x) {body}"}]).target(name, "x")
        declared[name] = (found.kind, found.path, found.name, found.parent) if found else None
    assert declared == {
        "PROC": ("proc", "/t/x/proc/c", "c", "/t/x"),
        "TYPE": ("type", "/datum/subsystem/x", "x", "/datum/subsystem"),
        "BRACED": None,
        "SUM": None,
        "ONE_SEGMENT": None,
        "EMPTY": None,
    }


def test_admin_verb_body_becomes_the_proc_its_macro_declares(tmp_path) -> None:
    paths = _fixture(tmp_path)
    conn = store.connect(paths.db_path)
    try:
        row = conn.execute(
            "SELECT kind, name, parent, signature, doc, start_line, end_line FROM symbols "
            "WHERE path = '/datum/admin_verb/game_panel/proc/__avd_do_verb'"
        ).fetchone()
        assert row is not None
        assert (row["kind"], row["name"], row["parent"]) == (
            "proc", "__avd_do_verb", "/datum/admin_verb/game_panel"
        )
        assert row["signature"].startswith('ADMIN_VERB(game_panel, R_ADMIN, "Game Panel"')
        assert row["doc"] == "Look at the state of the game."
        assert (row["start_line"], row["end_line"]) == (26, 30)
        params = conn.execute(
            "SELECT name, type FROM params WHERE proc_path = ? ORDER BY position",
            ("/datum/admin_verb/game_panel/proc/__avd_do_verb",),
        ).fetchall()
        assert [(p["name"], p["type"]) for p in params] == [
            ("user", "/client"), ("structured_args", "/list")
        ]
        # `user` is the injected `client/user` param and `other` a typed
        # local: both member calls resolve on their declared types.
        assert _calls(conn, "/datum/admin_verb/game_panel/proc/__avd_do_verb") == [
            ("user.holder.Game", "/datum/admins/proc/Game", "receiver"),
            ("other.reload", "/client/proc/reload", "receiver"),
            ("log_admin", "/proc/log_admin", "global"),
        ]
        assert not conn.execute(
            "SELECT 1 FROM symbols WHERE path LIKE ?", (MACRO_BODY_PREFIX + "%",)
        ).fetchone()
    finally:
        conn.close()


def test_game_verb_body_resolves_on_its_owner_type(tmp_path) -> None:
    paths = _fixture(tmp_path)
    conn = store.connect(paths.db_path)
    try:
        # A blank line between the call and its body is still the body.
        assert _calls(conn, "/mob/proc/__gvb_ping_verb") == [("ping", "/mob/proc/ping", "exact")]
        # A variadic macro (`verb_args...`) passes its rest arguments through.
        assert _calls(conn, "/client/proc/__gvb_uiclose") == [
            ("reload", "/client/proc/reload", "exact")
        ]
        params = conn.execute(
            "SELECT name FROM params WHERE proc_path = '/client/proc/__gvb_uiclose'"
        ).fetchall()
        assert [p["name"] for p in params] == ["window_id"]
    finally:
        conn.close()


def test_macros_that_declare_no_proc_leave_their_body_unowned(tmp_path) -> None:
    paths = _fixture(tmp_path)
    conn = store.connect(paths.db_path)
    try:
        assert not conn.execute(
            "SELECT 1 FROM symbols WHERE flags = 'macro' AND name IN ('SUBSYSTEM_DEF', 'UNKNOWN_MACRO') "
            "OR path LIKE '%macro\\_\\_/%' ESCAPE '\\'"
        ).fetchone()
        # Their calls are kept, without a caller, as before.
        orphans = conn.execute(
            "SELECT c.callee_raw FROM calls c JOIN files f ON f.id = c.file_id "
            "WHERE f.path = 'code/game.dm' AND c.caller_symbol_id IS NULL ORDER BY c.line"
        ).fetchall()
        assert [row["callee_raw"] for row in orphans] == ["list", "log_admin"]
        macro_procs = conn.execute(
            "SELECT COUNT(*) FROM symbols WHERE flags = 'macro' AND kind != 'type'"
        ).fetchone()[0]
        assert macro_procs == 3
    finally:
        conn.close()


def test_macro_procs_are_found_by_search_callers_and_impact(tmp_path) -> None:
    paths = _fixture(tmp_path)
    conn = store.connect(paths.db_path)
    try:
        hits = [hit.path for hit, _snippet in query.search_text(conn, "Game Panel", limit=5)]
        assert "/datum/admin_verb/game_panel/proc/__avd_do_verb" in hits
        callers = [edge.caller_path for edge in query.callers(conn, "/datum/admins/proc/Game")]
        assert callers == ["/datum/admin_verb/game_panel/proc/__avd_do_verb"]
        tree = query.impact(conn, "/datum/admins/proc/Game")
        assert tree is not None
        assert [child.symbol.path for child in tree.children] == [
            "/datum/admin_verb/game_panel/proc/__avd_do_verb"
        ]
    finally:
        conn.close()


def test_a_changed_define_renames_the_macro_procs(tmp_path) -> None:
    paths = _fixture(tmp_path)
    renamed = DEFINES.replace("__avd_do_verb(client/user", "__avd_run(client/user")
    (tmp_path / "code/__DEFINES/verbs.dm").write_text(renamed, encoding="utf-8")
    run_index(paths, quiet=True)
    conn = store.connect(paths.db_path)
    try:
        paths_now = {
            row["path"] for row in conn.execute("SELECT path FROM symbols WHERE flags = 'macro'")
        }
        assert "/datum/admin_verb/game_panel/proc/__avd_run" in paths_now
        assert "/datum/admin_verb/game_panel/proc/__avd_do_verb" not in paths_now
        assert _calls(conn, "/datum/admin_verb/game_panel/proc/__avd_run")[0] == (
            "user.holder.Game", "/datum/admins/proc/Game", "receiver"
        )
        # The path index follows the rename.
        assert [s.path for s in query.find(conn, "__avd_run")] == [
            "/datum/admin_verb/game_panel/proc/__avd_run"
        ]
    finally:
        conn.close()


def test_ci_attributes_macro_body_hunks_and_removals(tmp_path) -> None:
    paths = _fixture(tmp_path)
    conn = store.connect(paths.db_path)
    try:
        patch = (
            "diff --git a/code/game.dm b/code/game.dm\n"
            "--- a/code/game.dm\n"
            "+++ b/code/game.dm\n"
            "@@ -27,0 +27,1 @@\n"
            "+\tother.reload()\n"
        )
        changed = ci.changed_symbols(conn, ci.parse_unified_diff(patch))
        assert [hit.path for hit in changed] == ["/datum/admin_verb/game_panel/proc/__avd_do_verb"]

        old = 'ADMIN_VERB(gone_panel, R_ADMIN, "Gone", "Gone.", "Game")\n\tuser.holder.Game()\n'
        deletion = (
            "diff --git a/code/gone.dm b/code/gone.dm\n"
            "deleted file mode 100644\n"
            "--- a/code/gone.dm\n"
            "+++ /dev/null\n"
            "@@ -1,2 +0,0 @@\n" + "".join("-" + line + "\n" for line in old.splitlines())
        )
        removed = ci.removed_symbols(conn, ci.parse_unified_diff(deletion))
        assert [symbol.path for symbol in removed] == [
            "/datum/admin_verb/gone_panel/proc/__avd_do_verb"
        ]
    finally:
        conn.close()


def test_macro_proc_target_uses_the_parser_canonical_form(tmp_path) -> None:
    paths = _fixture(tmp_path)
    conn = store.connect(paths.db_path)
    try:
        procs = MacroProcs.from_index(conn)
        target = procs.target("GAME_VERB", '/mob, ping_verb, "Ping", "IC"')
        assert target is not None
        assert (target.kind, target.path, target.parent) == (
            "proc", "/mob/proc/__gvb_ping_verb", "/mob"
        )
        subsystem = procs.target("SUBSYSTEM_DEF", "tgui")
        assert (subsystem.kind, subsystem.path) == ("type", "/datum/controller/subsystem/tgui")
        assert procs.target("ADMIN_VERB", "too, few") is None
    finally:
        conn.close()
    # The parser alone records a provisional body that the resolver names.
    parsed = parse_source(b'ADMIN_VERB(x, R_ADMIN, "X", "X.", "Game")\n\tfoo()\n')
    assert [(s.path, s.flags) for s in parsed.symbols] == [(MACRO_BODY_PREFIX + "ADMIN_VERB/1", "macro")]
    assert [call.caller_path for call in parsed.calls] == [MACRO_BODY_PREFIX + "ADMIN_VERB/1"]


def test_hand_written_procs_rank_before_macro_declared_ones(tmp_path) -> None:
    code = CODE + (
        "/mob/living/proc/revive()\n"
        "\treturn\n"
        "GAME_VERB(/mob/dead/observer, do_not_resuscitate, \"Do Not Resuscitate\", \"Ghost\")\n"
        "\treturn\n"
    )
    paths = _indexed(tmp_path, {"code/__DEFINES/verbs.dm": DEFINES, "code/game.dm": code})
    conn = store.connect(paths.db_path)
    try:
        ranked = [hit.path for hit in query.hybrid_search(conn, "resuscitate and revive a dead mob", 5)]
        # The verb body matches three path words to revive's two, but its
        # name is generated; it still ranks, after the hand-written proc.
        assert ranked[:2] == [
            "/mob/living/proc/revive",
            "/mob/dead/observer/proc/__gvb_do_not_resuscitate",
        ]
    finally:
        conn.close()


def test_a_call_of_the_verb_a_macro_declares(tmp_path) -> None:
    """`GAME_VERB_NATIVE` makes a verb and the proc that holds its body. Calls name the verb."""
    code = """\
/datum/other/proc/uiclose()
\treturn

GAME_VERB_NATIVE(/client, uiclose, "uiclose", window_id as text)
\treturn

/client/proc/bye()
\tuiclose("a")

/mob/proc/bye(client/C)
\tC.uiclose("a")
\tuiclose("a")
"""
    paths = _indexed(tmp_path, {"code/__DEFINES/verbs.dm": DEFINES, "code/game.dm": code})
    conn = store.connect(paths.db_path)
    try:
        verb = "/client/verb/uiclose"
        assert _calls(conn, "/client/proc/bye") == [("uiclose", verb, "declared")]
        assert _calls(conn, "/mob/proc/bye")[0] == ("C.uiclose", verb, "declared")
    finally:
        conn.close()
