"""The `playlists` group: list the source playlists and pick which come in — import once, or follow.

docs/model.md *Taking playlists from a source*. `import` takes the named playlists once, new only;
`follow` marks them taken on every `sync`, new only or mirror; `unfollow` stops that and keeps the
playlist. Every write checks every name first (an unknown one writes nothing) and takes `-n`.
"""

from enum import StrEnum

import typer
from rich.markup import escape
from rich.table import Table

from airdrome.console import console, done
from airdrome.enums import FollowMode
from airdrome.playlists.source_remote import SERVICE_PROVIDERS, SourcePlaylistRemote
from airdrome.playlists.take import (
    PickError,
    follow_playlists,
    followed,
    import_playlists,
    unfollow_playlists,
)

from . import pipeline
from .options import DRY_RUN
from .state import AppState


playlists_app = typer.Typer(
    help="List source playlists; import or follow them by name.", pretty_exceptions_show_locals=False
)


class ModeOption(StrEnum):
    """`--mode` as the owner types it."""

    NEW_ONLY = "new-only"
    MIRROR = "mirror"


_MODES = {ModeOption.NEW_ONLY: FollowMode.NEW_ONLY, ModeOption.MIRROR: FollowMode.MIRROR}
_SERVICE_HELP = f"The streaming service: {', '.join(SERVICE_PROVIDERS)}"


def _service(value: str) -> str:
    """Validate a service argument."""
    if value not in SERVICE_PROVIDERS:
        raise typer.BadParameter(f"one of {', '.join(SERVICE_PROVIDERS)}")
    return value


def _refuse(exc: PickError) -> None:
    """Print a refused pick and exit 1; the close hook rolls back (nothing was written anyway)."""
    console.print(f"[red]{escape(str(exc))}[/red]")
    raise typer.Exit(1) from exc


@playlists_app.command("list")
def list_(
    ctx: typer.Context,
    service: str | None = typer.Option(
        None, "--service", "-s", help=_SERVICE_HELP, callback=lambda v: v and _service(v)
    ),
) -> None:
    """Every imported source playlist: name, service, tracks, and whether it is followed (and how)."""
    state: AppState = ctx.obj
    services = [service] if service else list(SERVICE_PROVIDERS)
    follows = {(f.service, f.name_key): f.mode for f in followed(state.session, services)}
    table = Table(box=None, pad_edge=False)
    table.add_column("playlist")
    table.add_column("service")
    table.add_column("tracks", justify="right")
    table.add_column("followed")
    rows = 0
    for svc in services:
        for key, view in sorted(SourcePlaylistRemote(state.session, svc).playlists().items()):
            mode = follows.get((svc, key))
            table.add_row(escape(view.name), svc, str(len(view.entries)), mode.value if mode else "")
            rows += 1
    if rows:
        console.print(table)
    done(f"{rows} source playlist(s), {len(follows)} followed")


@playlists_app.command("import")
def import_(
    ctx: typer.Context,
    service: str = typer.Argument(..., help=_SERVICE_HELP, callback=_service),
    names: list[str] = typer.Argument(..., help="Playlist names (case and surrounding spaces ignored)"),
    dry_run: bool = DRY_RUN,
) -> None:
    """Take the named playlists once, new only: what the source playlist never listed before comes in."""
    state: AppState = ctx.obj
    state.dry_run = dry_run
    pipeline.restore_or_exit(state)  # seen sets live only in the mirror after a rebuild
    try:
        taken = import_playlists(state.session, service, names)
    except PickError as exc:
        _refuse(exc)
        return
    for t in taken:
        how = "new, " if t.created else ""
        late = f", {t.unresolved} not landed yet" if t.unresolved else ""
        mark = "[green]+[/green]" if t.changed else "[dim]=[/dim]"
        console.print(f"  {mark}  {escape(t.name)} [dim]({how}+{t.added}{late})[/dim]")
    done(f"{len(taken)} playlist(s) imported from {service}; `sync navidrome` pushes them")


@playlists_app.command("follow")
def follow(
    ctx: typer.Context,
    service: str = typer.Argument(..., help=_SERVICE_HELP, callback=_service),
    names: list[str] = typer.Argument(..., help="Playlist names (case and surrounding spaces ignored)"),
    mode: ModeOption = typer.Option(
        ModeOption.NEW_ONLY,
        "--mode",
        "-m",
        help="new-only: append what is new; mirror: always exactly the source",
    ),
    dry_run: bool = DRY_RUN,
) -> None:
    """Take the named playlists on every `sync`, new only (default) or as a mirror."""
    state: AppState = ctx.obj
    state.dry_run = dry_run
    pipeline.restore_or_exit(state)  # or this follow's mirror write would drop the restored ones
    try:
        rows = follow_playlists(state.session, service, names, _MODES[mode])
    except PickError as exc:
        _refuse(exc)
        return
    for row in rows:
        console.print(f"  [green]+[/green]  {escape(row.name)} [dim]({service}, {row.mode.value})[/dim]")
    done(f"{len(rows)} playlist(s) followed; the next `sync {service}` or `sync all` applies them")


@playlists_app.command("unfollow")
def unfollow(
    ctx: typer.Context,
    service: str = typer.Argument(..., help=_SERVICE_HELP, callback=_service),
    names: list[str] = typer.Argument(..., help="Followed playlist names"),
    dry_run: bool = DRY_RUN,
) -> None:
    """Stop following the named playlists; the playlists and their tracks stay."""
    state: AppState = ctx.obj
    state.dry_run = dry_run
    pipeline.restore_or_exit(state)
    try:
        gone = unfollow_playlists(state.session, service, names)
    except PickError as exc:
        _refuse(exc)
        return
    for name in gone:
        console.print(f"  [red]-[/red]  {escape(name)} [dim]({service})[/dim]")
    done(f"{len(gone)} playlist(s) unfollowed; they stay in airdrome")


@playlists_app.callback(invoke_without_command=True)
def _playlists_callback(ctx: typer.Context) -> None:
    """Show help when `playlists` is run without a subcommand."""
    if ctx.invoked_subcommand is None:
        console.print(ctx.get_help())
