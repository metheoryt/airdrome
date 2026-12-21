"""The `sync` group: apply followed source playlists, then reconcile with Navidrome.

One subcommand per remote, plus `sync all`. A streaming service (`apple`, `spotify`) is a read-only
source: its *followed* playlists are applied to the hub (new only or mirror, `playlists/take.py`), and
nothing else of it is read. `navidrome` is the read-write player, so any scope that includes it requires
Navidrome stopped (it writes the SQLite DB directly) and uses NAVIDROME_USER. `listenbrainz` pulls new
plays (`scrobbles/pull.py`), the one live source of them. `sync all` pulls ListenBrainz when configured,
applies the sources, then reconciles Navidrome, forcing the playlists a mirror just set. Bare `sync`
prints help.
"""

import contextlib
from collections.abc import Callable
from datetime import UTC, datetime

import typer
from rich.markup import escape

from airdrome.cloud.listenbrainz.api import ListenBrainzClient, ListenBrainzError
from airdrome.conf import settings
from airdrome.console import console, done
from airdrome.navidrome import checkpoint_wal
from airdrome.navidrome.adapter import NavidromeAdapter
from airdrome.playlists import reconcile
from airdrome.playlists.adapter import PlaylistAdapter
from airdrome.playlists.source_remote import SERVICE_PROVIDERS
from airdrome.playlists.take import apply_follows, mirrored_playlist_ids
from airdrome.scrobbles.pull import pull_start, store_listens
from airdrome.subsonic.adapter import SubsonicAdapter
from airdrome.subsonic.client import SubsonicClient, SubsonicError

from .navi import _guard_navidrome_stopped, _require_user
from .options import DRY_RUN, YES
from .state import AppState


sync_app = typer.Typer(
    help="Apply followed source playlists, then reconcile them with Navidrome.",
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
    """Pull new plays when asked, apply the followed playlists of `services`, then reconcile Navidrome."""
    state: AppState = ctx.obj
    state.dry_run = dry_run

    via_api = settings.navidrome_playlists == "subsonic"
    if navidrome and via_api:
        _require_subsonic()
    elif navidrome:
        _require_user()
        _guard_navidrome_stopped(yes)  # writes NV's SQLite DB — refuse while it's running
        checkpoint_wal()

    if listenbrainz:
        if client := _listenbrainz_client():
            _pull_listens(state, client)
        else:
            console.print("[dim]ListenBrainz: LISTENBRAINZ_USER is not set — no plays pulled[/dim]")
    mirrored: set[int] = set()
    if services:
        mirrored = apply_follows(state.session, list(services), dry_run=dry_run)
    if navidrome:
        try:
            with contextlib.ExitStack() as stack:
                nv = stack.enter_context(_player_adapter(state, via_api=via_api))
                # A mirror is forced even by `sync navidrome` alone: its Navidrome edits never flow back in.
                forced = mirrored | mirrored_playlist_ids(state.session)
                reconcile(state.session, [nv], dry_run=dry_run, forced=forced)
        except SubsonicError as exc:  # its message never names a credential
            console.print(f"[red]Navidrome: {escape(str(exc))}[/red]")
            raise typer.Exit(1) from exc


def _require_subsonic() -> None:
    """Exit 1 unless the player's API is configured: its URL, user and password."""
    missing = [
        name
        for name, value in (
            ("NAVIDROME_URL", settings.navidrome_url),
            ("NAVIDROME_USER", settings.navidrome_user),
            ("NAVIDROME_PASSWORD", settings.navidrome_password),
        )
        if not value
    ]
    if missing:
        console.print(f"[bold red]NAVIDROME_PLAYLISTS=subsonic needs {', '.join(missing)} in .env[/bold red]")
        raise typer.Exit(1)


def _player_adapter(state: AppState, *, via_api: bool) -> PlaylistAdapter:
    """The player as NAVIDROME_PLAYLISTS picks: its API (`subsonic`) or its database (`sqlite`)."""
    if not via_api:
        return NavidromeAdapter(state.session, _require_user(), dry_run=state.dry_run)
    assert settings.navidrome_url and settings.navidrome_user and settings.navidrome_password
    client = SubsonicClient(settings.navidrome_url, settings.navidrome_user, settings.navidrome_password)
    return SubsonicAdapter(state.session, client, settings.navidrome_music_root, dry_run=state.dry_run)


def _command(services: tuple[str, ...], navidrome: bool, listenbrainz: bool = False) -> Callable[..., None]:
    """Build a subcommand bound to a fixed set of sources and, optionally, Navidrome."""

    def cmd(ctx: typer.Context, dry_run: bool = DRY_RUN, yes: bool = YES) -> None:
        _run(ctx, services, navidrome, dry_run=dry_run, yes=yes, listenbrainz=listenbrainz)

    return cmd


sync_app.command(
    "all", help="Pull new ListenBrainz plays, apply every followed playlist, then reconcile Navidrome."
)(_command(ALL_SOURCES, navidrome=True, listenbrainz=True))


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


sync_app.command("apple", help="Apply the followed Apple playlists (both Apple exports; read-only).")(
    _command(("apple",), navidrome=False)
)
sync_app.command("spotify", help="Apply the followed Spotify playlists (read-only).")(
    _command(("spotify",), navidrome=False)
)
sync_app.command("navidrome", help="Reconcile the Navidrome backend (Navidrome must be stopped).")(
    _command((), navidrome=True)
)


@sync_app.callback(invoke_without_command=True)
def _sync_callback(ctx: typer.Context) -> None:
    """Show help when `sync` is run without a remote."""
    if ctx.invoked_subcommand is None:
        console.print(ctx.get_help())
