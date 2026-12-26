"""What the parser reads from one DM file, and what it must not take for a declaration."""

from __future__ import annotations

from pathlib import Path

from oracle.parser import parse_file, parse_source
from oracle.parser.procs import stands_in_code

SNIPPET = '''/// A test item.
/obj/item/thing
\tvar/name = "thing"
\tvar/mob/living/target
\tvar/obj/item/held

/obj/item/thing/proc/pickup(mob/user, obj/item/tool)
\tvar/mob/living/target = user
\tfor(var/mob/M in range(3))
\t\tM.attack_self()
\tuser.put_in_hands(tool)
\ttarget.attack_self()
\t..()

/obj/item/thing/attack_self(mob/user)
\treturn

mob/Destroy()
\treturn

#define SHOULD_CALL_PARENT(x) if(!(x)) stack_trace("no parent")
#include "defines.dm"
'''


def _parse(tmp_path: Path):
    path = tmp_path / "test.dm"
    path.write_text(SNIPPET, encoding="utf-8")
    return parse_file(path, tmp_path)


def test_extracts_types_and_members(tmp_path: Path) -> None:
    parsed = _parse(tmp_path)
    assert parsed.error is None

    paths = {symbol.path for symbol in parsed.symbols}
    assert "/obj/item/thing" in paths
    assert "/obj/item/thing/var/name" in paths
    assert "/obj/item/thing/var/target" in paths
    assert "/obj/item/thing/var/held" in paths
    assert "/obj/item/thing/proc/pickup" in paths
    assert "/obj/item/thing/proc/attack_self" in paths


def test_prefix_form_declares_proc_not_type(tmp_path: Path) -> None:
    parsed = _parse(tmp_path)
    destroy = [s for s in parsed.symbols if s.path == "/mob/proc/Destroy"]
    assert len(destroy) == 1
    assert destroy[0].kind == "proc"
    # The prefix form must not create a duplicate /mob type declaration.
    mob_types = [s for s in parsed.symbols if s.path == "/mob" and s.kind == "type"]
    assert mob_types == []


def test_typed_vars_keep_their_declared_type(tmp_path: Path) -> None:
    parsed = _parse(tmp_path)
    target = next(s for s in parsed.symbols if s.path == "/obj/item/thing/var/target")
    assert target.signature == "var/mob/living/target"


def test_proc_parameters_are_typed(tmp_path: Path) -> None:
    parsed = _parse(tmp_path)
    params = {(name, declared) for _proc, name, declared, _pos in parsed.params}
    assert ("user", "/mob") in params
    assert ("tool", "/obj/item") in params


def test_local_vars_are_typed(tmp_path: Path) -> None:
    parsed = _parse(tmp_path)
    locals_ = {(name, declared) for _proc, name, declared, _line in parsed.locals}
    assert ("target", "/mob/living") in locals_
    assert ("M", "/mob") in locals_


def test_calls_are_attributed_to_the_enclosing_proc(tmp_path: Path) -> None:
    parsed = _parse(tmp_path)
    by_raw = {call.callee_raw: call for call in parsed.calls}
    assert by_raw["user.put_in_hands"].caller_path == "/obj/item/thing/proc/pickup"
    assert by_raw["target.attack_self"].caller_path == "/obj/item/thing/proc/pickup"
    assert by_raw[".."].caller_path == "/obj/item/thing/proc/pickup"


def test_chained_calls_drop_the_inner_arguments(tmp_path: Path) -> None:
    path = tmp_path / "chain.dm"
    path.write_text(
        "/obj/thing/proc/go(mob/user)\n"
        "\tuser.get_item().attack_self(user)\n",
        encoding="utf-8",
    )
    parsed = parse_file(path, tmp_path)
    raws = {call.callee_raw for call in parsed.calls}
    # The inner call's arguments must not end up inside the outer target.
    assert "user.get_item().attack_self" not in raws
    assert "user.get_item.attack_self" in raws
    assert "user.get_item" in raws


def test_macro_invocations_are_recorded_by_name(tmp_path: Path) -> None:
    path = tmp_path / "macro.dm"
    path.write_text(
        "#define RUSTG_CALL(x, y) x\n"
        "/obj/thing/proc/go()\n"
        '\tRUSTG_CALL(RUST_G, "unix_timestamp")\n',
        encoding="utf-8",
    )
    parsed = parse_file(path, tmp_path)
    raws = {call.callee_raw for call in parsed.calls}
    assert "RUSTG_CALL" in raws
    assert 'RUSTG_CALL(RUST_G, "unix_timestamp")' not in raws


