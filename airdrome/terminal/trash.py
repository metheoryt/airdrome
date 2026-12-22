"""The `trash` group: take the songs of the "🛫 Trash" playlist out of the library, put them back, or delete.

docs/model.md *Removal*, *Quarantine*. `run` is one pass over the inbox playlist (`playlists/inbox.py`), the
same one `sync` and the AI server's schedule make once the inbox exists; `purge` is the only thing in airdrome
that deletes a removed file, and only this command calls it.
"""

import typer
from rich.markup import escape
from rich.table import Table

from airdrome.console import console, done
from airdrome.library.removal import RemovalError, Removed, purge, removed_groups, undo
from airdrome.playlists.inbox import TRASH, run_trash
from airdrome.subsonic.adapter import SubsonicAdapter

from .options import DRY_RUN
from .player import check_player, open_player
from .state import AppState


trash_app = typer.Typer(
    help=f'Take the songs of the player\'s "{TRASH}" playlist out of the library; undo it, or delete them.',
    pretty_exceptions_show_locals=False,
)


def empty_inbox(state: AppState, player: SubsonicAdapter, *, create: bool = False) -> None:
    """One pass over the inbox, printed; exit 1 when the library's disk is not there."""
    try:
        run = run_trash(state.session, player, create=create, dry_run=state.dry_run)
    except RemovalError as exc:
        _refuse(exc)
        return
    if run.created:
        made = "would be made" if state.dry_run else "made"
        console.print(f'  [green]+[/green]  "{TRASH}" {made} in Navidrome: put a song in it to remove it')
    for line in run.lines(dry_run=state.dry_run):
        console.print(line)
    if run.marked and state.dry_run:
        done(f"{len(run.marked)} track(s) to remove")
    elif run.marked:
        done(f"{len(run.marked)} track(s) removed; `trash list` shows them, `trash undo ID` puts one back")
    elif create:
        done("nothing to remove")


def _refuse(exc: RemovalError) -> None:
    """Print a refusal and exit 1."""
    console.print(f"[red]{escape(str(exc))}[/red]")
    raise typer.Exit(1) from exc


def _name(r: Removed) -> str:
    """A removed group as one line of text."""
    return escape(f"{r.canon.artist} — {r.canon.title}")


@trash_app.command("run")
def run(ctx: typer.Context, dry_run: bool = DRY_RUN) -> None:
    """Remove the songs of the inbox playlist: their files go to the quarantine, the playlist is emptied.

    Makes the playlist when Navidrome has none; from then on every `sync all` does this too.
    """
    state: AppState = ctx.obj
    state.dry_run = dry_run
    check_player()
    with open_player(state) as player:
        empty_inbox(state, player, create=True)


@trash_app.command("list")
def list_(ctx: typer.Context) -> None:
    """Every removed track, the latest first, and how many of its files are still in the quarantine."""
    state: AppState = ctx.obj
    groups = removed_groups(state.session)
    table = Table(box=None, pad_edge=False)
    table.add_column("track", justify="right")
    table.add_column("song")
    table.add_column("removed")
    table.add_column("in quarantine", justify="right")
    for r in groups:
        table.add_row(str(r.canon.id), _name(r), f"{r.decided_at:%Y-%m-%d}", str(len(r.quarantined)))
    if groups:
        console.print(table)
    held = sum(len(r.quarantined) for r in groups)
    done(f"{len(groups)} removed track(s), {held} file(s) in the quarantine")


@trash_app.command("undo")
def undo_(
    ctx: typer.Context,
    track_ids: list[int] = typer.Argument(..., help="Track ids, as `trash list` shows them"),
    dry_run: bool = DRY_RUN,
) -> None:
    """Put removed tracks back into the library, each file at the path it had."""
    state: AppState = ctx.obj
    state.dry_run = dry_run
    try:
        groups = removed_groups(state.session, track_ids)
        for r in groups:
            console.print(f"  [green]+[/green]  {_name(r)} [dim](track {r.canon.id})[/dim]")
            for f in r.quarantined:
                console.print(f"     {escape(str(f.library_path))} [dim]→ {escape(str(f.place))}[/dim]")
            if purged := [f for f in r.files if f.library_path is None]:
                left = sum(f.source_path.exists() for f in purged)
                console.print(
                    f"     [yellow]{len(purged)} file(s) not in the quarantine[/yellow]: "
                    f"{left} can be copied from the source again by `organize`"
                )
        settled = None if dry_run else undo(state.session, groups)
    except RemovalError as exc:
        _refuse(exc)
        return
    for line in settled.lines() if settled else ():
        console.print(line)
    done(f"{len(groups)} track(s) put back")


@trash_app.command("purge")
def purge_(
    ctx: typer.Context,
    track_ids: list[int] | None = typer.Argument(None, help="Track ids, as `trash list` shows them"),
    all_: bool = typer.Option(False, "--all", help="Every removed track"),
    yes: bool = typer.Option(False, "--yes", "-y", help="Do not ask before deleting"),
    dry_run: bool = DRY_RUN,
) -> None:
    """Delete removed tracks' files from the quarantine for good. The tracks stay removed.

    A file in a source folder is never touched.
    """
    state: AppState = ctx.obj
    state.dry_run = dry_run
    if bool(track_ids) == all_:
        console.print("[red]Name the tracks to delete, or pass --all[/red]")
        raise typer.Exit(1)
    try:
        groups = removed_groups(state.session, None if all_ else track_ids)
        files = [f for r in groups for f in r.quarantined]
        for f in files:
            last = "" if f.source_path.exists() else "  [red](the only copy: its source is gone)[/red]"
            console.print(f"  [red]-[/red]  {escape(str(f.library_path))}{last}")
        if dry_run or not files:
            done(f"{len(files)} file(s) to delete")
            return
        if not yes:
            typer.confirm(f"Delete these {len(files)} file(s) for good?", abort=True)
        deleted = purge(state.session, groups)
    except RemovalError as exc:
        _refuse(exc)
        return
    done(f"{deleted} file(s) deleted for good")


@trash_app.callback(invoke_without_command=True)
def _trash_callback(ctx: typer.Context) -> None:
    """Show help when `trash` is run without a subcommand."""
    if ctx.invoked_subcommand is None:
        console.print(ctx.get_help())
