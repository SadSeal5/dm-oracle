"""Regression tests for Wave 1 security, parser, indexer, eval, and embed fixes."""

from __future__ import annotations

import asyncio
import json
import shutil
import sqlite3
import subprocess
from pathlib import Path

import numpy as np
import pytest
from typer.testing import CliRunner

from helpers import add_symbol
from oracle import ci, embed, eval as eval_mod, indexer, query, store
from oracle.cli import app
from oracle.config import RepoPaths
from oracle.indexer import ensure_fresh, run_index
from oracle.parser import parse_source

needs_git = pytest.mark.skipif(shutil.which("git") is None, reason="git is not installed")


def _write(root: Path, rel: str, text: str) -> Path:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _git(root: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True)


def _init_git_repo(root: Path) -> None:
    _write(root, "code/a.dm", "/obj/item\n\tvar/x = 1\n")
    _git(root, "init", "-q")
    _git(root, "add", ".")
    _git(
        root,
        "-c",
        "user.name=oracle",
        "-c",
        "user.email=oracle@example.invalid",
        "commit",
        "-q",
        "-m",
        "init",
    )


# --- 1. Security: git flag injection protection -------------------------------


@needs_git
def test_git_helpers_reject_flag_and_control_char_injection(tmp_path: Path) -> None:
    _init_git_repo(tmp_path)
    pwn_target = tmp_path / "pwned.txt"

    for bad in (f"--output={pwn_target}", "-n", "HEAD\x00evil", "HEAD\nevil", "HEAD\revil"):
        with pytest.raises(ValueError, match="invalid git ref"):
            ci.git_diff(tmp_path, base=bad)
        assert not pwn_target.exists()
        assert ci.git_has_rev(tmp_path, bad) is False
        with pytest.raises(ValueError, match="invalid git ref"):
            ci.git_show(tmp_path, bad, "code/a.dm")

    # Valid refs still work with --end-of-options.
    assert ci.git_has_rev(tmp_path, "HEAD") is True
    assert ci.git_show(tmp_path, "HEAD", "code/a.dm") == "/obj/item\n\tvar/x = 1\n"
    assert ci.git_show(tmp_path, "HEAD", "code/missing.dm") is None
    _write(tmp_path, "code/a.dm", "/obj/item\n\tvar/x = 2\n")
    diff_text = ci.git_diff(tmp_path, base="HEAD")
    assert "+	var/x = 2" in diff_text
    assert "+	var/x = 2" in ci.git_diff(tmp_path, base=None)
    assert ci.git_diff(tmp_path, base=None, staged=True) == ""


@needs_git
def test_mcp_ci_returns_json_error_on_flag_injection(tmp_path: Path) -> None:
    pytest.importorskip("mcp")
    from oracle.mcp_server import create_server

    _init_git_repo(tmp_path)
    paths = RepoPaths.discover(tmp_path)
    run_index(paths, quiet=True)
    pwn_target = tmp_path / "mcp_pwn.txt"

    server = create_server(paths, auto_refresh=False)
    result = asyncio.run(
        server.call_tool("oracle_ci", {"base": f"--output={pwn_target}"})
    )
    payload = json.loads(result.content[0].text)
    assert "error" in payload
    assert "invalid git ref" in payload["error"]
    assert not pwn_target.exists()


# --- 2. Parser hardening ------------------------------------------------------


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