def test_a_call_on_a_call_result_is_recorded_once(tmp_path: Path) -> None:
    path = tmp_path / "nested.dm"
    path.write_text(
        "/obj/thing/proc/go()\n"
        '\tcall(src, "do_thing")(1)\n',
        encoding="utf-8",
    )
    parsed = parse_file(path, tmp_path)
    raws = [call.callee_raw for call in parsed.calls]
    # The outer and inner call nodes start at the same position.
    assert raws.count("call") == 1


def test_defines_and_includes(tmp_path: Path) -> None:
    parsed = _parse(tmp_path)
    assert any(name == "SHOULD_CALL_PARENT" for name, _value, _line in parsed.defines)
    assert "defines.dm" in parsed.includes

def test_explicit_parent_type_replaces_the_path_edge(tmp_path: Path) -> None:
    path = tmp_path / "child.dm"
    path.write_text(
        "/obj/child\n"
        "\tparent_type = /obj/base\n"
        "\tvar/x = 1\n",
        encoding="utf-8",
    )
    parsed = parse_file(path, tmp_path)
    assert parsed.error is None
    # The implicit `/obj` edge must not survive next to the explicit parent.
    assert parsed.inherits == [("/obj/child", "/obj/base", 1)]


def test_type_body_holds_var_declarations_only(tmp_path: Path) -> None:
    path = tmp_path / "body.dm"
    path.write_text(
        "/obj/thing\n"
        '\tvar/name = "thing"\n'
        "\tvar/mob/living/target\n"
        "\n"
        "/obj/thing/proc/go()\n"
        "\treturn\n",
        encoding="utf-8",
    )
    parsed = parse_file(path, tmp_path)
    thing = next(s for s in parsed.symbols if s.path == "/obj/thing" and s.kind == "type")
    assert "var/name" in thing.body
    assert "var/mob/living/target" in thing.body
    # Nested procs are separate symbols; duplicating them here would make every
    # type body contain the whole subtree.
    assert "proc/go" not in thing.body


def test_type_without_members_has_an_empty_body(tmp_path: Path) -> None:
    path = tmp_path / "empty.dm"
    path.write_text("/obj/empty\n", encoding="utf-8")
    parsed = parse_file(path, tmp_path)
    empty = next(s for s in parsed.symbols if s.path == "/obj/empty" and s.kind == "type")
    assert empty.body == ""


def test_bodyless_type_keeps_its_full_path(tmp_path: Path) -> None:
    path = tmp_path / "empty.dm"
    path.write_text("/obj/empty\n", encoding="utf-8")
    parsed = parse_file(path, tmp_path)
    paths = {s.path for s in parsed.symbols if s.kind == "type"}
    # The grammar flattens a bodyless type into sibling identifiers; taking
    # only the last one would index this as `/empty`.
    assert paths == {"/obj/empty"}


def test_nested_paths_do_not_emit_the_root_segment(tmp_path: Path) -> None:
    path = tmp_path / "nested.dm"
    path.write_text("/obj/a/b\n\tvar/x = 1\n", encoding="utf-8")
    parsed = parse_file(path, tmp_path)
    paths = {s.path for s in parsed.symbols if s.kind == "type"}
    assert paths == {"/obj/a", "/obj/a/b"}
    # `/obj` is the root segment of the chain, not a declaration in this file.
    assert "/obj" not in paths


def test_bodyless_deep_type_keeps_every_segment(tmp_path: Path) -> None:
    path = tmp_path / "deep.dm"
    path.write_text("/datum/component/foo/bar\n", encoding="utf-8")
    parsed = parse_file(path, tmp_path)
    paths = {s.path for s in parsed.symbols if s.kind == "type"}
    # The grammar flattens the tail into sibling identifiers; reading only the
    # `name` field would index this as `/datum/bar`.
    assert "/datum/component/foo/bar" in paths
    assert "/datum/bar" not in paths


def test_type_span_starts_at_the_declaration(tmp_path: Path) -> None:
    source = "/obj/a/b\n\tvar/x = 1\n"
    path = tmp_path / "span.dm"
    path.write_bytes(source.encode())
    parsed = parse_file(path, tmp_path)
    for symbol in parsed.symbols:
        if symbol.kind != "type":
            continue
        # The grammar gives each segment its own node and leaves the leading
        # `/` outside it; a span that starts at `b` would make an inserted
        # subtype look like a member of its parent.
        text = source.encode()[symbol.start_byte : symbol.end_byte].decode()
        assert text.startswith("/obj/a"), (symbol.path, text[:20])


