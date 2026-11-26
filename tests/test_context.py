from __future__ import annotations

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

    # Blocks pack against a reduced cap so extras have a reserved slice:
    # however tight the budget, the rendered bundle never exceeds it.
    source_only = sum(context.estimate_tokens(block.source) for block in roomy.blocks)
    tight = _enriched_bundle(tmp_path, budget=max(int(source_only), 64))
    assert tight.tokens <= tight.budget

    # And the extras never push past a bundle that is already at the cap.
    starved = _enriched_bundle(tmp_path, budget=max(int(source_only * 1.06), 64))
    assert starved.tokens <= starved.budget
