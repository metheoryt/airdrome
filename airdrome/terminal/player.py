"""Reaching the library player's playlists from a command: its API settings checked, then the adapter opened.

Every command that reads or writes a playlist in the player goes through here: `sync`, `playlists import` /
`mirror` and `gaps playlist`. The player keeps running; only `navi push` needs it stopped.
"""

from collections.abc import Generator
from contextlib import contextmanager

import typer
from rich.markup import escape

from airdrome.conf import settings
from airdrome.console import console
from airdrome.playlists.adapter import PlaylistAdapter
from airdrome.subsonic.adapter import SubsonicAdapter
from airdrome.subsonic.client import SubsonicError, client_from_settings, missing_settings

from .state import AppState


def check_player() -> None:
    """Exit 1 unless the player's API is set up."""
    if missing := missing_settings():
        console.print(f"[bold red]Playlists need {', '.join(missing)} in .env[/bold red]")
        raise typer.Exit(1)


@contextmanager
def open_player(state: AppState) -> Generator[PlaylistAdapter]:
    """The player's playlist adapter, after `check_player`; exit 1 when the player fails."""
    try:
        with SubsonicAdapter(
            state.session, client_from_settings(), settings.navidrome_music_root, dry_run=state.dry_run
        ) as adapter:
            yield adapter
    except SubsonicError as exc:  # its message never names a credential
        console.print(f"[red]Navidrome: {escape(str(exc))}[/red]")
        raise typer.Exit(1) from exc
