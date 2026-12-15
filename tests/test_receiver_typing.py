"""Receiver typing for member calls: the causes behind most guessed edges.

On tgstation, most `ambiguous`/`virtual` member calls came from four gaps:
locals typed one segment too short, `VAR_FINAL/...` vars that never became
vars, globals declared through macros (`SSfoo`, `GLOB.x`), and `..()` into an
engine proc that no code defines. Each test pins one of them on a small DM
fixture, indexed end to end.
"""

from __future__ import annotations

from oracle import store
from oracle.config import RepoPaths
from oracle.indexer import run_index
from oracle.parser import parse_source
from oracle.resolve import _MacroTable, _expanded_var_decls


def _indexed(tmp_path, files: dict[str, str]) -> RepoPaths:
    for name, text in files.items():
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    paths = RepoPaths.discover(tmp_path)
    run_index(paths, quiet=True)
    return paths


def _edges(paths: RepoPaths, raw: str) -> list[tuple[str | None, str]]:
    conn = store.connect(paths.db_path)
    try:
        return [
            (row["callee_path"], row["resolution"])
            for row in conn.execute(
                "SELECT callee_path, resolution FROM calls WHERE callee_raw = ? AND synthetic = 0",
                (raw,),
            )
        ]
    finally:
        conn.close()


# --- locals named after their own type ----------------------------------------


def test_local_named_like_its_type_keeps_the_whole_type() -> None:
    src = (
        b"/datum/x/proc/run()\n"
        b"\tvar/obj/structure/closet/closet = locate()\n"
        b"\tvar/obj/machinery/door/door\n"
        b"\tvar/list/list = list()\n"
        b"\tvar/obj/item/thing\n"
    )
    types = {name: declared for _, name, declared, _ in parse_source(src).locals}
    assert types == {
        "closet": "/obj/structure/closet",
        "door": "/obj/machinery/door",
        "list": "/list",
        "thing": "/obj/item",
    }


def test_member_call_on_self_named_local_uses_the_override(tmp_path) -> None:
    paths = _indexed(
        tmp_path,
        {
            "code/doors.dm": (
                "/obj/machinery/proc/open()\n"
                "\treturn\n"
                "/obj/machinery/door/open()\n"
                "\treturn\n"
                "/datum/remote/proc/use(target)\n"
                "\tvar/obj/machinery/door/door = target\n"
                "\tdoor.open()\n"
            )
        },
    )
    # Before: the local was typed `/obj/machinery` and the edge went to the base.
    assert _edges(paths, "door.open") == [("/obj/machinery/door/proc/open", "receiver")]


# --- SpacemanDMM access macros ---------------------------------------------------


def test_var_access_macros_declare_vars_not_types() -> None:
    src = (
        b"/datum/status_effect\n"
        b"\tVAR_FINAL/mob/living/owner\n"
        b"\tVAR_PRIVATE/list/things = list()\n"
        b"\tVAR_PROTECTED/verb_path\n"
    )
    parsed = parse_source(src)
    paths = {symbol.path for symbol in parsed.symbols}
    assert "/datum/status_effect/var/owner" in paths
    assert "/datum/status_effect/var/things" in paths
    assert "/datum/status_effect/var/verb_path" in paths
    assert not any("VAR_" in path for path in paths)
    # Same-length rewrite: offsets and lines still match the file on disk.
    owner = next(s for s in parsed.symbols if s.name == "owner")
    assert owner.start_line == 2
    assert src[owner.start_byte:owner.end_byte] == b"VAR_FINAL/mob/living/owner"


def test_var_final_receiver_resolves_on_declared_type(tmp_path) -> None:
    paths = _indexed(
        tmp_path,
        {
            "code/effects.dm": (
                "/mob/living/proc/adjust_tox(amount)\n"
                "\treturn\n"
                "/obj/item/proc/adjust_tox(amount)\n"
                "\treturn\n"
                "/datum/status_effect\n"
                "\tVAR_FINAL/mob/living/owner\n"
                "/datum/status_effect/proc/tick()\n"
                "\towner.adjust_tox(1)\n"
            )
        },
    )
    assert _edges(paths, "owner.adjust_tox") == [("/mob/living/proc/adjust_tox", "receiver")]


# --- globals declared by macros --------------------------------------------------

GLOBALS_DEFINES = """\
#define GLOBAL_REAL(X, Typepath) var/global##Typepath/##X;
#define GLOBAL_RAW(X) /datum/controller/global_vars/var/global##X
#define GLOBAL_MANAGED(X, InitValue) /datum/controller/global_vars/proc/InitGlobal##X(){ X = ##InitValue; }
#define GLOBAL_DATUM_INIT(X, Typepath, InitValue) GLOBAL_RAW(Typepath/##X); GLOBAL_MANAGED(X, InitValue)
#define GLOBAL_LIST_INIT(X, InitValue) GLOBAL_RAW(/list/##X); GLOBAL_MANAGED(X, InitValue)
#define GLOBAL_LIST_EMPTY(X) GLOBAL_LIST_INIT(X, list())
#define SUBSYSTEM_DEF(X) GLOBAL_REAL(SS##X, /datum/controller/subsystem/##X);\\
/datum/controller/subsystem/##X/New(){ PreInit(); }\\
/datum/controller/subsystem/##X
"""

