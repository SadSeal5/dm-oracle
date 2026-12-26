"""Command line interface for dm-oracle."""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Optional

import typer
from rich.console import Console
from rich.markup import escape
from rich.panel import Panel
from rich.syntax import Syntax
from rich.table import Table
from rich.tree import Tree

from . import ci as ci_mod
from . import context as context_mod
from . import query, store
from .config import RepoPaths
from .indexer import print_report, run_index

app = typer.Typer(
    add_completion=False,
    no_args_is_help=True,
    help="Finds bugs in BYOND/DreamMaker (SS13) code that the compiler does not show.",
)
console = Console()


def _paths(ctx: typer.Context) -> RepoPaths:
    return ctx.obj["paths"]


def _conn(ctx: typer.Context) -> sqlite3.Connection:
    """Open the index for a command, on one snapshot even if `oracle index` commits meanwhile."""
    paths = _paths(ctx)
    if not paths.db_path.exists():
        console.print(f"[red]no index at {paths.db_path}[/] — run [bold]oracle index[/] first")
        raise typer.Exit(2)
    try:
        conn = store.connect(paths.db_path)
    except sqlite3.OperationalError as exc:
        console.print(f"[red]cannot open {paths.db_path}: {exc}[/]")
        raise typer.Exit(2) from exc
    found = store.is_old_index(conn)
    if found is not None:
        console.print(
            f"[red]index uses schema v{found}, this build needs "
            f"v{store.SCHEMA_VERSION}[/] — rebuild it with "
            f"[bold]oracle -r {paths.root} index --force[/]"
        )
        conn.close()
        raise typer.Exit(2)
    try:
        store.begin_read(conn)
    except store.IndexIncomplete as exc:
        conn.close()
        console.print(f"[red]{exc}[/]")
        raise typer.Exit(2)
    ctx.call_on_close(conn.close)
    return conn


def _write_bundle(out: Path, rendered: str) -> None:
    try:
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(rendered, encoding="utf-8")
    except OSError as exc:
        console.print(f"[red]cannot write {out}: {exc}[/]")
        raise typer.Exit(2)


@app.callback()
def main(
    ctx: typer.Context,
    repo: Path = typer.Option(
        Path("."),
        "--repo",
        "-r",
        help="Repository root to operate on.",
        exists=True,
        file_okay=False,
        resolve_path=True,
    ),
    db: Path | None = typer.Option(None, "--db", help="Override the index database path."),
) -> None:
    try:
        ctx.obj = {"paths": RepoPaths.discover(repo, str(db) if db else None)}
    except OSError as exc:
        console.print(f"[red]{exc}[/]")
        raise typer.Exit(2) from exc


@app.command()
def index(
    ctx: typer.Context,
    force: bool = typer.Option(False, "--force", help="Rebuild the index from scratch."),
    quiet: bool = typer.Option(False, "--quiet", "-q", help="Disable the progress bar."),
    strict: bool = typer.Option(
        False,
        "--strict",
        help="Exit 1 if any file failed to parse or read (use in CI).",
    ),
    define: Optional[list[str]] = typer.Option(
        None,
        "--define",
        "-D",
        help="Turn on the preprocessor with this build define (NAME or NAME=VALUE). "
        "Repeatable. Inactive #if branches are then left out of the index.",
    ),
    no_preprocess: bool = typer.Option(
        False,
        "--no-preprocess",
        help="Turn the preprocessor off again: every #if branch is indexed.",
    ),
    jobs: Optional[int] = typer.Option(
        None,
        "--jobs",
        "-j",
        min=1,
        help="Parser processes. Default: one per CPU, up to 8. 1 parses in one process.",
    ),
) -> None:
    """Parse every .dm file and (re)build the index."""
    paths = _paths(ctx)
    console.print(f"[bold]indexing[/] {paths.root}")
    if define and no_preprocess:
        console.print("[red]--define and --no-preprocess cannot be combined[/]")
        raise typer.Exit(2)
    mode: dict | None | str = "keep"
    if define:
        from .preprocess import parse_define_args

        try:
            mode = parse_define_args(define)
        except ValueError as exc:
            console.print(f"[red]{exc}[/]")
            raise typer.Exit(2)
    elif no_preprocess:
        mode = None
    try:
        report = run_index(paths, force=force, quiet=quiet, defines=mode, jobs=jobs)
    except store.SchemaMismatch as exc:
        console.print(
            f"[red]{exc}[/] — the index format changed; rebuild it with "
            f"[bold]oracle -r {paths.root} index --force[/]"
        )
        raise typer.Exit(2)
    except (OSError, sqlite3.OperationalError) as exc:
        console.print(f"[red]cannot use {paths.db_path}: {exc}[/]")
        raise typer.Exit(2) from exc
    print_report(report, paths.db_path)
    if strict and report.files_failed:
        console.print(
            f"[red]{report.files_failed} file(s) failed; their symbols are not indexed "
            "(--strict)[/]"
        )
        raise typer.Exit(1)


