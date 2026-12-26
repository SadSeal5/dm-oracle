"""The command `ci`: what a diff affects, the mistakes in it, and the tests to run."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import typer
from rich.console import Console
from rich.markup import escape
from rich.table import Table

from .. import ci as ci_mod
from ..findings import grouped
from .common import app, connect, console, paths_of
from .mistakes import print_findings

# Rows shown of each table. `--json` has them all.
SHOWN = 15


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
    paths = paths_of(ctx)
    conn = connect(ctx)
    try:
        diffs = ci_mod.parse_unified_diff(_diff_text(paths.root, base, diff_file, staged))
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
    except (OSError, RuntimeError, ValueError) as exc:
        console.print(f"[red]{escape(str(exc))}[/]")
        raise typer.Exit(2) from exc

    if report.diffs:
        # In `--json` mode the warnings go to stderr: mixing them into stdout
        # would make the report unparseable. It has the same data.
        _warn(report, paths.root, Console(stderr=True) if as_json else console)
    if as_json:
        # Always JSON, even for an empty diff.
        console.print_json(json.dumps(report.to_dict()))
    elif not report.diffs:
        console.print("[yellow]no .dm changes in this diff[/]")
    else:
        _print_report(report)
    if (
        (fail_on_affected and report.affected_total)
        or (fail_on_unmapped and report.unmapped)
        or (fail_on_findings and report.findings)
    ):
        raise typer.Exit(1)


def _diff_text(root: Path, base: str, diff_file: Path | None, staged: bool) -> str:
    if diff_file is None:
        return ci_mod.git_diff(root, base=base or None, staged=staged)
    if str(diff_file) == "-":
        return sys.stdin.read()
    return diff_file.read_text(encoding="utf-8", errors="replace")


def _warn(report: ci_mod.CIReport, root: Path, sink: Console) -> None:
    """Say what makes the report wrong or incomplete, so that a clean one cannot hide it."""
    # `ci` maps hunks to symbols by line number, so it only makes sense against
    # an index of the new side. A stale index silently reports the wrong thing.
    if report.stale_files:
        sink.print(
            f"[yellow]index is stale for {len(report.stale_files)} changed file(s)[/] — "
            f"run [bold]oracle -r {root} index[/] first, or the report "
            "will be wrong"
        )
        for item in report.stale_files[:5]:
            sink.print(f"  [dim]{item}[/]")
        if len(report.stale_files) > 5:
            sink.print(f"  [dim]… {len(report.stale_files) - 5:,} more[/]")
    for note in report.notes:
        sink.print(f"[yellow]incomplete:[/] {escape(note)}")


def _print_report(report: ci_mod.CIReport) -> None:
    console.print(
        f"[bold]{len(report.diffs)}[/] changed .dm file(s), "
        f"[bold]{len(report.changed)}[/] changed symbol(s), "
        f"{_counted(report, 'removed', len(report.removed))} removed symbol(s), "
        f"{_counted(report, 'affected', len(report.affected))} affected downstream"
    )
    _print_removed(report)
    _print_changed(report)
    _print_unmapped(report)
    if report.findings:
        console.print("\n[bold]possible mistakes[/]")
        print_findings(grouped(report.findings))
        console.print()
    _print_affected(report)
    _print_tests(report)


def _counted(report: ci_mod.CIReport, name: str, shown: int) -> str:
    """``12`` when the list is whole, ``12 of 340`` when a limit cut it."""
    item = report.limits.get(name)
    if item is None or not item.truncated:
        return f"[bold]{shown:,}[/]"
    total = f"{item.total:,}" if item.total_exact else f"{item.total:,}+"
    return f"[bold]{shown:,}[/] of [bold]{total}[/]"


def _print_removed(report: ci_mod.CIReport) -> None:
    if not report.removed:
        return
    table = Table(title="removed symbols", header_style="bold")
    table.add_column("symbol", overflow="fold")
    table.add_column("kind", style="dim")
    table.add_column("was at", style="dim", overflow="fold")
    table.add_column("call sites", justify="right")
    for symbol in report.removed[:SHOWN]:
        table.add_row(
            f"[red]{escape(symbol.path)}[/]",
            symbol.kind,
            escape(f"{symbol.file}:{symbol.line}"),
            f"{max(symbol.callers_total, len(symbol.callers)):,}" + ("" if symbol.callers_total_exact else "+"),
        )
    console.print(table)
    if len(report.removed) > SHOWN:
        console.print(f"[dim]… {len(report.removed) - SHOWN:,} more removed symbols[/]")


def _print_changed(report: ci_mod.CIReport) -> None:
    if not report.changed:
        if not report.removed:
            console.print("[dim]no indexed symbols intersect the changed lines[/]")
        return
    table = Table(title="changed symbols", header_style="bold")
    table.add_column("symbol", overflow="fold")
    table.add_column("kind", style="dim")
    table.add_column("where", style="dim", overflow="fold")
    for hit in sorted(report.changed, key=lambda item: (item.file, item.start_line))[:SHOWN]:
        table.add_row(f"[cyan]{hit.path}[/]", hit.kind, f"{hit.file}:{hit.start_line}")
    console.print(table)
    if len(report.changed) > SHOWN:
        console.print(f"[dim]… {len(report.changed) - SHOWN:,} more changed symbols[/]")


def _print_unmapped(report: ci_mod.CIReport) -> None:
    if not report.unmapped:
        return
    table = Table(title="unmapped changes", header_style="bold")
    table.add_column("in", overflow="fold")
    table.add_column("where", style="dim", overflow="fold")
    table.add_column("used by", overflow="fold")
    for item in report.unmapped[:SHOWN]:
        where = f"{item.file}:{item.start_line}"
        if item.end_line > item.start_line:
            where += f"-{item.end_line}"
        table.add_row(
            f"[yellow]{escape(item.context)}[/]" + (" (removed)" if item.removed else ""),
            escape(where),
            _used_by(item),
        )
    console.print(table)
    if len(report.unmapped) > SHOWN:
        console.print(f"[dim]… {len(report.unmapped) - SHOWN:,} more[/]")
    unknown = sum(item.users is None for item in report.unmapped)
    if unknown:
        console.print(
            f"[yellow]not analysed:[/] {unknown:,} of these belong to no indexed symbol and "
            "declare no name to look for, so what they affect is unknown"
        )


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


def _print_affected(report: ci_mod.CIReport) -> None:
    ordered = report.ordered_affected()
    if not ordered:
        return
    table = Table(title="affected downstream", header_style="bold")
    table.add_column("symbol", overflow="fold")
    table.add_column("depth", justify="right")
    table.add_column("because of", style="dim", overflow="fold")
    table.add_column("where", style="dim", overflow="fold")
    for item in ordered:
        roots = ", ".join(sorted(item.roots)) or "—"
        table.add_row(
            f"[yellow]{item.symbol.path}[/]", str(item.depth), roots, f"{item.symbol.file}:{item.symbol.start_line}"
        )
    console.print(table)
    found = report.limits.get("affected")
    if found and found.truncated:
        suffix = "" if found.total_exact else "+"
        console.print(f"[yellow]… {found.total - len(ordered):,}{suffix} more not shown (raise --limit)[/]")


def _print_tests(report: ci_mod.CIReport) -> None:
    if not report.tests:
        console.print("[dim]no unit tests reference the affected symbols[/]")
        return
    table = Table(title="suggested tests", header_style="bold")
    table.add_column("test", overflow="fold")
    table.add_column("why", style="dim")
    for suggestion in report.tests:
        table.add_row(f"[green]{suggestion.path}[/]", suggestion.reason)
    console.print(table)
    found = report.limits.get("tests")
    if found and found.truncated:
        suffix = "" if found.total_exact else "+"
        console.print(f"[yellow]… {found.total - len(report.tests):,}{suffix} more suggested tests not shown[/]")
