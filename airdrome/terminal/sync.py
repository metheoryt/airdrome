"""The `sync` group: apply followed source playlists, then reconcile with Navidrome.

One subcommand per remote, plus `sync all`. A streaming service (`apple`, `spotify`) is a read-only
source: its *followed* playlists are applied to the hub (new only or mirror, `playlists/take.py`), and
nothing else of it is read. `navidrome` is the read-write player, so any scope that includes it requires
Navidrome stopped (it writes the SQLite DB directly) and uses NAVIDROME_USER. `sync all` applies the
sources first, then reconciles Navidrome, forcing the playlists a mirror just set. Bare `sync` prints help.
"""

import contextlib
from collections.abc import Callable

import typer

from airdrome.console import console
from airdrome.navidrome import checkpoint_wal
from airdrome.navidrome.adapter import NavidromeAdapter
from airdrome.playlists import reconcile
from airdrome.playlists.source_remote import SERVICE_PROVIDERS
from airdrome.playlists.take import apply_follows, mirrored_playlist_ids

from . import pipeline
from .navi import _guard_navidrome_stopped, _require_user
from .options import DRY_RUN, YES
from .state import AppState


sync_app = typer.Typer(
    help="Apply followed source playlists, then reconcile them with Navidrome.",
    pretty_exceptions_show_locals=False,
)

# `sync all` order: the sources, then the player.
ALL_SOURCES: tuple[str, ...] = tuple(SERVICE_PROVIDERS)


def _run(ctx: typer.Context, services: tuple[str, ...], navidrome: bool, *, dry_run: bool, yes: bool) -> None:
    """Apply the followed playlists of `services`, then reconcile Navidrome when it is in scope."""
    state: AppState = ctx.obj
    state.dry_run = dry_run

    if navidrome:
        _require_user()
        _guard_navidrome_stopped(yes)  # writes NV's SQLite DB — refuse while it's running
        checkpoint_wal()

    # Follows and seen sets live only in the mirror after a rebuild: a sync that grows a seen set first
    # would overwrite the file without them, and `sync navidrome` would merge a mirror it must force.
    pipeline.restore_or_exit(state)
    mirrored: set[int] = set()
    if services:
        mirrored = apply_follows(state.session, list(services), dry_run=dry_run)
    if navidrome:
        with contextlib.ExitStack() as stack:
            nv = stack.enter_context(NavidromeAdapter(state.session, _require_user(), dry_run=state.dry_run))
            # A mirror is forced even by `sync navidrome` alone: its Navidrome edits never flow back in.
            forced = mirrored | mirrored_playlist_ids(state.session)
            reconcile(state.session, [nv], dry_run=dry_run, forced=forced)


def _command(services: tuple[str, ...], navidrome: bool) -> Callable[..., None]:
    """Build a subcommand bound to a fixed set of sources and, optionally, Navidrome."""

    def cmd(ctx: typer.Context, dry_run: bool = DRY_RUN, yes: bool = YES) -> None:
        _run(ctx, services, navidrome, dry_run=dry_run, yes=yes)

    return cmd


sync_app.command("all", help="Apply every followed playlist, then reconcile Navidrome.")(
    _command(ALL_SOURCES, navidrome=True)
)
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
