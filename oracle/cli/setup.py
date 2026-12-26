"""The commands that build and serve the index: `index`, `stats` and `mcp`."""

from __future__ import annotations

import sqlite3
from typing import Optional

import typer
from rich.table import Table

from .. import query, store
from ..indexer import print_report, run_index
from .common import app, connect, console, paths_of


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
    paths = paths_of(ctx)
    console.print(f"[bold]indexing[/] {paths.root}")
    if define and no_preprocess:
        console.print("[red]--define and --no-preprocess cannot be combined[/]")
        raise typer.Exit(2)
    mode: dict | None | str = "keep"
    if define:
        from ..preprocess import parse_define_args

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
    conn = connect(ctx)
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
    paths = paths_of(ctx)
    if show_config:
        from ..mcp_server import print_config as render_config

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
    connect(ctx).close()
    from ..mcp_server import create_server

    # Tri-state flag: an absent flag passes None so the environment variable
    # (ORACLE_AUTO_REFRESH) decides; an explicit --no-auto-refresh forces off.
    server = create_server(
        paths, auto_refresh=None if no_auto_refresh is None else not no_auto_refresh
    )
    server.run(transport=transport)