def test_relative_subtype_span_starts_at_its_own_segment(tmp_path: Path) -> None:
    source = "/obj/a\n\tvar/x = 1\n\tb\n\t\tvar/y = 2\n"
    path = tmp_path / "relative.dm"
    path.write_bytes(source.encode())
    parsed = parse_file(path, tmp_path)
    subtype = next(s for s in parsed.symbols if s.path == "/obj/a/b")
    text = source.encode()[subtype.start_byte : subtype.end_byte].decode()
    assert text.startswith("b\n"), text[:20]


def test_stray_identifier_after_a_member_value_is_not_a_subtype(tmp_path: Path) -> None:
    # `0 SECONDS` makes the grammar attach `SECONDS` as the `name` field of the
    # enclosing subtype. Joining it would index the type as `/datum/foo/SECONDS`
    # and attribute every later member to that invented path.
    path = tmp_path / "stray.dm"
    path.write_text(
        '/datum/foo\n\tname = "Foo"\n\tcooldown_time = 0 SECONDS\n\tvar/x = 1\n',
        encoding="utf-8",
    )
    parsed = parse_file(path, tmp_path)
    paths = {s.path for s in parsed.symbols}
    assert "/datum/foo" in paths
    assert "/datum/foo/var/x" in paths
    assert not any("/SECONDS" in p for p in paths), paths


def test_stray_identifier_does_not_hide_the_type(tmp_path: Path) -> None:
    # The stray identifier also sits on the same line as the member it follows,
    # which used to make the type look like the `mob/Destroy()` prefix form.
    path = tmp_path / "stray_first.dm"
    path.write_text(
        "/datum/foo\n\tcooldown_time = 0 SECONDS\n\tvar/x = 1\n",
        encoding="utf-8",
    )
    parsed = parse_file(path, tmp_path)
    types = {s.path for s in parsed.symbols if s.kind == "type"}
    assert types == {"/datum/foo"}


def test_modified_locals_keep_their_declared_type(tmp_path: Path) -> None:
    path = tmp_path / "static_locals.dm"
    path.write_text(
        "/obj/thing/proc/go()\n"
        "\tvar/static/list/cache = list()\n"
        "\tvar/static/mob/living/target\n"
        "\tvar/tmp/obj/item/held\n"
        "\tvar/const/limit = 3\n",
        encoding="utf-8",
    )
    parsed = parse_file(path, tmp_path)
    locals_ = {name: declared for _proc, name, declared, _line in parsed.locals}
    # The modifier wraps the type node, so a direct-child lookup misses it.
    assert locals_["cache"] == "/list"
    assert locals_["target"] == "/mob/living"
    assert locals_["held"] == "/obj/item"
    assert locals_["limit"] is None


def test_local_vars_are_not_indexed_as_type_members(tmp_path: Path) -> None:
    path = tmp_path / "locals.dm"
    path.write_text(
        "/obj/thing\n"
        '\tvar/name = "thing"\n'
        "\n"
        "/obj/thing/proc/go()\n"
        "\tvar/local_only = 1\n"
        "\tfor(var/mob/M in range(3))\n"
        "\t\tM.attack_self()\n",
        encoding="utf-8",
    )
    parsed = parse_file(path, tmp_path)
    paths = {s.path for s in parsed.symbols if s.kind == "var"}
    # A proc-local belongs to the proc, not to the owner type: indexing it as
    # `/obj/thing/var/local_only` would put every local on the type.
    assert "/obj/thing/var/local_only" not in paths
    assert "/obj/thing/var/M" not in paths
    assert paths == {"/obj/thing/var/name"}
    locals_ = {(name, declared) for _proc, name, declared, _line in parsed.locals}
    assert ("local_only", None) in locals_
    assert ("M", "/mob") in locals_


def test_doc_comments_are_attached_to_the_definition(tmp_path: Path) -> None:
    parsed = _parse(tmp_path)
    thing = next(s for s in parsed.symbols if s.path == "/obj/item/thing" and s.kind == "type")
    assert thing.doc == "A test item."


