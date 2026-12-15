"""A changed var line seeds only the procs that read that var, and no list is cut silently."""

from __future__ import annotations

import json
from pathlib import Path

from typer.testing import CliRunner

from oracle import ci, store
from oracle.cli import app
from oracle.config import RepoPaths
from oracle.indexer import run_index

SOURCE = (
    "/obj/item\n"                               # 1
    "\tvar/force = 1\n"                         # 2
    "\tvar/cooldown = 5\n"                      # 3
    "\n"                                        # 4
    "/obj/item/proc/attack(mob/M)\n"            # 5
    "\treturn M.take_damage(src.force)\n"       # 6
    "\n"                                        # 7
    "/obj/item/proc/describe()\n"               # 8
    "\treturn \"an item\"\n"                    # 9
    "\n"                                        # 10
    "/obj/item/proc/wait()\n"                   # 11
    "\treturn cooldown_time\n"                  # 12
    "\n"                                        # 13
    "/obj/item/hammer\n"                        # 14
    "\tforce = 20\n"                            # 15
    "\tvar/heft = 2\n"                          # 16
    "\n"                                        # 17
    "/obj/item/proc/lift()\n"                   # 18
    "\treturn heft\n"                           # 19
    "\n"                                        # 20
    "/mob/proc/take_damage(amount)\n"           # 21
    "\treturn amount\n"                         # 22
    "\n"                                        # 23
    "/mob/proc/swing(obj/item/I)\n"             # 24
    "\treturn I.attack(src)\n"                  # 25
    "\n"                                        # 26
    "/mob/proc/look(obj/item/I)\n"              # 27
    "\treturn I.describe()\n"                   # 28
    "\n"                                        # 29
    "/mob/proc/idle(obj/item/I)\n"              # 30
    "\treturn I.wait()\n"                       # 31
    "\n"                                        # 32
    "/mob/proc/carry(obj/item/I)\n"             # 33
    "\treturn I.lift()\n"                       # 34
)


def _setup(tmp_path: Path, source: str = SOURCE):
    (tmp_path / "a.dm").write_text(source, encoding="utf-8")
    paths = RepoPaths.discover(tmp_path)
    run_index(paths, quiet=True)
    return store.connect(paths.db_path)


def _diffs(line: int, text: str):
    return ci.parse_unified_diff(
        "diff --git a/a.dm b/a.dm\n--- a/a.dm\n+++ b/a.dm\n"
        f"@@ -{line} +{line} @@\n-{text}\n+{text} // changed\n"
    )


def _affected(conn, diffs) -> set[str]:
    hits = ci.changed_symbols(conn, diffs)
    return set(
        ci.expand(conn, hits, max_depth=3, var_changed_types=ci.type_var_names(conn, diffs))
    )


def test_a_var_change_seeds_only_the_procs_that_read_it(tmp_path: Path) -> None:
    conn = _setup(tmp_path)
    try:
        affected = _affected(conn, _diffs(2, "\tvar/force = 1"))
        assert "/mob/proc/swing" in affected  # calls attack(), which reads force
        assert "/mob/proc/look" not in affected  # describe() never mentions force
        assert "/mob/proc/idle" not in affected
    finally:
        conn.close()


def test_var_names_are_matched_as_whole_words(tmp_path: Path) -> None:
    conn = _setup(tmp_path)
    try:
        # wait() says `cooldown_time`, which is not the `cooldown` var.
        assert "/mob/proc/idle" not in _affected(conn, _diffs(3, "\tvar/cooldown = 5"))
        assert ci.var_seed_procs(conn, "/obj/item", {"cooldown"}) == []
    finally:
        conn.close()


def test_an_override_reaches_the_ancestor_procs_that_read_it(tmp_path: Path) -> None:
    conn = _setup(tmp_path)
    try:
        # `force = 20` on the hammer changes what /obj/item/proc/attack does on a hammer.
        affected = _affected(conn, _diffs(15, "\tforce = 20"))
        assert "/mob/proc/swing" in affected
        assert "/mob/proc/look" not in affected
    finally:
        conn.close()


def test_a_fresh_var_does_not_reach_ancestor_procs(tmp_path: Path) -> None:
    conn = _setup(tmp_path)
    try:
        # `heft` is declared on the hammer; /obj/item/proc/lift cannot read the
        # hammer's default off a plain item, so it is not a seed.
        assert "/obj/item/proc/lift" not in ci.var_seed_procs(conn, "/obj/item/hammer", {"heft"})
    finally:
        conn.close()