@app.command()
def stats(
    ctx: typer.Context,
    as_json: bool = typer.Option(False, "--json", help="Emit machine-readable results."),
) -> None:
    """Show index statistics."""
    conn = _conn(ctx)
    data = query.stats(conn)
    if as_json:
        import json

        console.print_json(json.dumps(data))
        return
    table = Table(title="oracle index", show_header=False)
    table.add_column("metric", style="cyan")
    table.add_column("value", justify="right")
    table.add_row("files", f"{data['files']:,}")
    table.add_row("lines of DM", f"{data['loc']:,}")
    table.add_row("symbols", f"{data['symbols']:,}")
    table.add_row("call edges", f"{data['calls']:,}")
    table.add_row("defines", f"{data['defines']:,}")
    table.add_row("inheritance edges", f"{data['inherits']:,}")
    console.print(table)

    kinds = Table(title="symbols by kind")
    kinds.add_column("kind")
    kinds.add_column("count", justify="right")
    for kind, count in data["by_kind"].items():
        kinds.add_row(kind, f"{count:,}")
    console.print(kinds)

    if data["resolutions"]:
        res = Table(title="call resolution")
        res.add_column("resolution")
        res.add_column("count", justify="right")
        for kind, count in data["resolutions"].items():
            res.add_row(kind, f"{count:,}")
        console.print(res)

    if data["top_types"]:
        top = Table(title="largest types (by proc count)")
        top.add_column("type")
        top.add_column("procs", justify="right")
        for path, count in data["top_types"]:
            top.add_row(path, str(count))
        console.print(top)


