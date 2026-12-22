"""The `sync` group: rebuild the playlist mirrors, then refresh airdrome's copy of the player's playlists.

One subcommand per service, plus `sync all`. A streaming service (`apple`, `spotify`) is a read-only source:
its *mirrors* are rebuilt in the player (`playlists/mirrors.py`), and nothing else of it is read. `navidrome`
acts on the inbox playlist when the player has it (`terminal/trash.py`), and otherwise only reads the player
(`playlists/copy.py`). How the player is reached is `terminal/player.py`. `listenbrainz` pulls new plays
(`scrobbles/pull.py`), the one live source of them. `sync all` pulls ListenBrainz when configured, empties the
inbox, rebuilds every mirror, then refreshes the copy. Bare `sync` prints help.
"""

from collections.abc import Callable
from datetime import UTC, datetime

import typer
from rich.markup import escape

from airdrome.cloud.listenbrainz.api import ListenBrainzClient, ListenBrainzError
from airdrome.conf import settings
from airdrome.console import console, done
from airdrome.playlists.copy import Refreshed, refresh
from airdrome.playlists.mirrors import list_mirrors, run_mirrors
from airdrome.playlists.source_remote import SERVICE_PROVIDERS
from airdrome.scrobbles.pull import pull_start, store_listens

from .options import DRY_RUN
from .player import check_player, open_player
from .state import AppState
from .trash import empty_inbox


sync_app = typer.Typer(
    help="Rebuild the playlist mirrors, then refresh airdrome's copy of Navidrome's playlists.",
    pretty_exceptions_show_locals=False,
)

# `sync all` order: the sources, then the player.
ALL_SOURCES: tuple[str, ...] = tuple(SERVICE_PROVIDERS)


def _listenbrainz_client() -> ListenBrainzClient | None:
    """A client for the configured ListenBrainz account; None when `LISTENBRAINZ_USER` is unset."""
    if not settings.listenbrainz_user:
        return None
    return ListenBrainzClient(settings.listenbrainz_user, settings.listenbrainz_user_token)


def _pull_listens(state: AppState, client: ListenBrainzClient, since: datetime | None = None) -> None:
    """Fetch new listens and store them as plays; exit 1 when the API cannot be read."""
    start = since or pull_start(state.session)
    label = f"after {start:%Y-%m-%d %H:%M} UTC" if start else "all of them"
    try:
        with console.status(f"Fetching ListenBrainz listens ({label})"):
            listens = list(client.listens(start))
    except ListenBrainzError as exc:  # its message never names the token
        console.print(f"[red]{escape(str(exc))}[/red] — nothing was stored")
        raise typer.Exit(1) from exc
    stats = store_listens(state.session, listens)
    done(
        f"ListenBrainz: {stats.fetched} fetched, {stats.stored} new "
        f"([dim]{stats.from_navidrome} from Navidrome[/dim]), {stats.known} already stored; "
        f"{stats.plays} new plays, {stats.unmatched} unmatched alias(es)"
    )


def _report(r: Refreshed) -> None:
    """Print what a refresh changed in the copy, and only that."""
    if r.lost:
        console.print(
            f"[yellow]Navidrome no longer has most of the {r.total} playlists airdrome copied: the copy is "
            "kept as it is. If you deleted them, run `airdrome sync navidrome --replace`[/yellow]"
        )
        return
    for name in r.new:
        console.print(f"  [green]+[/green]  {escape(name)}")
    for old, name in r.renamed:
        console.print(f"  [cyan]~[/cyan]  {escape(old)} → {escape(name)}")
    for name in r.changed:
        console.print(f"  [green]*[/green]  {escape(name)} [dim](tracks)[/dim]")
    for name in r.deleted:
        console.print(f"  [red]-[/red]  {escape(name)} [dim](deleted in Navidrome)[/dim]")
    what = f"{r.touched} change(s)" if r.touched else "nothing changed"
    done(f"{r.total} playlists copied from Navidrome, {what}")


def _run(
    ctx: typer.Context,
    services: tuple[str, ...],
    navidrome: bool,
    *,
    dry_run: bool,
    listenbrainz: bool = False,
    replace: bool = False,
) -> None:
    """Pull new plays when asked, empty the inbox, rebuild the mirrors of `services`, refresh the copy."""
    state: AppState = ctx.obj
    state.dry_run = dry_run

    mirrors = list_mirrors(state.session, list(services))
    to_player = navidrome or bool(mirrors)
    if to_player:
        check_player()

    if listenbrainz:
        if client := _listenbrainz_client():
            _pull_listens(state, client)
        else:
            console.print("[dim]ListenBrainz: LISTENBRAINZ_USER is not set — no plays pulled[/dim]")
    if not to_player:
        done(f"no mirrors from {', '.join(services)}")
        return
    with open_player(state) as player:
        if navidrome:
            empty_inbox(state, player)  # first, so a mirror built next already lacks the songs removed
        for run in run_mirrors(state.session, player, mirrors, dry_run=dry_run):
            console.print(run.line())
        if navidrome:
            _report(refresh(state.session, player, replace=replace))


def _command(services: tuple[str, ...], navidrome: bool, listenbrainz: bool = False) -> Callable[..., None]:
    """Build a subcommand bound to a fixed set of sources and, optionally, Navidrome."""

    def cmd(ctx: typer.Context, dry_run: bool = DRY_RUN) -> None:
        _run(ctx, services, navidrome, dry_run=dry_run, listenbrainz=listenbrainz)

    return cmd


sync_app.command("all", help="Pull new ListenBrainz plays, rebuild every mirror, then refresh the copy.")(
    _command(ALL_SOURCES, navidrome=True, listenbrainz=True)
)


@sync_app.command("listenbrainz")
def sync_listenbrainz(
    ctx: typer.Context,
    since: datetime | None = typer.Option(
        None,
        "--since",
        formats=["%Y-%m-%d", "%Y-%m-%dT%H:%M:%S"],
        help="Fetch listens after this UTC date instead of a few days before the newest stored one.",
    ),
    dry_run: bool = DRY_RUN,
) -> None:
    """Pull new listens from the ListenBrainz API into plays (Navidrome may keep running)."""
    state: AppState = ctx.obj
    state.dry_run = dry_run
    client = _listenbrainz_client()
    if client is None:
        console.print("[red]Set LISTENBRAINZ_USER (and LISTENBRAINZ_USER_TOKEN) in .env first[/red]")
        raise typer.Exit(1)
    _pull_listens(state, client, since.replace(tzinfo=UTC) if since else None)


sync_app.command("apple", help="Rebuild the mirrors of Apple playlists in the player (both Apple exports).")(
    _command(("apple",), navidrome=False)
)
sync_app.command("spotify", help="Rebuild the mirrors of Spotify playlists in the player.")(
    _command(("spotify",), navidrome=False)
)


@sync_app.command("navidrome")
def sync_navidrome(
    ctx: typer.Context,
    replace: bool = typer.Option(
        False,
        "--replace",
        help="Take Navidrome's playlists even when most of the copied ones are gone there.",
    ),
    dry_run: bool = DRY_RUN,
) -> None:
    """Refresh airdrome's copy of Navidrome's playlists."""
    _run(ctx, (), True, dry_run=dry_run, replace=replace)


@sync_app.callback(invoke_without_command=True)
def _sync_callback(ctx: typer.Context) -> None:
    """Show help when `sync` is run without a remote."""
    if ctx.invoked_subcommand is None:
        console.print(ctx.get_help())