def test_unknown_var_names_fall_back_to_every_member(tmp_path: Path) -> None:
    conn = _setup(tmp_path)
    try:
        diffs = _diffs(2, "\tvar/force = 1")
        hits = ci.changed_symbols(conn, diffs)
        affected = set(ci.expand(conn, hits, max_depth=3, var_changed_types={"/obj/item"}))
        assert {"/mob/proc/swing", "/mob/proc/look", "/mob/proc/idle"} <= affected
    finally:
        conn.close()


FAN_OUT = (
    "/proc/core()\n"
    "\treturn 1\n"
    + "".join(f"\n/proc/user_{i}()\n\treturn core()\n" for i in range(6))
    + "".join(
        f"\n/datum/unit_test/case_{i}/proc/Run()\n\treturn user_{i}()\n" for i in range(4)
    )
)


def test_a_cut_affected_list_reports_its_total(tmp_path: Path) -> None:
    conn = _setup(tmp_path, FAN_OUT)
    try:
        diffs = _diffs(2, "\treturn 1")
        report = ci.analyze_diff(conn, tmp_path, diffs, limit=2, test_limit=1)
        data = report.to_dict()
        assert len(data["affected"]) == 2
        assert data["truncated"] is True
        assert data["limits"]["affected"] == {
            "truncated": True,
            "shown": 2,
            "total": 6,
            "total_exact": True,
            "limit": 2,
        }
        assert data["limits"]["tests"]["truncated"] is True
        assert data["limits"]["tests"]["total"] == 4
        assert len(data["tests"]) == 1
        assert any("showing 2 of 6" in note for note in data["notes"])
        # The shown part is the first in report order, not an arbitrary subset.
        assert [item["path"] for item in data["affected"]] == ["/proc/user_0", "/proc/user_1"]
    finally:
        conn.close()


def test_an_uncut_report_says_it_is_whole(tmp_path: Path) -> None:
    conn = _setup(tmp_path, FAN_OUT)
    try:
        data = ci.analyze_diff(conn, tmp_path, _diffs(2, "\treturn 1")).to_dict()
        assert data["truncated"] is False
        assert data["limits"]["affected"]["total"] == 6
        assert not data["notes"]
    finally:
        conn.close()


def test_removed_symbol_call_sites_report_their_total(tmp_path: Path) -> None:
    callers = "".join(f"\n/proc/user_{i}()\n\treturn gone()\n" for i in range(25))
    conn = _setup(tmp_path, callers.lstrip("\n"))
    try:
        diffs = ci.parse_unified_diff(
            "diff --git a/old.dm b/old.dm\ndeleted file mode 100644\n"
            "--- a/old.dm\n+++ /dev/null\n@@ -1,2 +0,0 @@\n-/proc/gone()\n-\treturn 1\n"
        )
        data = ci.analyze_diff(conn, tmp_path, diffs).to_dict()
        (removed,) = data["removed"]
        assert len(removed["callers"]) == 20
        assert removed["callers_total"] == 25
        assert removed["callers_truncated"] is True
        assert any("showing 20 of 25 call sites" in note for note in data["notes"])
    finally:
        conn.close()


runner = CliRunner()


def test_cli_shows_the_cut_and_gates_on_the_total(tmp_path: Path) -> None:
    _setup(tmp_path, FAN_OUT).close()
    patch = tmp_path / "change.patch"
    patch.write_text(
        "diff --git a/a.dm b/a.dm\n--- a/a.dm\n+++ b/a.dm\n"
        "@@ -2 +2 @@\n-\treturn 1\n+\treturn 2\n",
        encoding="utf-8",
    )
    # The diff describes a different new side than the working tree; that only
    # adds a stale warning, which is not what this test is about.
    args = ["-r", str(tmp_path), "ci", "--diff", str(patch), "--limit", "0"]

    result = runner.invoke(app, args)
    assert result.exit_code == 0, result.output
    assert "0 of 6" in result.output

    result = runner.invoke(app, [*args, "--json", "--fail-on-affected"])
    assert result.exit_code == 1
    payload = json.loads(result.stdout)
    assert payload["affected"] == []
    assert payload["limits"]["affected"]["total"] == 6
