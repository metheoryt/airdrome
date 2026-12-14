"""Feeding the running Picard: `picard -e LOAD <item>...` (#66).

Picard 3 forwards `-e` commands to its running instance over its own pipe and exits; each argument after
`LOAD` is queued as one load (a path, or `mbid://release/<id>`). With no Picard running, the same command
starts it with those loads, and that process is the GUI — so it is spawned detached, never waited on.
"""

import subprocess
from collections.abc import Callable, Iterable
from pathlib import Path

from airdrome.conf import settings


type Spawn = Callable[..., object]


def load_command(release_mbids: Iterable[str], paths: Iterable[Path]) -> list[str]:
    """The argv loading each release (so its tracklist shows) and then the files placed onto it."""
    items = [f"mbid://release/{m}" for m in release_mbids] + [str(p) for p in paths]
    return [settings.picard_bin, "-e", "LOAD", *items]


def send(argv: list[str], spawn: Spawn = subprocess.Popen) -> None:
    """Start `argv` detached from this process, its output dropped; never waits for it."""
    spawn(
        argv,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