def _doc(tmp_path: Path, source: str) -> str | None:
    path = tmp_path / "doc.dm"
    path.write_text(source, encoding="utf-8")
    parsed = parse_file(path, tmp_path)
    thing = next(s for s in parsed.symbols if s.path == "/obj/thing")
    return thing.doc


def test_single_line_block_doc_comment_drops_the_delimiter(tmp_path: Path) -> None:
    # `/* ... */` used to keep the trailing `*/` in the doc text.
    assert _doc(tmp_path, "/* A doc comment. */\n/obj/thing\n") == "A doc comment."


def test_block_doc_comment_does_not_collect_the_line_above_it(tmp_path: Path) -> None:
    # The scan used to continue past the `/*` line and attach `// unrelated`.
    assert (
        _doc(tmp_path, "// unrelated\n/* A doc comment. */\n/obj/thing\n")
        == "A doc comment."
    )


def test_a_blank_line_ends_the_doc_comment(tmp_path: Path) -> None:
    # A comment separated from the definition is not its doc.
    assert _doc(tmp_path, "/// A doc comment.\n\n/obj/thing\n") is None


def test_a_trailing_block_comment_is_not_a_doc_comment(tmp_path: Path) -> None:
    assert _doc(tmp_path, "var/x = 1 /* note */\n/obj/thing\n") is None


def test_defines_after_a_multiline_macro_call_are_collected(tmp_path: Path) -> None:
    path = tmp_path / "macro_body.dm"
    path.write_text(
        "#define FIRST 1\n"
        "DEFINE_BITFIELD(flags, list(\n"
        "\tONE = \"one\",\n"
        "\tTWO = \"two\",\n"
        "))\n"
        "#define AFTER (1<<0)\n"
        "#define WITH_ARG(x) (x + 1)\n",
        encoding="utf-8",
    )
    parsed = parse_file(path, tmp_path)
    names = {name for name, _value, _line in parsed.defines}
    # The grammar turns the multi-line macro call into a `preproc_call` whose
    # body block holds the rest of the file; a walk that stops at the call
    # loses every define after it.
    assert names == {"FIRST", "AFTER", "WITH_ARG"}


def test_consecutive_defines_are_all_collected(tmp_path: Path) -> None:
    path = tmp_path / "consecutive.dm"
    path.write_text(
        "#define A \"a\"\n"
        "#define B \"b\"\n"
        "#define C \"c\"\n",
        encoding="utf-8",
    )
    parsed = parse_file(path, tmp_path)
    # The grammar nests each `#define` inside the previous one.
    assert [name for name, _value, _line in parsed.defines] == ["A", "B", "C"]


def test_a_commented_out_define_is_not_indexed(tmp_path: Path) -> None:
    path = tmp_path / "comments.dm"
    path.write_text(
        "#define REAL 1\n"
        "/*\n"
        "#define FAKE 2\n"
        "*/\n"
        "// #define ALSO_FAKE 3\n",
        encoding="utf-8",
    )
    parsed = parse_file(path, tmp_path)
    assert [name for name, _value, _line in parsed.defines] == ["REAL"]


def test_a_block_comment_marker_inside_a_string_is_not_a_comment(tmp_path: Path) -> None:
    path = tmp_path / "string_marker.dm"
    path.write_text(
        'var/x = "/* not a comment"\n'
        "#define REAL 1\n"
        'var/y = "*/"\n'
        "#define AFTER 2\n",
        encoding="utf-8",
    )
    parsed = parse_file(path, tmp_path)
    # A `/*` inside a string used to blank every following line until a `*/`.
    assert [name for name, _value, _line in parsed.defines] == ["REAL", "AFTER"]


def test_a_multiline_define_joins_its_continuations(tmp_path: Path) -> None:
    path = tmp_path / "continuation.dm"
    path.write_text(
        "#define FLAGS list( \\\n"
        "\tONE, \\\n"
        "\tTWO \\\n"
        ")\n"
        "#define AFTER 1\n",
        encoding="utf-8",
    )
    parsed = parse_file(path, tmp_path)
    values = {name: value for name, value, _line in parsed.defines}
    assert set(values) == {"FLAGS", "AFTER"}
    assert "ONE" in values["FLAGS"] and "TWO" in values["FLAGS"]
    assert values["AFTER"] == "1"


