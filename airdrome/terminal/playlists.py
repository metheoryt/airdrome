"""The `playlists` group: list the source playlists and pick which go into the player, once or as a mirror.

docs/model.md *Playlist namespace*, *Mirror*. `import` builds the named playlists in the player once;
`mirror` keeps each as a 🛬 playlist rebuilt on every run; `unmirror` ends that and leaves the playlist.
Every name is checked before the first write, and every write takes `-n`.
"""

import typer
from rich.markup import escape
from rich.table import Table

from airdrome.console import console, done
from airdrome.playlists.build import BuildError, import_playlists
from airdrome.playlists.mirrors import add_mirrors, list_mirrors, remove_mirrors, run_mirrors
from airdrome.playlists.source_remote import SERVICE_PROVIDERS, SourcePlaylistRemote

from .options import DRY_RUN, YES
from .player import check_player, open_player
from .state import AppState


playlists_app = typer.Typer(
    help="List source playlists; import or mirror them into the player by name.",
    pretty_exceptions_show_locals=False,
)


_SERVICE_HELP = f"The streaming service: {', '.join(SERVICE_PROVIDERS)}"


def _service(value: str) -> str:
    """Validate a service argument."""
    if value not in SERVICE_PROVIDERS:
        raise typer.BadParameter(f"one of {', '.join(SERVICE_PROVIDERS)}")
    return value


def _refuse(exc: BuildError) -> None:
    """Print a refusal and exit 1; the close hook rolls back (nothing was written anyway)."""
    console.print(f"[red]{escape(str(exc))}[/red]")
    raise typer.Exit(1) from exc


@playlists_app.command("list")
def list_(
    ctx: typer.Context,
    service: str | None = typer.Option(
        None, "--service", "-s", help=_SERVICE_HELP, callback=lambda v: v and _service(v)
    ),
) -> None:
    """Every imported source playlist: name, service, tracks, and whether it is mirrored."""
    state: AppState = ctx.obj
    services = [service] if service else list(SERVICE_PROVIDERS)
    mirrored = {(m.service, m.name_key) for m in list_mirrors(state.session, services)}
    table = Table(box=None, pad_edge=False)
    table.add_column("playlist")
    table.add_column("service")
    table.add_column("tracks", justify="right")
    table.add_column("mirrored")
    rows = 0
    for svc in services:
        for key, view in sorted(SourcePlaylistRemote(state.session, svc).playlists().items()):
            yes = "yes" if (svc, key) in mirrored else ""
            table.add_row(escape(view.name), svc, str(len(view.track_ids)), yes)
            rows += 1
    if rows:
        console.print(table)
    done(f"{rows} source playlist(s), {len(mirrored)} mirrored")


@playlists_app.command("import")
def import_(
    ctx: typer.Context,
    service: str = typer.Argument(..., help=_SERVICE_HELP, callback=_service),
    names: list[str] = typer.Argument(..., help="Playlist names (case and surrounding spaces ignored)"),
    dry_run: bool = DRY_RUN,
    yes: bool = YES,
) -> None:
    """Build the named playlists in Navidrome once; each is an ordinary playlist of yours from then on."""
    state: AppState = ctx.obj
    state.dry_run = dry_run
    check_player(yes)
    try:
        with open_player(state) as player:
            built = import_playlists(state.session, player, service, names, dry_run=dry_run)
    except BuildError as exc:
        _refuse(exc)
        return
    for b in built:
        left_out = f", {len(b.no_song)} not in the player" if b.no_song else ""
        console.print(f"  [green]+[/green]  {escape(b.name)} [dim]({b.songs} songs{left_out})[/dim]")
    done(f"{len(built)} playlist(s) imported from {service}")


@playlists_app.command("mirror")
def mirror(
    ctx: typer.Context,
    service: str = typer.Argument(..., help=_SERVICE_HELP, callback=_service),
    names: list[str] = typer.Argument(..., help="Playlist names (case and surrounding spaces ignored)"),
    dry_run: bool = DRY_RUN,
    yes: bool = YES,
) -> None:
    """Keep the named playlists in Navidrome as "🛬 name", each always exactly its source; builds them now."""
    state: AppState = ctx.obj
    state.dry_run = dry_run
    check_player(yes)
    try:
        rows = add_mirrors(state.session, service, names)
    except BuildError as exc:
        _refuse(exc)
        return
    with open_player(state) as player:
        for run in run_mirrors(state.session, player, rows, dry_run=dry_run):
            console.print(run.line())
    done(f"{len(rows)} playlist(s) mirrored; every `sync {service}` and `sync all` rebuilds them")


@playlists_app.command("unmirror")
def unmirror(
    ctx: typer.Context,
    service: str = typer.Argument(..., help=_SERVICE_HELP, callback=_service),
    names: list[str] = typer.Argument(..., help="Mirrored playlist names, as the service has them"),
    dry_run: bool = DRY_RUN,
) -> None:
    """End the named mirrors; their playlists stay in Navidrome, yours from then on."""
    state: AppState = ctx.obj
    state.dry_run = dry_run
    try:
        gone = remove_mirrors(state.session, service, names)
    except BuildError as exc:
        _refuse(exc)
        return
    for name in gone:
        console.print(f"  [red]-[/red]  {escape(name)} [dim]({service})[/dim]")
    done(f"{len(gone)} mirror(s) ended; their playlists stay in the player")


@playlists_app.callback(invoke_without_command=True)
def _playlists_callback(ctx: typer.Context) -> None:
    """Show help when `playlists` is run without a subcommand."""
    if ctx.invoked_subcommand is None:
        console.print(ctx.get_help())
