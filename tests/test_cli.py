"""The command line: output, JSON, exit codes and errors a user sees."""

from __future__ import annotations

import json
from pathlib import Path

from typer.testing import CliRunner

from helpers import build_index, git, write
from oracle.cli import app
from oracle.indexer import run_index

# DM source is full of bracketed type paths; Rich would read `[/obj/item]` as a
# closing markup tag and crash while printing a context bundle.
SOURCE = (
    "/obj/item/thing\n"
    "\tvar/name = \"[/obj/item]\"\n"
    "\n"
    "/// Explodes, see [/obj/item] for details.\n"
    "/obj/item/thing/proc/explode(mob/user)\n"
    "\tvar/mob/living/target = user\n"
    "\treturn target\n"
)

runner = CliRunner()


def _repo(tmp_path: Path) -> Path:
    build_index(tmp_path, {"code/thing.dm": SOURCE})
    return tmp_path


def test_context_prints_bracketed_source(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    result = runner.invoke(app, ["-r", str(repo), "context", "explode"])

    assert result.exit_code == 0, result.output
    assert "/obj/item/thing/proc/explode" in result.output


def test_symbol_context_prints_bracketed_source(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    result = runner.invoke(
        app, ["-r", str(repo), "symbol-context", "/obj/item/thing/proc/explode"]
    )

    assert result.exit_code == 0, result.output


def test_context_zero_budget_does_not_emit_source(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    result = runner.invoke(
        app, ["-r", str(repo), "context", "explode", "--budget", "0"]
    )

    assert result.exit_code == 0, result.output
    assert "```dm" not in result.output


def test_missing_symbol_exits_nonzero(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    result = runner.invoke(app, ["-r", str(repo), "show", "/nope"])

    assert result.exit_code == 1
    assert "not found" in result.output


def test_unwritable_output_path_is_reported(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    blocker = tmp_path / "blocker"
    blocker.write_text("not a directory", encoding="utf-8")
    result = runner.invoke(
        app, ["-r", str(repo), "context", "explode", "-o", str(blocker / "bundle.md")]
    )

    assert result.exit_code == 2
    assert "cannot write" in result.output


def test_search_snippet_with_brackets_is_escaped(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    result = runner.invoke(app, ["-r", str(repo), "search", "name"])

    assert result.exit_code == 0, result.output
    # The snippet comes from source; Rich must not swallow `[/obj/item]`.
    assert "[/obj/item]" in result.output


def test_show_doc_with_brackets_is_escaped(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    result = runner.invoke(
        app, ["-r", str(repo), "show", "/obj/item/thing/proc/explode"]
    )

    assert result.exit_code == 0, result.output
    assert "[/obj/item]" in result.output


def test_db_path_that_is_a_directory_is_reported(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    result = runner.invoke(app, ["-r", str(repo), "--db", str(tmp_path), "stats"])

    assert result.exit_code == 2
    assert "directory" in result.output

CALLER_SOURCE = (
    "/obj/item\n"
    "\tvar/name = \"thing\"\n"
    "\n"
    "/obj/item/proc/caller()\n"
    "\tgone_proc()\n"
    "\treturn\n"
)

GONE_SOURCE = (
    "/obj/item/proc/gone_proc(mob/user)\n"
    "\tvar/mob/living/target = user\n"
    "\ttarget.attack_self()\n"
    "\treturn\n"
)

DELETION_PATCH = """\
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


def _deleted_file_repo(tmp_path: Path) -> Path:
    """Index a repo, delete one file, re-index, and return the deletion patch."""
    (tmp_path / "code").mkdir()
    (tmp_path / "code" / "keep.dm").write_text(CALLER_SOURCE, encoding="utf-8")
    gone = tmp_path / "code" / "gone.dm"
    gone.write_text(GONE_SOURCE, encoding="utf-8")
    paths = build_index(tmp_path)

    # The index always describes the new side of the diff.
    gone.unlink()
    run_index(paths, quiet=True)

    patch = tmp_path / "delete.patch"
    patch.write_text(DELETION_PATCH, encoding="utf-8")
    return patch


def test_ci_reports_the_callers_of_a_deleted_file(tmp_path: Path) -> None:
    patch = _deleted_file_repo(tmp_path)
    result = runner.invoke(app, ["-r", str(tmp_path), "ci", "--diff", str(patch)])

    assert result.exit_code == 0, result.output
    assert "/obj/item/proc/gone_proc" in result.output
    # The caller is the point: its target no longer exists.
    assert "/obj/item/proc/caller" in result.output


def test_ci_depth_zero_does_not_expand_deleted_file_callers(tmp_path: Path) -> None:
    patch = _deleted_file_repo(tmp_path)
    result = runner.invoke(
        app, ["-r", str(tmp_path), "ci", "--diff", str(patch), "--depth", "0"]
    )

    assert result.exit_code == 0, result.output
    # The removed symbol is still reported, but --depth 0 means no expansion.
    assert "/obj/item/proc/gone_proc" in result.output
    assert "/obj/item/proc/caller" not in result.output


def test_find_rejects_an_unknown_kind(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    result = runner.invoke(app, ["-r", str(repo), "find", "thing", "--kind", "procs"])

    assert result.exit_code == 2
    assert "proc, type, var, verb" in result.output


SURVIVING_SOURCE = (
    "/obj/item\n"
    "\tvar/name = \"thing\"\n"
    "\n"
    "/obj/item/proc/gone_proc()\n"
    "\treturn\n"
    "\n"
    "/obj/item/proc/caller()\n"
    "\tgone_proc()\n"
    "\treturn\n"
)

SURVIVING_AFTER = (
    "/obj/item\n"
    "\tvar/name = \"thing\"\n"
    "\n"
    "/obj/item/proc/caller()\n"
    "\treturn\n"
)


def test_ci_base_rev_finds_a_proc_removed_from_a_surviving_file(
    tmp_path: Path,
) -> None:
    (tmp_path / "code").mkdir()
    thing = tmp_path / "code" / "thing.dm"
    thing.write_text(SURVIVING_SOURCE, encoding="utf-8")
    git(tmp_path, "init", "-q")
    git(tmp_path, "add", ".")
    git(
        tmp_path,
        "-c",
        "user.name=oracle",
        "-c",
        "user.email=oracle@example.invalid",
        "commit",
        "-q",
        "-m",
        "initial",
    )

    # The index always describes the new side of the diff, so gone_proc is
    # already absent from it.
    thing.write_text(SURVIVING_AFTER, encoding="utf-8")
    build_index(tmp_path)

    result = runner.invoke(app, ["-r", str(tmp_path), "ci", "--base-rev", "HEAD"])

    assert result.exit_code == 0, result.output
    assert "/obj/item/proc/gone_proc" in result.output
    # The caller is the point: its target no longer exists.
    assert "/obj/item/proc/caller" in result.output


def test_ci_json_stays_parseable_when_the_index_is_stale(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    # Change the file without re-indexing: the index is now stale.
    (repo / "code" / "thing.dm").write_text(SOURCE + "\n// edited\n", encoding="utf-8")
    patch = tmp_path / "change.patch"
    patch.write_text(
        "diff --git a/code/thing.dm b/code/thing.dm\n"
        "--- a/code/thing.dm\n"
        "+++ b/code/thing.dm\n"
        "@@ -1,1 +1,1 @@\n"
        "-/obj/item/thing\n"
        "+/obj/item/thing\n",
        encoding="utf-8",
    )
    result = runner.invoke(
        app, ["-r", str(repo), "ci", "--diff", str(patch), "--json"]
    )

    assert result.exit_code == 0, result.output
    # The warning must not be mixed into the JSON stream.
    payload = json.loads(result.stdout)
    assert payload["stale_files"] == ["code/thing.dm"]
    assert "index is stale" in result.stderr


def test_ci_json_is_emitted_for_an_empty_diff(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    patch = tmp_path / "notes.patch"
    patch.write_text(
        "diff --git a/notes.md b/notes.md\n"
        "--- a/notes.md\n"
        "+++ b/notes.md\n"
        "@@ -1 +1 @@\n"
        "-a\n"
        "+b\n",
        encoding="utf-8",
    )
    result = runner.invoke(
        app, ["-r", str(repo), "ci", "--diff", str(patch), "--json"]
    )

    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert payload["files"] == []
    assert payload["stale_files"] == []


def test_ci_base_rev_is_optional(tmp_path: Path) -> None:
    (tmp_path / "code").mkdir()
    thing = tmp_path / "code" / "thing.dm"
    thing.write_text(SURVIVING_SOURCE, encoding="utf-8")
    git(tmp_path, "init", "-q")
    git(tmp_path, "add", ".")
    git(
        tmp_path,
        "-c",
        "user.name=oracle",
        "-c",
        "user.email=oracle@example.invalid",
        "commit",
        "-q",
        "-m",
        "initial",
    )
    thing.write_text(SURVIVING_AFTER, encoding="utf-8")
    build_index(tmp_path)

    # Without --base-rev the removed proc is not known as a symbol, so its call
    # sites are not looked up. Its header line is listed as an unmapped change.
    result = runner.invoke(app, ["-r", str(tmp_path), "ci"])

    assert result.exit_code == 0, result.output
    assert "removed symbols" not in result.output
    assert "unmapped changes" in result.output


def test_ci_unknown_base_rev_is_reported(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    patch = tmp_path / "change.patch"
    patch.write_text(DELETION_PATCH, encoding="utf-8")
    result = runner.invoke(
        app, ["-r", str(repo), "ci", "--diff", str(patch), "--base-rev", "nope"]
    )

    assert result.exit_code == 2
    assert "unknown git revision" in result.output


def test_cli_stats_and_overrides_json(tmp_path: Path) -> None:
    build_index(tmp_path, {"code/a.dm": "/obj/item/proc/base()\n\treturn\n"})

    # stats --json
    res_stats = runner.invoke(app, ["-r", str(tmp_path), "stats", "--json"])
    assert res_stats.exit_code == 0, res_stats.output
    stats_payload = json.loads(res_stats.stdout)
    assert stats_payload["files"] == 1
    assert "by_kind" in stats_payload

    # overrides --json: missing -> exit 2 + JSON; empty -> exit 0 + []
    res_ov_missing = runner.invoke(app, ["-r", str(tmp_path), "overrides", "/nope/proc/x", "--json"])
    assert res_ov_missing.exit_code == 2
    assert json.loads(res_ov_missing.stdout) == {"error": "not found: /nope/proc/x"}

    res_ov_empty = runner.invoke(app, ["-r", str(tmp_path), "overrides", "/obj/item/proc/base", "--json"])
    assert res_ov_empty.exit_code == 0, res_ov_empty.output
    assert json.loads(res_ov_empty.stdout) == []


def test_cli_ci_no_synthetic_excludes_signal_edges(tmp_path: Path) -> None:
    write(
        tmp_path,
        "code/sig.dm",
        "#define COMSIG_PING \"ping\"\n"
        "/datum/proc/target()\n\treturn\n"
        "/datum/proc/direct_caller()\n\ttarget()\n"
        "/datum/proc/signal_emitter()\n\tRegisterSignal(src, COMSIG_PING, PROC_REF(target))\n"
        "\tSEND_SIGNAL(src, COMSIG_PING)\n",
    )
    build_index(tmp_path)
    patch = tmp_path / "change.patch"
    patch.write_text(
        "diff --git a/code/sig.dm b/code/sig.dm\n"
        "--- a/code/sig.dm\n"
        "+++ b/code/sig.dm\n"
        "@@ -2,1 +2,1 @@\n"
        "-/datum/proc/target()\n+/datum/proc/target()\n",
        encoding="utf-8",
    )

    res_with = runner.invoke(app, ["-r", str(tmp_path), "ci", "--diff", str(patch), "--json"])
    assert res_with.exit_code == 0, res_with.output
    affected_with = {item["path"] for item in json.loads(res_with.stdout)["affected"]}
    assert affected_with == {"/datum/proc/direct_caller", "/datum/proc/signal_emitter"}

    # Wait: signal_emitter has BOTH a `signal` registration (synthetic=0) and
    # SEND_SIGNAL (synthetic=1). Test a pure synthetic emitter!
    write(
        tmp_path,
        "code/sig.dm",
        "#define COMSIG_PING \"ping\"\n"
        "/datum/proc/target()\n\treturn\n"
        "/datum/proc/direct_caller()\n\ttarget()\n"
        "/datum/proc/registrar()\n\tRegisterSignal(src, COMSIG_PING, PROC_REF(target))\n"
        "/datum/proc/pure_emitter()\n\tSEND_SIGNAL(src, COMSIG_PING)\n",
    )
    build_index(tmp_path)

    res_syn = runner.invoke(app, ["-r", str(tmp_path), "ci", "--diff", str(patch), "--json"])
    affected_syn = {item["path"] for item in json.loads(res_syn.stdout)["affected"]}
    assert "/datum/proc/pure_emitter" in affected_syn

    res_nosyn = runner.invoke(
        app, ["-r", str(tmp_path), "ci", "--diff", str(patch), "--no-synthetic", "--json"]
    )
    assert res_nosyn.exit_code == 0, res_nosyn.output
    affected_nosyn = {item["path"] for item in json.loads(res_nosyn.stdout)["affected"]}
    assert "/datum/proc/direct_caller" in affected_nosyn
    assert "/datum/proc/pure_emitter" not in affected_nosyn