@app.command()
def mcp(
    ctx: typer.Context,
    transport: str = typer.Option("stdio", "--transport", help="stdio, sse, or streamable-http."),
    allow_network: bool = typer.Option(
        False,
        "--allow-network",
        help="Required for sse or streamable-http. Those transports have no authentication; "
        "only use them on a trusted local network.",
    ),
    show_config: bool = typer.Option(False, "--print-config", help="Print an MCP client config snippet."),
    no_auto_refresh: bool | None = typer.Option(
        None,
        "--no-auto-refresh",
        help="Do not re-index changed files before answering tool calls. "
        "Without the flag, ORACLE_AUTO_REFRESH decides (default: on).",
    ),
) -> None:
    """Serve the oracle over the Model Context Protocol."""
    paths = _paths(ctx)
    if show_config:
        from .mcp_server import print_config as render_config

        console.print(render_config(paths))
        return
    if transport not in {"stdio", "sse", "streamable-http"}:
        console.print(f"[red]unknown transport: {transport}[/] (use stdio, sse or streamable-http)")
        raise typer.Exit(2)
    if transport != "stdio" and not allow_network:
        console.print(
            f"[red]{transport} exposes the index over the network without authentication.[/] "
            "Use stdio (the default), or pass [bold]--allow-network[/] if you accept that."
        )
        raise typer.Exit(2)
    # Fail fast with a readable message: a stdio server that starts and then
    # errors on every tool call is much harder to debug.
    _conn(ctx).close()
    from .mcp_server import create_server

    # Tri-state flag: an absent flag passes None so the environment variable
    # (ORACLE_AUTO_REFRESH) decides; an explicit --no-auto-refresh forces off.
    server = create_server(
        paths, auto_refresh=None if no_auto_refresh is None else not no_auto_refresh
    )
    server.run(transport=transport)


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
    fail_on_params: bool = typer.Option(
        False,
        "--fail-on-params",
        help="Exit with status 1 when a call or override still fits a proc's old parameters, "
        "or a call or an override in the diff does not fit the proc it is for.",
    ),
    fail_on_replaced: bool = typer.Option(
        False,
        "--fail-on-replaced",
        help="Exit with status 1 when a proc in the diff never runs, or hides its parent, "
        "because its file defines it again.",
    ),
    fail_on_slips: bool = typer.Option(
        False,
        "--fail-on-slips",
        help="Exit with status 1 when a line in the diff cannot do what it says, such as `x = x`.",
    ),
    as_json: bool = typer.Option(False, "--json", help="Emit machine-readable results."),
) -> None:
    """List what a diff affects and which unit tests to run."""
    import json
    import sys

    paths = _paths(ctx)
    conn = _conn(ctx)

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
        or (fail_on_params and (report.parameters or report.misfits or report.misread))
        or (fail_on_replaced and report.replaced)
        or (fail_on_slips and report.slips)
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

    left_behind = [
        (item, kind, place)
        for item in report.parameters
        for kind, places in (("call in", item.calls), ("override", item.overrides))
        for place in places
    ]
    if left_behind:
        table = Table(title="old parameters still in use", header_style="bold")
        table.add_column("proc", overflow="fold")
        table.add_column("used by", overflow="fold")
        table.add_column("where", style="dim", overflow="fold")
        table.add_column("problem", overflow="fold")
        for item, kind, place in left_behind[:15]:
            problems = "; ".join(place.problems[:3])
            if len(place.problems) > 3:
                problems += f"; {len(place.problems) - 3} more"
            table.add_row(
                f"[cyan]{escape(item.path)}[/]",
                escape(f"{kind} {place.path or 'a var or macro'}"),
                escape(f"{place.file}:{place.line}"),
                f"[red]{escape(problems)}[/]",
            )
        console.print(table)
        if len(left_behind) > 15:
            console.print(f"[dim]… {len(left_behind) - 15:,} more (use --json)[/]")

    if report.misfits:
        table = Table(title="arguments that do not fit the callee", header_style="bold")
        table.add_column("callee", overflow="fold")
        table.add_column("called in", overflow="fold")
        table.add_column("where", style="dim", overflow="fold")
        table.add_column("problem", overflow="fold")
        for misfit in report.misfits[:15]:
            table.add_row(
                f"[cyan]{escape(misfit.callee)}[/]",
                escape(misfit.call.path or "a var or macro"),
                escape(f"{misfit.call.file}:{misfit.call.line}"),
                f"[red]{escape('; '.join(misfit.call.problems))}[/]",
            )
        console.print(table)
        if len(report.misfits) > 15:
            console.print(f"[dim]… {len(report.misfits) - 15:,} more (use --json)[/]")

    for title, items in (
        ("procs defined again below", report.replaced),
        ("overrides with another parameter order", report.misread),
        ("lines that cannot do what they say", report.slips),
    ):
        if not items:
            continue
        table = Table(title=title, header_style="bold")
        table.add_column("proc", overflow="fold")
        table.add_column("where", style="dim", overflow="fold")
        table.add_column("problem", overflow="fold")
        for item in items[:15]:
            table.add_row(
                f"[cyan]{escape(item.path)}[/]", escape(f"{item.file}:{item.line}"), f"[red]{escape(item.problem)}[/]"
            )
        console.print(table)
        if len(items) > 15:
            console.print(f"[dim]… {len(items) - 15:,} more (use --json)[/]")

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

    from .check import as_row
    from .findings import EXTRA, findings_of, grouped
    from .flow import never_run
    from .signatures import Checker

    conn = _conn(ctx)
    prefix = path.replace("\\", "/").removeprefix("./")
    root = _paths(ctx).root
    found = findings_of(ci_mod.audit(conn, root, prefix))
    if likely:
        found = [item for item in found if item.kind != EXTRA]
        idle = never_run(Checker(conn, root, {}, {}), {(item.file, item.line) for item in found})
        found = [item for item in found if (item.file, item.line) not in idle]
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

    from . import check as check_mod
    from .github import annotations, summary

    if mode not in check_mod.MODES:
        console.print(f"[red]--mode is {' or '.join(check_mod.MODES)}, not {escape(mode)}[/]")
        raise typer.Exit(2)
    paths = _paths(ctx)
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