def test_chain_level_span_is_not_taken_from_a_subtype_proc(tmp_path: Path) -> None:
    # `/obj/item` is a chain level whose node also spans `/obj/item/sword/proc/hit`.
    # Its span must stay on its own declaration, or dedupe keeps the subtype's
    # span and the `var` lines fall outside the type.
    source = "/obj/item\n\tvar/force = 1\n\n/obj/item/sword/proc/hit()\n\treturn\n"
    path = tmp_path / "chain.dm"
    path.write_bytes(source.encode())
    parsed = parse_file(path, tmp_path)
    item = [s for s in parsed.symbols if s.kind == "type" and s.path == "/obj/item"]
    assert item, "expected the /obj/item type symbols"
    own = max(item, key=lambda s: s.end_byte - s.start_byte)
    assert (own.start_line, own.end_line) == (1, 2)
    assert source.encode()[own.start_byte : own.end_byte].decode().endswith("var/force = 1")


def test_every_proc_of_a_block_is_one_of_its_own(tmp_path: Path) -> None:
    """`proc` on a line of its own can stand above several procs."""
    source = (
        "/obj/lamp\n\tproc\n\t\tlit(power)\n\t\t\treturn power\n\n\t\t// Off.\n\t\tdim(mob/user, step)\n"
        "\t\t\tvar/left = step\n\t\t\tlit(left)\n\n\tproc/glow(colour)\n\t\treturn\n"
    )
    path = tmp_path / "a.dm"
    path.write_text(source)
    parsed = parse_file(path, tmp_path)
    procs = [(item.path, item.start_line, item.end_line) for item in parsed.symbols if item.kind == "proc"]
    assert procs == [("/obj/lamp/proc/lit", 3, 4), ("/obj/lamp/proc/dim", 7, 9), ("/obj/lamp/proc/glow", 11, 12)]
    assert [(path, name) for path, name, *_ in parsed.params] == [
        ("/obj/lamp/proc/lit", "power"),
        ("/obj/lamp/proc/dim", "user"),
        ("/obj/lamp/proc/dim", "step"),
        ("/obj/lamp/proc/glow", "colour"),
    ]
    assert [(call.callee_raw, call.caller_path) for call in parsed.calls if call.callee_raw == "lit"] == [
        ("lit", "/obj/lamp/proc/dim")
    ]


def test_a_call_the_grammar_takes_for_a_definition() -> None:
    """After what it cannot read, the grammar makes `glow()` in a body a proc of the type."""
    code = (
        "/obj/lamp/proc/lit(mob/user)\n    if(user)\n        dim(user)\n\n    // Now.\n    glow()\n"
        "/obj/lamp // (old)\n\ttext = {\"\nLeft click (or both)\n\"}\n\tdim(user)\n\t\treturn\n"
        "ADMIN_ONLY(x)\n\tglow()\n"
    )
    lines = code.splitlines()
    found = [
        number
        for number, line in enumerate(lines, 1)
        for name in ("dim", "glow")
        if stands_in_code(name, lines, number - 1)
    ]
    assert found == [3, 6]


def test_parser_rejects_error_recovered_fake_procs_and_broken_types() -> None:
    source = (
        "/datum/ticket_history_holder\n"
        "\tvar/list/ticket_histories = list()\n"
        "\n"
        "/datum/ticket_history_holder/proc/cache_history_for_ckey(ckey, entries = 5)\n"
        "\tfor(var/s in lookup_targets)\n"
        "\t\tASYNC\n"
        "\t\t\tvar/x = 1\n"
        "\tUNTIL(lookup_targets.len == 0)\n"
        "\tif(!length(history_cache))\n"
        "\t\tto_chat(usr, span_adminnotice(\"No ticket history!\"))\n"
        "\t\treturn\n"
        "\tto_chat(usr, span_adminnotice(\"Done!\"))\n"
        "\n"
        "/datum/ticket_history_holder/ui_state(mob/user)\n"
        "\treturn GLOB.admin_state\n"
    )
    parsed = parse_source(source.encode("utf-8"), "code/ticket.dm")
    paths = {s.path for s in parsed.symbols}
    assert "/datum/proc/to_chat" not in paths
    assert "/datum/proc/UNTIL" not in paths
    assert "/datum/ticket_history_holder/proc/cache_history_for_ckey" in paths
    assert "/datum/ticket_history_holder/proc/ui_state" in paths


