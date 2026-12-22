"""The schedule: a thread of the AI server that empties the inbox and rebuilds every mirror each period.

docs/model.md *Mirror*, *Removal*; the period is MIRROR_PERIOD_HOURS. It lives in the server because that is
the one process always running, and it shares the server's write lock, so a run never overlaps an AI edit. Off
unless the period is set. The first run is at the start, so a server restarted more often than the period
still runs them; a failed run is tried again after `RETRY_SECONDS` (the player often starts after the server
at boot).
"""

import threading
from contextlib import AbstractContextManager

from rich.markup import escape
from sqlalchemy import Engine

from airdrome.conf import settings
from airdrome.console import console
from airdrome.library.removal import RemovalError
from airdrome.playlists.inbox import run_trash
from airdrome.playlists.mirrors import RunState, list_mirrors, run_mirrors
from airdrome.subsonic.adapter import SubsonicAdapter
from airdrome.subsonic.client import SubsonicError, client_from_settings, missing_settings

from .session import tool_session


RETRY_SECONDS = 300.0


def problem() -> str | None:
    """Why the schedule cannot run although a period is set; None when it can."""
    if missing := missing_settings():
        return f"MIRROR_PERIOD_HOURS needs {', '.join(missing)} in .env"
    return None


def run_due(engine: Engine, lock: AbstractContextManager) -> bool:
    """Empty the inbox, then run every mirror once; False when it failed and is worth trying again soon.

    The inbox goes first, so a mirror built next already lacks the songs removed. Only what the owner may want
    to know is printed (the service's log): a removal, a change, a stuck mirror, an error.
    """
    try:
        with (
            lock,
            tool_session(engine) as s,
            SubsonicAdapter(s, client_from_settings(), settings.navidrome_music_root) as adapter,
        ):
            for line in run_trash(s, adapter).lines():
                console.print(line)
            for run in run_mirrors(s, adapter, list_mirrors(s)):
                if run.state is not RunState.UNCHANGED:
                    console.print(run.line())
        return True
    except (SubsonicError, RemovalError) as exc:  # their messages never name a credential
        console.print(f"[yellow]mirrors: {escape(str(exc))}[/yellow]")
    except Exception as exc:
        # The schedule must outlive any one run. The type only: a database error's text holds its values.
        console.print(f"[red]mirrors: the run failed ({type(exc).__name__})[/red]")
    return False


def start(engine: Engine, lock: AbstractContextManager, period_hours: float) -> threading.Event:
    """Start the schedule in a daemon thread; setting the returned event stops it after the current run."""
    stop = threading.Event()
    period = period_hours * 3600

    def loop() -> None:
        """Run, then wait for the next time, until stopped."""
        while not stop.is_set():
            ok = run_due(engine, lock)
            stop.wait(period if ok else min(period, RETRY_SECONDS))

    threading.Thread(target=loop, name="mirrors", daemon=True).start()
    return stop