@app.command()
def find(
    ctx: typer.Context,
    pattern: str = typer.Argument(..., help="Substring to look for in symbol paths."),
    kind: str | None = typer.Option(None, "--kind", "-k", help="type, proc, var, verb"),
    limit: int = typer.Option(30, "--limit", "-n", min=0),
) -> None:
    """Find symbols by path substring."""
    conn = _conn(ctx)
    if kind and kind not in {"proc", "type", "var", "verb"}:
        console.print("[red]--kind must be one of: proc, type, var, verb[/]")
        raise typer.Exit(2)
    hits = query.find(conn, pattern, kind=kind, limit=limit)
    if not hits:
        console.print("[yellow]no matches[/]")
        raise typer.Exit(1)
    table = Table(show_header=True, header_style="bold")
    table.add_column("kind", width=6)
    table.add_column("path", overflow="fold")
    table.add_column("location", style="dim")
    for hit in hits:
        table.add_row(hit.kind, hit.path, hit.location)
    console.print(table)


@app.command()
def search(
    ctx: typer.Context,
    text: str = typer.Argument(..., help="A question in plain words, or a full-text query (FTS5 syntax supported)."),
    limit: int = typer.Option(20, "--limit", "-n", min=0),
    ranked: bool | None = typer.Option(
        None,
        "--ranked/--full-text",
        help="Rank by how well a symbol answers the question, or list plain full-text matches. "
        "Default: ranked for two or more plain words.",
    ),
) -> None:
    """Search symbols by question, or by text in paths, signatures, docs and bodies."""
    conn = _conn(ctx)
    if query.is_plain_question(text) if ranked is None else ranked:
        snippets = {hit.path: snippet for hit, snippet in query.search_text(conn, text, limit=max(limit * 4, 40))}
        results = [(hit, snippets.get(hit.path, "")) for hit in query.hybrid_search(conn, text, limit=limit)]
    else:
        results = query.search_text(conn, text, limit=limit)
    if not results:
        console.print("[yellow]no matches[/]")
        raise typer.Exit(1)
    for hit, snippet in results:
        console.print(f"[bold cyan]{hit.path}[/] [dim]{hit.location}[/]")
        if snippet:
            console.print(f"  [dim]{escape(snippet)}[/]")


@app.command()
def show(
    ctx: typer.Context,
    path: str = typer.Argument(..., help="Exact symbol path."),
    no_source: bool = typer.Option(False, "--no-source", help="Only print metadata."),
) -> None:
    """Show a symbol and its source."""
    paths = _paths(ctx)
    conn = _conn(ctx)
    hits = query.get_symbol(conn, path)
    if not hits:
        console.print(f"[red]not found:[/] {path}")
        raise typer.Exit(1)
    if len(hits) > 1:
        same_path = len({hit.path for hit in hits}) == 1
        if same_path:
            console.print(
                f"[yellow]{len(hits)} declarations of {escape(hits[0].path)}[/], all shown"
            )
        else:
            console.print(
                f"[yellow]{len(hits)} matches for {escape(path)}[/], closest first"
            )
    for index, hit in enumerate(hits, 1):
        title = f"symbol {index} of {len(hits)}" if len(hits) > 1 else "symbol"
        console.print(
            Panel(
                f"[bold]{hit.path}[/]\n[dim]{hit.kind} · {hit.location} · {hit.flags or 'no flags'}[/]"
                + (f"\n\n{escape(hit.doc)}" if hit.doc else ""),
                title=title,
            )
        )
        if not no_source:
            source = query.source_span(paths.root, hit)
            console.print(Syntax(source, "dm", line_numbers=True, start_line=hit.start_line))