GLOBALS_CODE = """\
GLOBAL_REAL(GLOB, /datum/controller/global_vars)
GLOBAL_DATUM_INIT(manifest, /datum/manifest, new)
GLOBAL_LIST_EMPTY(mob_list)

SUBSYSTEM_DEF(tgui)
\tname = "tgui"
\tvar/list/open_uis = list()

/datum/controller/subsystem/tgui/proc/try_update_ui(mob/user)
\treturn

/datum/manifest/proc/modify(name)
\treturn

/datum/other/proc/modify(name)
\treturn

/datum/other/proc/try_update_ui(mob/user)
\treturn

/obj/machine/proc/ui_interact(mob/user)
\tSStgui.try_update_ui(user)
\tGLOB.manifest.modify("x")
\tvar/list/copy = GLOB.mob_list.Copy()
\tSStgui.open_uis.Cut()
"""


def test_macro_table_expands_nested_declaration_macros() -> None:
    rows = [
        {"name": name, "value": value}
        for name, value in (
            ("GLOBAL_REAL", "(X, Typepath) var/global##Typepath/##X;"),
            ("SUBSYSTEM_DEF", "(X) GLOBAL_REAL(SS##X, /datum/controller/subsystem/##X); /datum/controller/subsystem/##X"),
        )
    ]
    expanded = _MacroTable(rows).expand("SUBSYSTEM_DEF", "tgui")
    assert expanded is not None
    assert "var/global/datum/controller/subsystem/tgui/SStgui" in expanded
    assert _expanded_var_decls(expanded) == [
        (None, "SStgui", "/datum/controller/subsystem/tgui")
    ]
    # Wrong arity or an unknown macro expands to nothing rather than guessing.
    assert _MacroTable(rows).expand("SUBSYSTEM_DEF", "a, b") is None
    assert _MacroTable(rows).expand("NOT_A_MACRO", "a") is None


def test_macro_declared_globals_type_their_receivers(tmp_path) -> None:
    paths = _indexed(
        tmp_path,
        {"code/__DEFINES/globals.dm": GLOBALS_DEFINES, "code/game.dm": GLOBALS_CODE},
    )
    # Two procs share each name, so name lookup alone could only guess.
    assert _edges(paths, "SStgui.try_update_ui") == [
        ("/datum/controller/subsystem/tgui/proc/try_update_ui", "receiver")
    ]
    assert _edges(paths, "GLOB.manifest.modify") == [("/datum/manifest/proc/modify", "receiver")]
    # A GLOBAL_LIST is a /list, so `.Copy()` is the engine's.
    assert _edges(paths, "GLOB.mob_list.Copy") == [(None, "builtin")]
    # A var declared in the SUBSYSTEM_DEF body belongs to the subsystem type.
    assert _edges(paths, "SStgui.open_uis.Cut") == [(None, "builtin")]


def test_type_var_shadows_a_macro_global(tmp_path) -> None:
    code = GLOBALS_CODE + (
        "/datum/shadow\n"
        "\tvar/datum/other/SStgui\n"
        "/datum/shadow/proc/go(mob/user)\n"
        "\tSStgui.try_update_ui(user)\n"
        "\tglobal.SStgui.try_update_ui(user)\n"
    )
    paths = _indexed(
        tmp_path,
        {"code/__DEFINES/globals.dm": GLOBALS_DEFINES, "code/game.dm": code},
    )
    edges = _edges(paths, "SStgui.try_update_ui")
    assert ("/datum/other/proc/try_update_ui", "receiver") in edges
    assert _edges(paths, "global.SStgui.try_update_ui") == [
        ("/datum/controller/subsystem/tgui/proc/try_update_ui", "receiver")
    ]


# --- `..()` into engine procs -----------------------------------------------------


def test_parent_call_into_engine_proc_is_builtin(tmp_path) -> None:
    paths = _indexed(
        tmp_path,
        {
            "code/new.dm": (
                "/datum/thing/New()\n"
                "\t..()\n"
                "/datum/thing/proc/custom()\n"
                "\t..()\n"
            )
        },
    )
    resolutions = sorted(resolution for _, resolution in _edges(paths, ".."))
    # `New` is the engine's; a user proc with no parent stays unresolved.
    assert resolutions == ["builtin", "unresolved"]


def test_member_call_on_atom_still_reaches_turf_override(tmp_path) -> None:
    # `Enter` is an engine proc of /atom, but the engine set only answers
    # `..()`: a member call must still find the code-defined override.
    paths = _indexed(
        tmp_path,
        {
            "code/move.dm": (
                "/turf/Enter(atom/movable/mover)\n"
                "\treturn ..()\n"
                "/atom/movable/proc/step_into(atom/newloc)\n"
                "\tnewloc.Enter(src)\n"
            )
        },
    )
    assert _edges(paths, "newloc.Enter") == [("/turf/proc/Enter", "virtual")]