def test_verb_unification_across_parser_ci_and_embed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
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
    _write(tmp_path, "code/verbs.dm", source)
    paths = RepoPaths.discover(tmp_path)
    run_index(paths, quiet=True)

    conn = store.connect(paths.db_path)
    try:
        verb_row = conn.execute(
            "SELECT id, kind, body_hash FROM symbols WHERE path = '/mob/player/verb/inspect_item'"
        ).fetchone()
        assert verb_row is not None
        assert verb_row["kind"] == "verb"
        assert verb_row["body_hash"]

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

        def fake_encode(self, texts: list[str], batch_size: int = 256) -> np.ndarray:
            return np.tile(np.array([[1.0, 0.0]], dtype=np.float32), (len(texts), 1))

        monkeypatch.setattr(embed.Embedder, "encode", fake_encode)
        embed.build_embeddings(conn, model_name="fake-verb-model", quiet=True)
        embedded_ids = {
            r["symbol_id"]
            for r in conn.execute("SELECT symbol_id FROM embeddings")
        }
        assert verb_row["id"] in embedded_ids
    finally:
        conn.close()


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


def test_multi_signal_list_and_global_proc_ref_deduplication(tmp_path: Path) -> None:
    source = (
        "#define COMSIG_A \"a\"\n"
        "#define COMSIG_B \"b\"\n"
        "#define COMSIG_C \"c\"\n"
        "#define COMSIG_D \"d\"\n"
        "\n"
        "/proc/global_helper()\n"
        "\treturn\n"
        "\n"
        "/proc/arg_cb()\n"
        "\treturn\n"
        "\n"
        "/datum/thing/proc/on_sig()\n"
        "\treturn\n"
        "\n"
        "/datum/thing/proc/setup()\n"
        "\tRegisterSignal(src, list(COMSIG_A, COMSIG_B), PROC_REF(on_sig))\n"
        "\tRegisterSignals(src, list(COMSIG_C, COMSIG_D), GLOBAL_PROC_REF(global_helper))\n"
        "\taddtimer(CALLBACK(GLOBAL_PROC, GLOBAL_PROC_REF(global_helper)), 5)\n"
        "\taddtimer(CALLBACK(src, PROC_REF(on_sig), GLOBAL_PROC_REF(arg_cb)), 5)\n"
        "\tvar/cb = GLOBAL_PROC_REF(global_helper)\n"
        "\tSEND_SIGNAL(src, COMSIG_B)\n"
        "\tSEND_SIGNAL(src, COMSIG_D)\n"
    )
    _write(tmp_path, "code/sigs.dm", source)
    paths = RepoPaths.discover(tmp_path)
    run_index(paths, quiet=True)

    conn = store.connect(paths.db_path)
    try:
        reg_signals = {
            (r["signal"], r["handler_path"])
            for r in conn.execute("SELECT signal, handler_path FROM signals WHERE kind = 'register'")
        }
        assert reg_signals == {
            ("COMSIG_A", "/datum/thing/proc/on_sig"),
            ("COMSIG_B", "/datum/thing/proc/on_sig"),
            ("COMSIG_C", "/proc/global_helper"),
            ("COMSIG_D", "/proc/global_helper"),
        }
        synthetic = {
            (r["callee_raw"], r["callee_path"])
            for r in conn.execute("SELECT callee_raw, callee_path FROM calls WHERE synthetic = 1")
        }
        assert ("COMSIG_B", "/datum/thing/proc/on_sig") in synthetic
        assert ("COMSIG_D", "/proc/global_helper") in synthetic

        # RegisterSignals line has only 1 'signal' edge (no duplicate 'callback' edge).
        reg_line_calls = conn.execute(
            "SELECT kind, callee_path FROM calls WHERE line = 17 AND synthetic = 0 AND kind != 'call'"
        ).fetchall()
        assert [(r["kind"], r["callee_path"]) for r in reg_line_calls] == [
            ("signal", "/proc/global_helper")
        ]

        # CALLBACK(GLOBAL_PROC, GLOBAL_PROC_REF(global_helper)) emits 1 callback edge, not 2.
        cb_line_calls = conn.execute(
            "SELECT kind, callee_path FROM calls WHERE line = 18 AND kind = 'callback'"
        ).fetchall()
        assert [(r["kind"], r["callee_path"]) for r in cb_line_calls] == [
            ("callback", "/proc/global_helper")
        ]

        # GLOBAL_PROC_REF as a non-handler argument and standalone var both remain indexed.
        arg_cb_calls = conn.execute(
            "SELECT kind, callee_path FROM calls WHERE line = 19 AND kind = 'callback' ORDER BY col"
        ).fetchall()
        assert [(r["kind"], r["callee_path"]) for r in arg_cb_calls] == [
            ("callback", "/datum/thing/proc/on_sig"),
            ("callback", "/proc/arg_cb"),
        ]
        standalone = conn.execute(
            "SELECT kind, callee_path FROM calls WHERE line = 20"
        ).fetchall()
        assert [(r["kind"], r["callee_path"]) for r in standalone] == [
            ("callback", "/proc/global_helper")
        ]
    finally:
        conn.close()