@app.command()
def members(
    ctx: typer.Context,
    type_path: str = typer.Argument(..., help="Type path, e.g. /obj/item"),
) -> None:
    """List procs and vars declared directly on a type."""
    conn = _conn(ctx)
    hits = query.members(conn, type_path)
    if not hits:
        console.print("[yellow]no members (is the type path exact?)[/]")
        raise typer.Exit(1)
    table = Table(show_header=True, header_style="bold")
    table.add_column("kind", width=6)
    table.add_column("name")
    table.add_column("signature", overflow="fold")
    table.add_column("location", style="dim")
    for hit in hits:
        table.add_row(hit.kind, hit.name, escape(hit.signature or ""), hit.location)
    console.print(table)


@app.command()
def outline(
    ctx: typer.Context,
    file: str = typer.Argument(..., help="File path relative to the repo root."),
) -> None:
    """Show every symbol declared in a file, in source order."""
    conn = _conn(ctx)
    # The index stores POSIX-style relative paths; accept Windows separators.
    hits = query.outline(conn, file.replace("\\", "/"))
    if not hits:
        console.print("[yellow]no symbols (check the path)[/]")
        raise typer.Exit(1)
    for hit in hits:
        console.print(f"{hit.start_line:>6}  [cyan]{hit.kind:<5}[/] {hit.path}")


@app.command()
def callers(
    ctx: typer.Context,
    path: str = typer.Argument(..., help="Callee symbol path."),
    limit: int = typer.Option(100, "--limit", "-n", min=0),
) -> None:
    """Who calls this proc?"""
    conn = _conn(ctx)
    edges = query.callers(conn, path, limit=limit)
    if not edges:
        console.print("[yellow]no resolved callers[/]")
        raise typer.Exit(1)
    table = Table(show_header=True, header_style="bold")
    table.add_column("caller", overflow="fold")
    table.add_column("at", style="dim")
    table.add_column("resolution", style="dim")
    for edge in edges:
        table.add_row(edge.caller_path or "<top level>", f"{edge.caller_file}:{edge.line}", edge.resolution)
    console.print(table)


@app.command()
def callees(
    ctx: typer.Context,
    path: str = typer.Argument(..., help="Caller symbol path."),
    limit: int = typer.Option(100, "--limit", "-n", min=0),
) -> None:
    """What does this proc call?"""
    conn = _conn(ctx)
    hits = query.get_symbol(conn, path)
    if not hits:
        console.print(f"[red]not found:[/] {path}")
        raise typer.Exit(1)
    edges = query.callees(conn, hits[0].id, limit=limit)
    if not edges:
        console.print("[yellow]no calls recorded[/]")
        raise typer.Exit(1)
    table = Table(show_header=True, header_style="bold")
    table.add_column("callee", overflow="fold")
    table.add_column("line", justify="right")
    table.add_column("resolution", style="dim")
    for edge in edges:
        table.add_row(escape(edge.callee_path or edge.callee_raw), str(edge.line), edge.resolution)
    console.print(table)


