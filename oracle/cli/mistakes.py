"""The commands that list mistakes: `check` and `audit`."""

from __future__ import annotations

import sqlite3

import typer
from rich.markup import escape

from .. import store
from ..findings import grouped
from .common import app, connect, console, paths_of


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
    print_findings(shown)
    console.print(f"\n[bold]{len(shown):,}[/] finding(s). Read each one before changing code: some are harmless.")


def print_findings(shown: list) -> None:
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
                print_findings(shown)
        print_findings(checked.change)
        console.print(f"\n[bold]{checked.headline}[/]")
        for note in checked.notes:
            console.print(escape(note), highlight=False)
    if fail and checked.change:
        raise typer.Exit(1)