# --- 3. Indexer durability & concurrency --------------------------------------


def test_run_index_rolls_back_a_crash_in_resolve_all(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write(tmp_path, "code/a.dm", "/proc/helper()\n\treturn\n")
    paths = RepoPaths.discover(tmp_path)
    run_index(paths, quiet=True)
    _write(tmp_path, "code/b.dm", "/mob/proc/go()\n\thelper()\n")

    def boom(_conn, **_kwargs):
        raise RuntimeError("simulated crash before resolve_all")

    monkeypatch.setattr(indexer, "resolve_all", boom)
    with pytest.raises(RuntimeError, match="simulated crash"):
        run_index(paths, quiet=True)

    conn = store.connect(paths.db_path)
    try:
        # Nothing of the failed run is visible: no marker, no unresolved edge.
        assert store.get_meta(conn, "needs_resolve", "0") == "0"
        assert conn.execute("SELECT COUNT(*) FROM files WHERE path = 'code/b.dm'").fetchone()[0] == 0
    finally:
        conn.close()

    monkeypatch.undo()
    report = ensure_fresh(paths)
    assert report is not None
    conn = store.connect(paths.db_path)
    try:
        assert store.get_meta(conn, "needs_resolve") == "0"
        assert store.get_meta(conn, "embeddings_dirty") == "1"
        row = conn.execute(
            "SELECT callee_path, resolution FROM calls WHERE callee_raw = 'helper'"
        ).fetchone()
        assert tuple(row) == ("/proc/helper", "global")
    finally:
        conn.close()


def test_ensure_fresh_uses_live_prev_for_concurrently_inserted_new_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write(tmp_path, "code/a.dm", "/obj/base\n\tvar/x = 1\n")
    paths = RepoPaths.discover(tmp_path)
    run_index(paths, quiet=True)

    # Writer 1 indexes code/new.dm with version 1; writer 2's walk predated it.
    _write(tmp_path, "code/new.dm", "/obj/new_one\n\tvar/v = 1\n")
    run_index(paths, quiet=True)
    _write(tmp_path, "code/new.dm", "/obj/new_one\n\tvar/v = 2\n/obj/new_one/proc/added()\n\treturn\n")

    real_existing = indexer._existing_files
    monkeypatch.setattr(
        indexer,
        "_existing_files",
        lambda conn: {k: v for k, v in real_existing(conn).items() if k != "code/new.dm"},
    )

    report = ensure_fresh(paths)
    assert report is not None
    assert report.files_indexed == 1

    conn = store.connect(paths.db_path)
    try:
        file_rows = conn.execute("SELECT id FROM files WHERE path = 'code/new.dm'").fetchall()
        assert len(file_rows) == 1
        sym_paths = [
            r["path"]
            for r in conn.execute("SELECT path FROM symbols WHERE file_id = ?", (file_rows[0]["id"],))
        ]
        assert sym_paths.count("/obj/new_one") == 1
        assert sym_paths.count("/obj/new_one/var/v") == 1
        assert sym_paths.count("/obj/new_one/proc/added") == 1
    finally:
        conn.close()


# --- 4. Eval metrics & embed guards -------------------------------------------


def test_eval_strict_recall_at_k(conn: sqlite3.Connection) -> None:
    file_id = store.insert_file(conn, "code/test.dm", 10, "sha", 0.0)
    for name in ("target_a", "target_b"):
        sym = add_symbol(conn, file_id, "proc", f"/proc/{name}", name=name)
        store.insert_fts(conn, sym, f"/proc/{name}", name, f"{name}()", None, "shared keyword")
    conn.commit()

    q = eval_mod.Question(query="target", expect=["/proc/target_b"], mode="symbol")
    report_k1 = eval_mod.run_eval(conn, [q], k=1, semantic=False)
    assert report_k1.results[0].ranked == ["/proc/target_a"]
    assert report_k1.results[0].rank is None
    assert report_k1.recall_at_k == 0.0
    assert report_k1.mrr == 0.0
    assert report_k1.top1 == 0.0

    report_k2 = eval_mod.run_eval(conn, [q], k=2, semantic=False)
    assert report_k2.results[0].rank == 2
    assert report_k2.recall_at_k == 1.0
    assert report_k2.mrr == pytest.approx(0.5)


def test_embed_token_order_dirty_guard_and_model_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = (
        "/obj/bullet/proc/bullet_act()\n"
        "\treturn 1\n"
        "\n"
        "/obj/other/proc/unrelated()\n"
        "\treturn 2\n"
    )
    _write(tmp_path, "code/embed.dm", source)
    paths = RepoPaths.discover(tmp_path)
    run_index(paths, quiet=True)

    encode_calls = {"n": 0}

    def fake_encode(self, texts: list[str], batch_size: int = 256) -> np.ndarray:
        encode_calls["n"] += 1
        return np.tile(np.array([[1.0, 0.0]], dtype=np.float32), (len(texts), 1))

    monkeypatch.setattr(embed.Embedder, "encode", fake_encode)
    embed._CACHE.clear()

    conn = store.connect(paths.db_path)
    try:
        # Partial build (--limit) must NOT clear embeddings_dirty.
        store.set_meta(conn, "embeddings_dirty", "1")
        conn.commit()
        embed.build_embeddings(conn, model_name="old-model", limit=1, quiet=True)
        assert store.get_meta(conn, "embeddings_dirty") == "1"
        assert store.get_meta(conn, "embedding_model") == "old-model"

        # Full build with a new model removes old-model rows and clears dirty flag.
        written = embed.build_embeddings(conn, model_name="new-model", quiet=True)
        assert written >= 2
        assert store.get_meta(conn, "embeddings_dirty") == "0"
        assert store.get_meta(conn, "embedding_model") == "new-model"
        models = {r["model"] for r in conn.execute("SELECT model FROM embeddings")}
        assert models == {"new-model"}

        # Token order preserved: "bullet act" -> "bullet_act" is confident, skips semantic.
        encode_calls["n"] = 0
        hits = embed.hybrid_semantic_search(conn, "bullet act", limit=3)
        assert hits[0].path == "/obj/bullet/proc/bullet_act"
        assert encode_calls["n"] == 0

        # Dirty embeddings gate semantic_scores, hybrid_semantic_search, and CLI.
        store.set_meta(conn, "embeddings_dirty", "1")
        conn.commit()
        encode_calls["n"] = 0
        assert embed.semantic_scores(conn, "unrelated", model_name="new-model") == []
        res = embed.hybrid_semantic_search(conn, "how does something unrelated work", limit=3)
        assert res == [] or isinstance(res[0], query.SymbolHit)
        assert encode_calls["n"] == 0
    finally:
        conn.close()

    runner = CliRunner()
    cli_res = runner.invoke(app, ["-r", str(tmp_path), "search", "bullet", "--semantic"])
    assert cli_res.exit_code == 0, cli_res.output
    assert encode_calls["n"] == 0