@app.command()
def impact(
    ctx: typer.Context,
    path: str = typer.Argument(..., help="Symbol to analyse."),
    depth: int = typer.Option(3, "--depth", "-d", min=1, max=8),
    limit: int = typer.Option(300, "--limit", "-n", min=0),
) -> None:
    """Transitive reverse dependencies: what breaks if this changes?"""
    conn = _conn(ctx)
    root = query.impact(conn, path, max_depth=depth, limit=limit)
    if root is None:
        console.print(f"[red]not found:[/] {path}")
        raise typer.Exit(1)

    def render(node: query.ImpactNode, tree: Tree) -> None:
        for child in node.children:
            label = f"[cyan]{child.symbol.path}[/] [dim]{child.symbol.file}:{child.symbol.start_line}[/]"
            branch = tree.add(label)
            render(child, branch)

    tree = Tree(f"[bold]{root.symbol.path}[/] [dim]{root.symbol.file}:{root.symbol.start_line}[/]")
    render(root, tree)
    if len(root.declarations) > 1:
        where = ", ".join(f"{hit.file}:{hit.start_line}" for hit in root.declarations)
        console.print(
            f"[yellow]{len(root.declarations)} declarations[/] [dim]({where})[/]; "
            "callers of all of them are included"
        )
    if root.alternatives:
        others = sorted({hit.path for hit in root.alternatives})
        console.print(
            f"[yellow]also matched[/] {escape(', '.join(others))}; "
            "pass the full path to choose one"
        )
    console.print(tree)


@app.command()
def context(
    ctx: typer.Context,
    text: str = typer.Argument(..., help="Natural-language or symbol query."),
    budget: int = typer.Option(24_000, "--budget", "-b", min=0, help="Approximate token budget."),
    seeds: int = typer.Option(6, "--seeds", min=0, help="Number of search hits to start from."),
    no_expand: bool = typer.Option(False, "--no-expand", help="Do not follow call edges or pack shared base procs."),
    out: Path | None = typer.Option(None, "--out", "-o", help="Write the bundle to a file."),
) -> None:
    """Pack a token-budgeted context bundle for an LLM."""
    paths = _paths(ctx)
    conn = _conn(ctx)
    bundle = context_mod.build_query_context(
        conn,
        paths.root,
        text,
        budget=budget,
        seed_limit=seeds,
        expand=not no_expand,
    )
    rendered = bundle.render()
    if out:
        _write_bundle(out, rendered)
        console.print(
            f"[green]wrote[/] {out} · {len(bundle.blocks)} symbols · ~{bundle.tokens:,} tokens"
        )
    else:
        # The bundle is Markdown and DM source is full of `[/obj/item]` paths,
        # which Rich would try to parse as markup.
        console.print(rendered, markup=False)


@app.command()
def signal(
    ctx: typer.Context,
    name: str = typer.Argument(..., help="Signal name, e.g. COMSIG_ATOM_ATTACKBY."),
    limit: int = typer.Option(30, "--limit", "-n", min=1, help="Maximum senders and handlers to list."),
    as_json: bool = typer.Option(False, "--json", help="Emit machine-readable results."),
) -> None:
    """Show what a signal passes, who sends it and who handles it."""
    import json

    from . import signal_info

    conn = _conn(ctx)
    info = signal_info.lookup(conn, _paths(ctx).root, name)
    if info is None:
        similar = signal_info.similar(conn, name)
        if as_json:
            console.print_json(json.dumps({"error": f"no such signal: {name}", "similar": similar}))
        else:
            console.print(f"[red]no such signal:[/] {escape(name)}")
            for item in similar:
                console.print(f"  [dim]similar:[/] {escape(item)}")
        raise typer.Exit(2)
    if as_json:
        console.print_json(json.dumps(info.to_dict(limit)))
        return

    console.print(f"[bold]{escape(info.name)}[/]")
    if info.definition is not None:
        console.print(f"  [dim]{escape(f'{info.definition.file}:{info.definition.line}')}[/]")
        for line in info.definition.doc.splitlines():
            console.print(f"  {escape(line)}")
        for item in info.definition.returns:
            about = f"  [dim]{escape(' '.join(item.doc.split()))}[/]" if item.doc else ""
            console.print(f"  returns [cyan]{escape(item.name)}[/]{about}")

    table = Table(title=f"sent by ({len(info.senders):,})", header_style="bold")
    table.add_column("proc", overflow="fold")
    table.add_column("passes, after the source", overflow="fold")
    table.add_column("where", style="dim", overflow="fold")
    for sender in info.senders[:limit]:
        passes = "not read, see the source" if sender.passes is None else ", ".join(sender.passes) or "nothing"
        table.add_row(escape(sender.path or "—"), escape(passes), escape(f"{sender.file}:{sender.line}"))
    console.print(table)
    if len(info.senders) > limit:
        console.print(f"[dim]… {len(info.senders) - limit:,} more (raise --limit)[/]")

    if info.stored_in:
        console.print(f"[dim]also sent through[/] {escape(', '.join(info.stored_in[:5]))}")

    table = Table(title=f"handled by ({len(info.handlers):,})", header_style="bold")
    table.add_column("proc", overflow="fold")
    table.add_column("parameters", overflow="fold")
    table.add_column("where", style="dim", overflow="fold")
    for handler in info.handlers[:limit]:
        params = "[dim]unknown proc[/]" if handler.params is None else escape(handler.params)
        if handler.not_passed:
            params += f"\n[yellow]never passed: {escape(', '.join(handler.not_passed))}[/]"
        table.add_row(escape(handler.path), params, escape(f"{handler.file}:{handler.line}"))
    console.print(table)
    if len(info.handlers) > limit:
        console.print(f"[dim]… {len(info.handlers) - limit:,} more (raise --limit)[/]")


