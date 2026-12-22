"""Reaching the library player from a command: its settings checked, then its playlist adapter opened.

Every command that writes a playlist into the player goes through here: `sync`, `playlists import` /
`mirror` and `gaps playlist`. NAVIDROME_PLAYLISTS picks the way in: `sqlite` writes Navidrome's database, so
Navidrome must be stopped; `subsonic` talks to the running player.
"""

from collections.abc import Generator
from contextlib import contextmanager

import typer
from rich.markup import escape

from airdrome.conf import settings
from airdrome.console import console
from airdrome.navidrome import checkpoint_wal
from airdrome.navidrome.adapter import NavidromeAdapter
from airdrome.playlists.adapter import PlaylistAdapter
from airdrome.subsonic.adapter import SubsonicAdapter
from airdrome.subsonic.client import SubsonicError, client_from_settings, missing_settings

from .navi import _guard_navidrome_stopped, _require_user
from .state import AppState


def check_player(yes: bool) -> None:
    """Exit 1 unless the player can be written: its API is set up, or it is stopped (`yes`: no prompt)."""
    if settings.navidrome_playlists == "subsonic":
        if missing := missing_settings():
            console.print(
                f"[bold red]NAVIDROME_PLAYLISTS=subsonic needs {', '.join(missing)} in .env[/bold red]"
            )
            raise typer.Exit(1)
        return
    _require_user()
    _guard_navidrome_stopped(yes)  # writes NV's SQLite DB — refuse while it's running
    checkpoint_wal()


@contextmanager
def open_player(state: AppState) -> Generator[PlaylistAdapter]:
    """The player's playlist adapter, after `check_player`; exit 1 when the player fails."""
    adapter: PlaylistAdapter
    if settings.navidrome_playlists == "subsonic":
        adapter = SubsonicAdapter(
            state.session, client_from_settings(), settings.navidrome_music_root, dry_run=state.dry_run
        )
    else:
        adapter = NavidromeAdapter(state.session, _require_user(), dry_run=state.dry_run)
    try:
        with adapter:
            yield adapter
    except SubsonicError as exc:  # its message never names a credential
        console.print(f"[red]Navidrome: {escape(str(exc))}[/red]")
        raise typer.Exit(1) from exc
