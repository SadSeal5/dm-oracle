"""`oracle ci` finds the tests that reach a change directly, and var reads through typed references."""

from __future__ import annotations

from pathlib import Path

from oracle import ci, store
from oracle.config import RepoPaths
from oracle.indexer import run_index

SOURCE = """\
/obj/item
\tvar/force = 1
\tvar/sharp = 0

/obj/item/proc/attack(mob/M)
\treturn M.take_damage(force)

/obj/item/proc/attack_self()
\treturn 0

/obj/item/sword
\tsharp = 1

/obj/item/sword/proc/attack_self()
\treturn 1

/obj/item/sword/proc/Initialize()
\treturn 1

/obj/item/shield

/obj/item/wig
\tvar/hairstyle = "Bald"

/mob/proc/take_damage(amount)
\treturn amount

/mob/living/carbon/human
\tvar/hairstyle = "Bald"
\tvar/obj/item/held

/proc/strike(obj/item/I, mob/M)
\treturn I.attack(M)

/proc/haircut(mob/living/carbon/human/H)
\treturn H.hairstyle == "Bald"

/proc/barber_shop(mob/living/carbon/human/H)
\treturn haircut(H)

/proc/set_hair(mob/living/carbon/human/H)
\tH.hairstyle = "Long"

/proc/loose_hair(mob/M)
\treturn M:hairstyle

/proc/wig_hair(obj/item/wig/W)
\treturn W.hairstyle

/proc/narrowed_hair(mob/M)
\tif(istype(M, /mob/living/carbon/human))
\t\treturn M.hairstyle

/proc/held_force(mob/living/carbon/human/H)
\treturn H.held.force

/proc/sword_edge(obj/item/sword/S)
\treturn S.sharp

/proc/item_edge(obj/item/I)
\treturn I.sharp

/datum/unit_test/proc/allocate(type)
\treturn new type()

/datum/unit_test/direct/proc/Run()
\tvar/obj/item/I = allocate(/obj/item)
\tvar/mob/M = allocate(/mob)
\tI.attack(M)

/datum/unit_test/indirect/proc/Run()
\tvar/obj/item/I = allocate(/obj/item)
\tvar/mob/M = allocate(/mob)
\tstrike(I, M)

/datum/unit_test/base_call/proc/Run()
\tvar/obj/item/I = allocate(/obj/item/sword)
\tI.attack_self()

/datum/unit_test/shield_call/proc/Run()
\tvar/obj/item/shield/S = allocate(/obj/item/shield)
\tS.attack_self()

/datum/unit_test/creates_sword/proc/Run()
\tvar/obj/item/thing = allocate(/obj/item/sword)
\treturn thing

/datum/unit_test/checks_sword/proc/Run(obj/O)
\treturn istype(O, /obj/item/sword)

/datum/unit_test/barber/proc/Run()
\tvar/mob/living/carbon/human/H = allocate(/mob/living/carbon/human)
\treturn H.hairstyle

/datum/unit_test/salon/proc/Run()
\tvar/mob/living/carbon/human/H = allocate(/mob/living/carbon/human)
\treturn haircut(H)
"""


def _setup(tmp_path: Path):
    (tmp_path / "a.dm").write_text(SOURCE, encoding="utf-8")
    paths = RepoPaths.discover(tmp_path)
    run_index(paths, quiet=True)
    return paths, store.connect(paths.db_path)


def _line(text: str, after: str | None = None) -> int:
    lines = SOURCE.splitlines()
    start = lines.index(after) if after else 0
    return start + lines[start:].index(text) + 1


def _diffs(text: str, after: str | None = None):
    line = _line(text, after)
    return ci.parse_unified_diff(
        "diff --git a/a.dm b/a.dm\n--- a/a.dm\n+++ b/a.dm\n"
        f"@@ -{line} +{line} @@\n-{text}\n+{text} // changed\n"
    )


