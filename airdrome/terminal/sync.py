"""The `sync` group: rebuild the playlist mirrors, then reconcile with Navidrome.

One subcommand per remote, plus `sync all`. A streaming service (`apple`, `spotify`) is a read-only source:
its *mirrors* are rebuilt in the player (`playlists/mirrors.py`), and nothing else of it is read. `navidrome`
is the read-write player. How the player is reached, and whether it must be stopped, is `terminal/player.py`.
`listenbrainz` pulls new plays (`scrobbles/pull.py`), the one live source of them. `sync all` pulls
ListenBrainz when configured, rebuilds every mirror, then reconciles Navidrome. Bare `sync` prints help.
"""

from collections.abc import Callable
from datetime import UTC, datetime

import typer
from rich.markup import escape

from airdrome.cloud.listenbrainz.api import ListenBrainzClient, ListenBrainzError
from airdrome.conf import settings
from airdrome.console import console, done
from airdrome.playlists import reconcile
from airdrome.playlists.mirrors import list_mirrors, run_mirrors
from airdrome.playlists.source_remote import SERVICE_PROVIDERS
from airdrome.scrobbles.pull import pull_start, store_listens

from .options import DRY_RUN, YES
from .player import check_player, open_player
from .state import AppState


sync_app = typer.Typer(
    help="Rebuild the playlist mirrors, then reconcile playlists with Navidrome.",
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


def _run(
    ctx: typer.Context,
    services: tuple[str, ...],
    navidrome: bool,
    *,
    dry_run: bool,
    yes: bool,
    listenbrainz: bool = False,
) -> None:
    """Pull new plays when asked, rebuild the mirrors of `services`, then reconcile Navidrome."""
    state: AppState = ctx.obj
    state.dry_run = dry_run

    mirrors = list_mirrors(state.session, list(services))
    to_player = navidrome or bool(mirrors)
    if to_player:
        check_player(yes)

    if listenbrainz:
        if client := _listenbrainz_client():
            _pull_listens(state, client)
        else:
            console.print("[dim]ListenBrainz: LISTENBRAINZ_USER is not set — no plays pulled[/dim]")
    if not to_player:
        done(f"no mirrors from {', '.join(services)}")
        return
    with open_player(state) as player:
        for run in run_mirrors(state.session, player, mirrors, dry_run=dry_run):
            console.print(run.line())
        if navidrome:
            reconcile(state.session, [player], dry_run=dry_run)


def _command(services: tuple[str, ...], navidrome: bool, listenbrainz: bool = False) -> Callable[..., None]:
    """Build a subcommand bound to a fixed set of sources and, optionally, Navidrome."""

    def cmd(ctx: typer.Context, dry_run: bool = DRY_RUN, yes: bool = YES) -> None:
        _run(ctx, services, navidrome, dry_run=dry_run, yes=yes, listenbrainz=listenbrainz)

    return cmd


sync_app.command("all", help="Pull new ListenBrainz plays, rebuild every mirror, then reconcile Navidrome.")(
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
sync_app.command("navidrome", help="Reconcile playlists with Navidrome.")(_command((), navidrome=True))


@sync_app.callback(invoke_without_command=True)
def _sync_callback(ctx: typer.Context) -> None:
    """Show help when `sync` is run without a remote."""
    if ctx.invoked_subcommand is None:
        console.print(ctx.get_help())
