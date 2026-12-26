"""The commands that list mistakes: `check`, `audit` and `ci`."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import typer
from rich.console import Console
from rich.markup import escape
from rich.table import Table

from .. import ci as ci_mod
from .. import store
from ..findings import grouped
from .common import app, connect, console, paths_of


def _used_by(item: ci_mod.Unmapped) -> str:
    """The users of a changed define or global, as one table cell."""
    if item.users is None:
        return "[yellow]unknown[/]"
    if not item.users:
        return "nothing found"
    more = len(item.users) - 3
    text = escape("\n".join(item.users[:3]))
    if more > 0:
        text += f"\n[dim]… {'' if item.users_exact else 'at least '}{more:,} more[/]"
    return text


@app.command()
def ci(
    ctx: typer.Context,
    base: str = typer.Option(
        "HEAD", "--base", help="Git ref to diff against (working tree vs HEAD by default)."
    ),
    base_rev: str | None = typer.Option(
        None,
        "--base-rev",
        help="Read the old side of each changed file from this git ref. Catches "
        "procs removed from a file that still exists.",
    ),
    diff_file: Path | None = typer.Option(
        None, "--diff", help="Read a unified diff from a file, or '-' for stdin."
    ),
    staged: bool = typer.Option(False, "--staged", help="Diff the index instead of the working tree."),
    depth: int = typer.Option(3, "--depth", min=0, max=10, help="Reverse-dependency depth."),
    limit: int = typer.Option(300, "--limit", min=0, help="Maximum affected symbols to report."),
    include_vars: bool = typer.Option(False, "--include-vars", help="Also report changed vars."),
    include_synthetic: bool = typer.Option(
        True,
        "--synthetic/--no-synthetic",
        help="Include synthetic signal/callback edges when expanding impact.",
    ),
    test_prefix: str = typer.Option(
        "/datum/unit_test", "--test-prefix", help="Type path prefix used by unit tests."
    ),
    fail_on_affected: bool = typer.Option(
        False, "--fail-on-affected", help="Exit with status 1 when anything is affected."
    ),
    fail_on_unmapped: bool = typer.Option(
        False,
        "--fail-on-unmapped",
        help="Exit with status 1 when changed code belongs to no indexed symbol.",
    ),
    fail_on_findings: bool = typer.Option(
        False,
        "--fail-on-findings",
        help="Exit with status 1 when the change makes a mistake that compiles, or leaves one behind.",
    ),
    as_json: bool = typer.Option(False, "--json", help="Emit machine-readable results."),
) -> None:
    """List what a diff affects and which unit tests to run."""
    import json
    import sys

    paths = paths_of(ctx)
    conn = connect(ctx)

    if diff_file is not None:
        if str(diff_file) == "-":
            text = sys.stdin.read()
        else:
            try:
                text = diff_file.read_text(encoding="utf-8", errors="replace")
            except OSError as exc:
                console.print(f"[red]cannot read {diff_file}: {exc}[/]")
                raise typer.Exit(2)
    else:
        try:
            text = ci_mod.git_diff(paths.root, base=base or None, staged=staged)
        except (RuntimeError, ValueError) as exc:
            console.print(f"[red]{exc}[/]")
            raise typer.Exit(2)

    diffs = ci_mod.parse_unified_diff(text)
    try:
        report = ci_mod.analyze_diff(
            conn,
            paths.root,
            diffs,
            base_rev=base_rev,
            depth=depth,
            limit=limit,
            include_vars=include_vars,
            test_prefix=test_prefix,
            include_synthetic=include_synthetic,
        )
    except ValueError as exc:
        console.print(f"[red]{exc}[/]")
        raise typer.Exit(2)

    if not report.diffs:
        if as_json:
            # `--json` must always emit JSON, even for an empty diff.
            console.print_json(json.dumps(report.to_dict()))
        else:
            console.print("[yellow]no .dm changes in this diff[/]")
        return

    # `ci` maps hunks to symbols by line number, so it only makes sense against
    # an index of the new side. A stale index silently reports the wrong thing.
    if report.stale_files:
        # In `--json` mode the warning goes to stderr: mixing it into stdout
        # would make the report unparseable. The same data is in `stale_files`.
        sink = Console(stderr=True) if as_json else console
        sink.print(
            f"[yellow]index is stale for {len(report.stale_files)} changed file(s)[/] — "
            f"run [bold]oracle -r {paths.root} index[/] first, or the report "
            "will be wrong"
        )
        for item in report.stale_files[:5]:
            sink.print(f"  [dim]{item}[/]")
        if len(report.stale_files) > 5:
            sink.print(f"  [dim]… {len(report.stale_files) - 5:,} more[/]")

    # A limit cut part of the analysis short. Say so, so a clean-looking report
    # cannot hide an incomplete one.
    if report.notes:
        sink = Console(stderr=True) if as_json else console
        for note in report.notes:
            sink.print(f"[yellow]incomplete:[/] {escape(note)}")

    failed = bool(
        (fail_on_affected and report.affected_total)
        or (fail_on_unmapped and report.unmapped)
        or (fail_on_findings and report.findings)
    )
    if as_json:
        console.print_json(json.dumps(report.to_dict()))
        if failed:
            raise typer.Exit(1)
        return

    changed = report.changed
    removed = report.removed
    affected = report.affected
    tests = report.tests
    ordered = report.ordered_affected()

    def counted(name: str, shown: int) -> str:
        """``12`` when the list is whole, ``12 of 340`` when a limit cut it."""
        item = report.limits.get(name)
        if item is None or not item.truncated:
            return f"[bold]{shown:,}[/]"
        total = f"{item.total:,}" if item.total_exact else f"{item.total:,}+"
        return f"[bold]{shown:,}[/] of [bold]{total}[/]"

    console.print(
        f"[bold]{len(report.diffs)}[/] changed .dm file(s), "
        f"[bold]{len(changed)}[/] changed symbol(s), "
        f"{counted('removed', len(removed))} removed symbol(s), "
        f"{counted('affected', len(affected))} affected downstream"
    )

    if removed:
        table = Table(title="removed symbols", header_style="bold")
        table.add_column("symbol", overflow="fold")
        table.add_column("kind", style="dim")
        table.add_column("was at", style="dim", overflow="fold")
        table.add_column("call sites", justify="right")
        for symbol in removed[:15]:
            table.add_row(
                f"[red]{escape(symbol.path)}[/]",
                symbol.kind,
                escape(f"{symbol.file}:{symbol.line}"),
                f"{max(symbol.callers_total, len(symbol.callers)):,}"
                + ("" if symbol.callers_total_exact else "+"),
            )
        console.print(table)
        if len(removed) > 15:
            console.print(f"[dim]… {len(removed) - 15:,} more removed symbols[/]")

    if changed:
        table = Table(title="changed symbols", header_style="bold")
        table.add_column("symbol", overflow="fold")
        table.add_column("kind", style="dim")
        table.add_column("where", style="dim", overflow="fold")
        ordered_changed = sorted(changed, key=lambda item: (item.file, item.start_line))
        for hit in ordered_changed[:15]:
            table.add_row(f"[cyan]{hit.path}[/]", hit.kind, f"{hit.file}:{hit.start_line}")
        console.print(table)
        if len(ordered_changed) > 15:
            console.print(f"[dim]… {len(ordered_changed) - 15:,} more changed symbols[/]")
    elif not removed:
        console.print("[dim]no indexed symbols intersect the changed lines[/]")

    if report.unmapped:
        table = Table(title="unmapped changes", header_style="bold")
        table.add_column("in", overflow="fold")
        table.add_column("where", style="dim", overflow="fold")
        table.add_column("used by", overflow="fold")
        for item in report.unmapped[:15]:
            where = f"{item.file}:{item.start_line}"
            if item.end_line > item.start_line:
                where += f"-{item.end_line}"
            table.add_row(
                f"[yellow]{escape(item.context)}[/]" + (" (removed)" if item.removed else ""),
                escape(where),
                _used_by(item),
            )
        console.print(table)
        if len(report.unmapped) > 15:
            console.print(f"[dim]… {len(report.unmapped) - 15:,} more[/]")
        unknown = sum(item.users is None for item in report.unmapped)
        if unknown:
            console.print(
                f"[yellow]not analysed:[/] {unknown:,} of these belong to no indexed symbol and "
                "declare no name to look for, so what they affect is unknown"
            )

    if report.findings:
        console.print("\n[bold]possible mistakes[/]")
        _print_findings(grouped(report.findings))
        console.print()

    if ordered:
        table = Table(title="affected downstream", header_style="bold")
        table.add_column("symbol", overflow="fold")
        table.add_column("depth", justify="right")
        table.add_column("because of", style="dim", overflow="fold")
        table.add_column("where", style="dim", overflow="fold")
        for item in ordered[:limit]:
            roots = ", ".join(sorted(item.roots)) or "—"
            table.add_row(
                f"[yellow]{item.symbol.path}[/]",
                str(item.depth),
                roots,
                f"{item.symbol.file}:{item.symbol.start_line}",
            )
        console.print(table)
        if len(ordered) > limit:
            console.print(f"[dim]… {len(ordered) - limit:,} more (use --limit)[/]")
        elif report.limits.get("affected") and report.limits["affected"].truncated:
            item = report.limits["affected"]
            more = item.total - len(ordered)
            suffix = "+" if not item.total_exact else ""
            console.print(f"[yellow]… {more:,}{suffix} more not shown (raise --limit)[/]")

    if tests:
        table = Table(title="suggested tests", header_style="bold")
        table.add_column("test", overflow="fold")
        table.add_column("why", style="dim")
        for suggestion in tests:
            table.add_row(f"[green]{suggestion.path}[/]", suggestion.reason)
        console.print(table)
        item = report.limits.get("tests")
        if item is not None and item.truncated:
            suffix = "+" if not item.total_exact else ""
            console.print(
                f"[yellow]… {item.total - len(tests):,}{suffix} more suggested tests not shown[/]"
            )
    else:
        console.print("[dim]no unit tests reference the affected symbols[/]")

    if failed:
        raise typer.Exit(1)


@app.command()
def audit(
    ctx: typer.Context,
    path: str = typer.Argument("", help="Only files under this path, e.g. code/modules/mining."),
    likely: bool = typer.Option(False, "--likely", help="Leave out what is often harmless: arguments too many, and code that never runs."),
    as_json: bool = typer.Option(False, "--json", help="Emit machine-readable results."),
) -> None:
    """List the mistakes in the whole code that compile without a warning."""
    import json

    from .. import checks
    from ..check import as_row
    from ..check import likely as only_likely

    conn = connect(ctx)
    prefix = path.replace("\\", "/").removeprefix("./")
    root = paths_of(ctx).root
    found = checks.audit(conn, root, prefix)
    if likely:
        found = only_likely(conn, root, found)
    if as_json:
        console.print_json(json.dumps([as_row(item, others) for item, others in grouped(found)]))
        return
    shown = grouped(found)
    _print_findings(shown)
    console.print(f"\n[bold]{len(shown):,}[/] finding(s). Read each one before changing code: some are harmless.")


def _print_findings(shown: list) -> None:
    from itertools import groupby

    for kind, items in groupby(shown, key=lambda entry: entry[0].kind):
        rows = list(items)
        console.print(f"\n[bold]{escape(kind)}[/] [dim]({len(rows):,})[/]")
        for item, others in rows:
            console.print(f"[cyan]{escape(item.file)}:{item.line}[/]  {escape(item.subject)}", soft_wrap=True, highlight=False)
            console.print(f"    [red]{escape(item.problem)}[/]", soft_wrap=True, highlight=False)
            if others:
                places = ", ".join(f"{other.file}:{other.line}" for other in others[:3])
                console.print(
                    f"    [dim]the same at {len(others)} more places: {escape(places)}, ... (--json lists all)[/]",
                    soft_wrap=True,
                    highlight=False,
                )


@app.command()
def check(
    ctx: typer.Context,
    mode: str = typer.Option(
        "interaction",
        "--mode",
        help="'interaction': only mistakes between the changed code and the rest. "
        "'all': every mistake in the whole code, those of the change first.",
    ),
    base: str = typer.Option(
        "HEAD", "--base", help="What the change is compared with, such as origin/main. Default: the last commit."
    ),
    fail: bool = typer.Option(
        False, "--fail", help="Exit with status 1 when the change has a likely mistake. Old code never counts."
    ),
    as_json: bool = typer.Option(False, "--json", help="Emit machine-readable results."),
    github: bool = typer.Option(
        False, "--github", help="For GitHub Actions: mark the lines in the pull request and write the run's summary."
    ),
) -> None:
    """Index the code and list the mistakes that compile without a warning."""
    import json
    import os

    from .. import check as check_mod
    from ..github import annotations, summary

    if mode not in check_mod.MODES:
        console.print(f"[red]--mode is {' or '.join(check_mod.MODES)}, not {escape(mode)}[/]")
        raise typer.Exit(2)
    paths = paths_of(ctx)
    try:
        checked = check_mod.run(paths, mode, base, quiet=as_json or github)
    except store.SchemaMismatch as exc:
        console.print(f"[red]{exc}[/] — rebuild it with [bold]oracle -r {paths.root} index --force[/]")
        raise typer.Exit(2) from exc
    except (OSError, RuntimeError, ValueError, sqlite3.OperationalError) as exc:
        console.print(f"[red]{escape(str(exc))}[/]")
        raise typer.Exit(2) from exc

    if as_json:
        console.print_json(json.dumps(checked.to_dict()))
    elif github:
        server, repo, sha = (os.environ.get(f"GITHUB_{name}", "") for name in ("SERVER_URL", "REPOSITORY", "SHA"))
        for line in annotations(checked):
            print(line)
        print(" ".join([f"dm-oracle: {checked.headline}. The summary of this run has the whole list.", *checked.notes]))
        target = os.environ.get("GITHUB_STEP_SUMMARY")
        if target:
            with open(target, "a", encoding="utf-8") as file:
                file.write(summary(checked, f"{server}/{repo}/blob/{sha}"))
    else:
        for title, shown in (
            ("In this change, often harmless", checked.harmless),
            ("Already in the code", checked.old),
            ("Already in the code, often harmless", checked.old_harmless),
        ):
            if shown:
                console.print(f"\n[bold underline]{title}[/] ({len(shown):,})")
                _print_findings(shown)
        _print_findings(checked.change)
        console.print(f"\n[bold]{checked.headline}[/]")
        for note in checked.notes:
            console.print(escape(note), highlight=False)
    if fail and checked.change:
        raise typer.Exit(1)