def _report(tmp_path: Path, text: str, after: str | None = None) -> ci.CIReport:
    paths, conn = _setup(tmp_path)
    try:
        return ci.analyze_diff(conn, paths.root, _diffs(text, after), test_limit=50)
    finally:
        conn.close()


def _tests(report: ci.CIReport) -> dict[str, str]:
    return {item.path: item.reason for item in report.tests}


def test_a_test_that_calls_the_changed_proc_is_suggested(tmp_path: Path) -> None:
    report = _report(tmp_path, "\treturn M.take_damage(force)")
    tests = _tests(report)
    assert tests["/datum/unit_test/direct"] == "calls changed /obj/item/proc/attack"
    assert "/datum/unit_test/indirect" in tests
    # The direct caller ranks first.
    assert report.tests[0].path == "/datum/unit_test/direct"


def test_a_test_calling_the_base_of_a_changed_override_is_suggested(tmp_path: Path) -> None:
    tests = _tests(_report(tmp_path, "\treturn 1", after="/obj/item/sword/proc/attack_self()"))
    assert "/datum/unit_test/base_call" in tests
    assert "via /obj/item/proc/attack_self" in tests["/datum/unit_test/base_call"]
    # A shield-typed receiver can never hold a sword.
    assert "/datum/unit_test/shield_call" not in tests


def test_a_test_that_creates_the_type_runs_its_changed_initialize(tmp_path: Path) -> None:
    tests = _tests(_report(tmp_path, "\treturn 1", after="/obj/item/sword/proc/Initialize()"))
    assert "/datum/unit_test/creates_sword" in tests
    assert "/datum/unit_test/base_call" in tests  # allocates a sword too
    # A type path in a type check is not a creation.
    assert "/datum/unit_test/checks_sword" not in tests
    assert "/datum/unit_test/shield_call" not in tests


def test_a_var_read_through_a_typed_reference_is_a_seed(tmp_path: Path) -> None:
    paths, conn = _setup(tmp_path)
    try:
        seeds = set(
            ci.var_seed_procs(
                conn, "/mob/living/carbon/human", {"hairstyle"}, ci._LazyResolver(conn)
            )
        )
        assert "/proc/haircut" in seeds  # typed argument
        assert "/proc/narrowed_hair" in seeds  # istype narrowing
        assert "/datum/unit_test/barber/proc/Run" in seeds  # typed local
        assert "/proc/set_hair" not in seeds  # a write does not see the default
        assert "/proc/loose_hair" not in seeds  # `:` cannot be typed
        assert "/proc/wig_hair" not in seeds  # another type's var of the same name
        # Without a resolver only `src` readers count, as before.
        assert ci.var_seed_procs(conn, "/mob/living/carbon/human", {"hairstyle"}) == []
    finally:
        conn.close()


def test_a_typed_var_read_reaches_its_callers_and_tests(tmp_path: Path) -> None:
    report = _report(tmp_path, '\tvar/hairstyle = "Bald"', after="/mob/living/carbon/human")
    affected = {entry.symbol.path for entry in report.affected.values() if entry.symbol}
    assert "/proc/barber_shop" in affected
    assert "/proc/wig_hair" not in affected
    tests = _tests(report)
    assert tests["/datum/unit_test/barber"] == "reads a changed var"
    assert tests["/datum/unit_test/salon"] == "calls /proc/haircut, which reads a changed var"


def test_a_var_chain_and_an_override_on_the_way_down(tmp_path: Path) -> None:
    paths, conn = _setup(tmp_path)
    try:
        resolver = ci._LazyResolver(conn)
        assert "/proc/held_force" in ci.var_seed_procs(conn, "/obj/item", {"force"}, resolver)
        sharp = set(ci.var_seed_procs(conn, "/obj/item", {"sharp"}, resolver))
        assert "/proc/item_edge" in sharp
        # The sword sets `sharp` itself, so a sword never sees the item default.
        assert "/proc/sword_edge" not in sharp
    finally:
        conn.close()
