from __future__ import annotations

import re
from pathlib import Path

from oracle import context, store
from oracle.config import RepoPaths
from oracle.indexer import run_index

SOURCE = (
    "/obj/item/thing\n"
    "\tvar/name = \"thing\"\n"
    "\n"
    "/obj/item/thing/proc/explode(mob/user)\n"
    "\tvar/mob/living/target = user\n"
    "\ttarget.attack_self()\n"
    "\treturn\n"
    "\n"
    "/obj/item/thing/proc/explode_later()\n"
    "\treturn\n"
)


def _indexed(tmp_path: Path) -> tuple[RepoPaths, Path]:
    (tmp_path / "code").mkdir()
    (tmp_path / "code" / "thing.dm").write_text(SOURCE, encoding="utf-8")
    paths = RepoPaths.discover(tmp_path)
    run_index(paths, quiet=True)
    return paths, tmp_path


def _query_bundle(tmp_path: Path, budget: int) -> context.ContextBundle:
    paths, root = _indexed(tmp_path)
    conn = store.connect(paths.db_path)
    try:
        return context.build_query_context(conn, root, "explode", budget=budget)
    finally:
        conn.close()


def test_zero_budget_emits_no_blocks(tmp_path: Path) -> None:
    bundle = _query_bundle(tmp_path, 0)

    assert bundle.blocks == []
    assert bundle.tokens == 0
    assert bundle.dropped > 0
    # Rendering must still produce a valid header, not a stray code block.
    rendered = bundle.render()
    assert "0 symbols" in rendered
    assert "```" not in rendered


def test_tiny_budget_keeps_only_the_first_block(tmp_path: Path) -> None:
    bundle = _query_bundle(tmp_path, 1)

    assert len(bundle.blocks) == 1
    assert bundle.dropped > 0


def test_symbol_context_for_a_missing_path_is_empty(tmp_path: Path) -> None:
    paths, root = _indexed(tmp_path)
    conn = store.connect(paths.db_path)
    try:
        bundle = context.build_symbol_context(conn, root, "/nope/nope")
    finally:
        conn.close()

    assert bundle.blocks == []


def test_zero_seeds_emits_no_blocks(tmp_path: Path) -> None:
    paths, root = _indexed(tmp_path)
    conn = store.connect(paths.db_path)
    try:
        bundle = context.build_query_context(conn, root, "explode", seed_limit=0)
    finally:
        conn.close()

    assert bundle.blocks == []


def test_symbol_context_for_a_type_includes_its_own_fields(tmp_path: Path) -> None:
    paths, root = _indexed(tmp_path)
    conn = store.connect(paths.db_path)
    try:
        bundle = context.build_symbol_context(conn, root, "/obj/item/thing")
    finally:
        conn.close()

    assert "/obj/item/thing/var/name" in [block.symbol.path for block in bundle.blocks]


ENRICH_SOURCE = (
    "#define FORCE_MULTIPLIER 3\n"
    "#define UNRELATED_MACRO 7\n"
    "\n"
    "/obj/item/thing\n"
    "\tvar/force = 5\n"
    "\tvar/delay = 0\n"
    "\n"
    "/obj/item/thing/proc/base(mob/user)\n"
    "\treturn\n"
    "\n"
    "/obj/item/thing/sword/proc/base(mob/user)\n"
    "\tif(force && FORCE_MULTIPLIER)\n"
    "\t\t..()\n"
    "\treturn\n"
)


def _enriched_bundle(tmp_path: Path, budget: int = 24_000) -> context.ContextBundle:
    (tmp_path / "code").mkdir(exist_ok=True)
    (tmp_path / "code" / "enrich.dm").write_text(ENRICH_SOURCE, encoding="utf-8")
    paths = RepoPaths.discover(tmp_path)
    from oracle.indexer import run_index

    run_index(paths, quiet=True)
    conn = store.connect(paths.db_path)
    try:
        return context.build_symbol_context(
            conn, paths.root, "/obj/item/thing/sword/proc/base", budget=budget
        )
    finally:
        conn.close()


def test_packed_procs_gain_defines_vars_and_parent_impl(tmp_path: Path) -> None:
    bundle = _enriched_bundle(tmp_path)

    block = next(
        b for b in bundle.blocks if b.symbol.path == "/obj/item/thing/sword/proc/base"
    )
    extras = dict(block.extras)

    # Only macros the body actually references.
    defines = extras["Defines used here"]
    assert "#define FORCE_MULTIPLIER 3" in defines
    assert "UNRELATED_MACRO" not in defines

    # Only vars the body actually references — including the one inherited
    # from the parent type, not just the sword's own members.
    vars_text = extras["Vars of /obj/item/thing/sword used here"]
    assert "var/force = 5" in vars_text
    assert "var/delay" not in vars_text

    # Symbol-context packs callees, so the ..() parent is a block of its own.
    assert "/obj/item/thing/proc/base" in [b.symbol.path for b in bundle.blocks]

    # Rendering keeps the extras inside the block section.
    rendered = bundle.render()
    assert "**Defines used here**" in rendered
    assert "FORCE_MULTIPLIER" in rendered


