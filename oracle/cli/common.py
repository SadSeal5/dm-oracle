"""What every command needs: the app, the console, and the way to the index."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import typer
from rich.console import Console

from .. import store
from ..config import RepoPaths

app = typer.Typer(
    add_completion=False,
    no_args_is_help=True,
    help="Finds bugs in BYOND/DreamMaker (SS13) code that the compiler does not show.",
)
console = Console()


def paths_of(ctx: typer.Context) -> RepoPaths:
    return ctx.obj["paths"]


def connect(ctx: typer.Context) -> sqlite3.Connection:
    """Open the index for a command, on one snapshot even if `oracle index` commits meanwhile."""
    paths = paths_of(ctx)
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