def test_parser_rejects_prefix_chain_trailing_siblings_and_broken_path_fragment() -> None:
    source = (
        "/datum/controller/subsystem/shuttle/proc/generate_transit()\n"
        "\tif(WEST)\n"
        "\t\ttransit_path = /turf/open/space/transit/west\n"
        "\tvar/x = 1\n"
        "\tif(!midpoint)\n"
        "\t\tqdel(proposal)\n"
        "\t\treturn FALSE\n"
        "\n"
        "/datum/controller/subsystem/shuttle/proc/transit_space_clearing(datum/source)\n"
        "\tSIGNAL_HANDLER\n"
        "\ttransit_utilized -= (source.width + 2) * (source.height + 2)\n"
        "\n"
        "/datum/controller/subsystem/shuttle/Recover()\n"
        "\tinitialized = SSshuttle.initialized\n"
        "\n"
        "/datum/controller/subsystem/shuttle/proc/load_template()\n"
        "\tif(!found)\n"
        "\t\tfor(var/t in affected)\n"
        "\t\t\tvar/turf/T0 = t\n"
        "\t\t\tT0.empty()\n"
        "\t\tmessage_admins(msg)\n"
        "\t\tWARNING(msg)\n"
        "\t\treturn\n"
        "\n"
        "/datum/controller/subsystem/shuttle/ui_data(mob/user)\n"
        "\tvar/list/data = list()\n"
        "\treturn data\n"
    )
    parsed = parse_source(source.encode("utf-8"), "code/shuttle.dm")
    paths = {s.path for s in parsed.symbols}
    assert "/turf" not in paths
    assert "/turf/proc/qdel" not in paths
    assert "/datum/controller/proc/message_admins" not in paths
    assert "/datum/controller/proc/WARNING" not in paths
    assert "/datum/controller/subsystem/shuttle/proc/empty" not in paths
    assert "/datum/controller/subsystem/shuttle/proc/transit_space_clearing" in paths
    assert "/datum/controller/subsystem/shuttle/proc/ui_data" in paths
    assert not any("\n" in c.callee_raw or "\r" in c.callee_raw for c in parsed.calls)


def test_parser_rejects_macro_proc_overrides_but_keeps_valid_procs() -> None:
    source = (
        "/mob/bot\n"
        "\tCOOLDOWN_DECLARE(attack_cd)\n"
        "\tSET_BASE_PIXEL(4, 4)\n"
        "\tADD_TRAIT(src, TRAIT_X, INNATE_TRAIT)\n"
        "\n"
        "/mob/bot/New()\n"
        "\t..()\n"
        "\n"
        "/mob/bot/Destroy()\n"
        "\treturn ..()\n"
        "\n"
        "/mob/bot/ATTACK()\n"
        "\treturn 1\n"
        "\n"
        "/mob/bot/zap_act(power, zap_flags) // :::^^^)))\n"
        "\treturn power\n"
        "\n"
        "/mob/bot/update_icon_state(streak = \"\", time = 2 SECONDS)\n"
        "\treturn\n"
    )
    parsed = parse_source(source.encode("utf-8"), "code/bot.dm")
    procs = {s.path for s in parsed.symbols if s.kind == "proc"}
    assert "/mob/bot/proc/COOLDOWN_DECLARE" not in procs
    assert "/mob/bot/proc/SET_BASE_PIXEL" not in procs
    assert "/mob/bot/proc/ADD_TRAIT" not in procs
    assert {
        "/mob/bot/proc/New",
        "/mob/bot/proc/Destroy",
        "/mob/bot/proc/ATTACK",
        "/mob/bot/proc/zap_act",
        "/mob/bot/proc/update_icon_state",
    } <= procs


def test_defines_after_slash_star_banner_and_trailing_comments() -> None:
    source = (
        "///***Food price classes***\n"
        "#define FOOD_PRICE_WORTHLESS 0\n"
        "#define FOOD_PRICE_TRASH 25 // cheap food\n"
        "#define COMSIG_HIT \"comsig_hit\" // hit signal\n"
        "#define URL_EXAMPLE \"https://example.com\" // keep url\n"
    )
    parsed = parse_source(source.encode("utf-8"), "code/__DEFINES/food.dm")
    defines = {name: val for name, val, _line in parsed.defines}
    assert defines["FOOD_PRICE_WORTHLESS"] == "0"
    assert defines["FOOD_PRICE_TRASH"] == "25"
    assert defines["COMSIG_HIT"] == '"comsig_hit"'
    assert defines["URL_EXAMPLE"] == '"https://example.com"'