def test_parent_implementation_is_an_extra_when_not_packed(tmp_path: Path) -> None:
    (tmp_path / "code").mkdir(exist_ok=True)
    (tmp_path / "code" / "enrich.dm").write_text(ENRICH_SOURCE, encoding="utf-8")
    paths = RepoPaths.discover(tmp_path)
    from oracle.indexer import run_index

    run_index(paths, quiet=True)
    conn = store.connect(paths.db_path)
    try:
        bundle = context.build_query_context(
            conn, paths.root, "sword", budget=24_000, seed_limit=2, expand=False
        )
    finally:
        conn.close()

    block = next(
        b for b in bundle.blocks if b.symbol.path == "/obj/item/thing/sword/proc/base"
    )
    title, text = next(
        (title, text)
        for title, text in block.extras
        if title.startswith("Parent implementation")
    )
    assert "/obj/item/thing/proc/base" in title
    assert "proc/base(mob/user)" in text


def test_extras_respect_the_token_budget(tmp_path: Path) -> None:
    roomy = _enriched_bundle(tmp_path, budget=100_000)
    assert any(block.extras for block in roomy.blocks)
    first = roomy.header_tokens + roomy.blocks[0].tokens

    # The count covers what render() emits, not only the source spans: for
    # every budget the first block fits, the rendered bundle stays within it,
    # extras included.
    for budget in range(first, roomy.tokens + 40, 7):
        bundle = _enriched_bundle(tmp_path, budget=budget)
        assert bundle.tokens <= budget, budget
        assert context.estimate_tokens(bundle.render()) <= bundle.tokens, budget


def test_bundle_count_matches_the_rendered_text(tmp_path: Path) -> None:
    bundle = _enriched_bundle(tmp_path, budget=100_000)
    rendered = bundle.render()

    estimate = context.estimate_tokens(rendered)
    assert estimate <= bundle.tokens
    # Rounding each piece up overcounts by at most a token or two a block.
    assert bundle.tokens - estimate <= 2 * len(bundle.blocks) + 4


def test_rendered_overhead_is_counted_against_the_budget(tmp_path: Path) -> None:
    # Before the fix, packing counted only source spans: a bundle with many
    # small blocks rendered at well over its budget.
    paths, root = _indexed(tmp_path)
    conn = store.connect(paths.db_path)
    try:
        for budget in (40, 60, 80, 120, 200):
            bundle = context.build_query_context(conn, root, "explode", budget=budget)
            if len(bundle.blocks) > 1:
                assert context.estimate_tokens(bundle.render()) <= budget, budget
    finally:
        conn.close()


def test_chars_per_token_can_be_overridden(monkeypatch) -> None:
    text = "x" * 300
    assert context.estimate_tokens(text) == 100

    monkeypatch.setenv("ORACLE_CHARS_PER_TOKEN", "2.5")
    assert context.estimate_tokens(text) == 120

    # Junk and out-of-range values fall back to the default.
    for bad in ("abc", "0", "-3", "100", "nan"):
        monkeypatch.setenv("ORACLE_CHARS_PER_TOKEN", bad)
        assert context.estimate_tokens(text) == 100, bad


def test_an_oversized_first_block_is_cut_to_the_budget(tmp_path: Path) -> None:
    body = "".join(f"\tvar/v{i} = {i}\n" for i in range(400))
    (tmp_path / "code").mkdir()
    (tmp_path / "code" / "big.dm").write_text(
        "/obj/big/proc/huge()\n" + body + "\treturn\n", encoding="utf-8"
    )
    paths = RepoPaths.discover(tmp_path)
    run_index(paths, quiet=True)
    conn = store.connect(paths.db_path)
    try:
        bundle = context.build_symbol_context(conn, paths.root, "/obj/big/proc/huge", budget=300)
    finally:
        conn.close()

    assert len(bundle.blocks) == 1
    source = bundle.blocks[0].source
    assert source.startswith("/obj/big/proc/huge()")
    assert "more lines cut to fit the token budget" in source
    assert bundle.tokens <= 300
    assert context.estimate_tokens(bundle.render()) <= 300
    # It keeps as much as fits, not just the first line.
    assert source.count("\n") > 20