@app.command()
def overrides(
    ctx: typer.Context,
    path: str = typer.Argument(..., help="Proc path, e.g. /obj/item/proc/attack_self."),
    limit: int = typer.Option(300, "--limit", "-n", min=0),
    as_json: bool = typer.Option(False, "--json", help="Emit machine-readable results."),
) -> None:
    """List descendant overrides of a proc and whether they call ..()."""
    import json

    conn = _conn(ctx)
    if not query.get_symbol(conn, path):
        # Distinct from "exists but no overrides": a typo'd path must not
        # look like an empty override family.
        if as_json:
            console.print_json(json.dumps({"error": f"not found: {path}"}))
        else:
            console.print(f"[red]not found:[/] {path}")
        raise typer.Exit(2)
    items = query.overrides(conn, path, limit=limit)
    if as_json:
        console.print_json(
            json.dumps(
                [
                    {
                        "path": item.path,
                        "file": item.file,
                        "line": item.line,
                        "calls_parent": item.calls_parent,
                        "breaks_chain": item.breaks_chain,
                    }
                    for item in items
                ]
            )
        )
        return
    if not items:
        console.print(f"[yellow]no overrides of[/] {path}")
        raise typer.Exit(1)

    table = Table(title=f"overrides of {path} ({len(items):,})", header_style="bold")
    table.add_column("override", overflow="fold")
    table.add_column("where", style="dim", overflow="fold")
    table.add_column("calls ..()", justify="center")
    for item in items[:limit]:
        if item.breaks_chain:
            marker = "[red]no — breaks chain[/]"
        else:
            marker = "[green]yes[/]"
        table.add_row(item.path, f"{item.file}:{item.line}", marker)
    console.print(table)
    if len(items) > limit:
        console.print(f"[dim]… {len(items) - limit:,} more (use --limit)[/]")


@app.command("symbol-context")
def symbol_context(
    ctx: typer.Context,
    path: str = typer.Argument(..., help="Symbol path to build context around."),
    budget: int = typer.Option(24_000, "--budget", "-b", min=0),
    out: Path | None = typer.Option(None, "--out", "-o"),
) -> None:
    """Pack the symbol, its fields, callees and callers into one bundle."""
    paths = _paths(ctx)
    conn = _conn(ctx)
    bundle = context_mod.build_symbol_context(conn, paths.root, path, budget=budget)
    rendered = bundle.render()
    if out:
        _write_bundle(out, rendered)
        console.print(f"[green]wrote[/] {out} · ~{bundle.tokens:,} tokens")
    else:
        console.print(rendered, markup=False)


if __name__ == "__main__":
    app()