def test_each_block_states_its_facts_once(tmp_path: Path) -> None:
    bundle = _query_bundle(tmp_path, 24_000)
    rendered = bundle.render()
    first = bundle.blocks[0]

    # Location once (in the heading), no separate signature fence: the
    # signature is the source's own first line.
    assert rendered.count(first.symbol.location) == 1
    assert f"## 1. {first.symbol.path} · `{first.symbol.location}`" in rendered
    assert rendered.count("```dm\n") == len(bundle.blocks) + sum(
        len(block.extras) for block in bundle.blocks
    )


def test_neighbours_point_at_their_block_by_number(tmp_path: Path) -> None:
    bundle = _enriched_bundle(tmp_path)
    neighbours = [block for block in bundle.blocks if block.reason != "target"]
    assert any(block.reason == "callee of #1" for block in neighbours)
    assert all(
        re.fullmatch(r"(callee|caller) of #1|field of /[\w/]+", block.reason)
        for block in neighbours
    ), [block.reason for block in neighbours]


BASE_SOURCE = (
    "/turf\n"
    "\tvar/broken = FALSE\n"
    "\n"
    "/turf/proc/break_tile()\n"
    "\tbroken = TRUE\n"
    "\n"
    "/turf/open/floor/light/break_tile()\n"
    "\t// Shatter the glass panel and kill the bulb.\n"
    "\tbroken = TRUE\n"
    "\tset_light(0)\n"
    "\n"
    "/turf/proc/set_light(level)\n"
    "\treturn level\n"
)

CARPET_OVERRIDE = (
    "\n"
    "/turf/open/floor/carpet/break_tile()\n"
    "\t// Shatter the carpet into scraps.\n"
    "\tbroken = TRUE\n"
    "\ticon_state = \"carpet-broken\"\n"
)


def _base_bundles(
    tmp_path: Path, budgets: list[int], overrides: int = 2, **kwargs
) -> list[context.ContextBundle]:
    # The query matches the overrides' comments, not the base: only the
    # overrides are search hits.
    source = BASE_SOURCE + (CARPET_OVERRIDE if overrides == 2 else "")
    (tmp_path / "code").mkdir(exist_ok=True)
    (tmp_path / "code" / "floor.dm").write_text(source, encoding="utf-8")
    paths = RepoPaths.discover(tmp_path)
    run_index(paths, quiet=True)
    conn = store.connect(paths.db_path)
    try:
        return [
            context.build_query_context(conn, paths.root, "shatter", budget=budget, **kwargs)
            for budget in budgets
        ]
    finally:
        conn.close()


def test_a_proc_two_seeds_override_brings_its_base(tmp_path: Path) -> None:
    (bundle,) = _base_bundles(tmp_path, [24_000])
    reasons = [(block.symbol.path, block.reason) for block in bundle.blocks]

    seeds = [path for path, reason in reasons if reason == "search hit"]
    assert sorted(seeds) == [
        "/turf/open/floor/carpet/proc/break_tile",
        "/turf/open/floor/light/proc/break_tile",
    ]
    # Right after the seeds, ahead of their callees, naming both overrides.
    assert reasons[2] == ("/turf/proc/break_tile", "base of #1, #2")
    assert "/turf/proc/set_light" in [path for path, _ in reasons[3:]]


def test_one_override_does_not_bring_its_base(tmp_path: Path) -> None:
    (bundle,) = _base_bundles(tmp_path, [24_000], overrides=1)
    packed = [block.symbol.path for block in bundle.blocks]

    assert "/turf/open/floor/light/proc/break_tile" in packed
    assert "/turf/proc/break_tile" not in packed


def test_a_framework_hook_base_is_not_packed(tmp_path: Path, monkeypatch) -> None:
    # break_tile has three definitions here; a cap below that makes it a hook.
    monkeypatch.setattr(context, "BASE_MAX_DEFINITIONS", 2)
    (bundle,) = _base_bundles(tmp_path, [24_000])

    assert "/turf/proc/break_tile" not in [block.symbol.path for block in bundle.blocks]


def test_no_expand_packs_no_base(tmp_path: Path) -> None:
    (bundle,) = _base_bundles(tmp_path, [24_000], expand=False)

    assert all(block.reason == "search hit" for block in bundle.blocks)


def test_base_blocks_respect_the_token_budget(tmp_path: Path) -> None:
    (roomy,) = _base_bundles(tmp_path, [100_000])
    assert any(block.reason.startswith("base of") for block in roomy.blocks)
    first = roomy.header_tokens + roomy.blocks[0].tokens

    budgets = list(range(first, roomy.tokens + 40, 5))
    for budget, bundle in zip(budgets, _base_bundles(tmp_path, budgets)):
        assert context.estimate_tokens(bundle.render()) <= bundle.tokens <= budget, budget
