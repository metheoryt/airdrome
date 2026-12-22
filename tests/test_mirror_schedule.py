"""The mirrors' schedule in the AI server (#95): each period every mirror is rebuilt, whatever one run did.

The player is a fake Navidrome over the test's file, reached through its API as in life. Runs commit for
real, so the database is emptied after each test.
"""

import threading
from collections.abc import Callable, Iterator
from datetime import UTC, datetime

import pytest
from pydantic import SecretStr, ValidationError
from sqlalchemy import Engine, text
from sqlalchemy.orm import Session
from typer.testing import CliRunner

from airdrome.cloud.sources import SourcePlaylist, SourcePlaylistTrack, SourceTrack
from airdrome.conf import Settings, settings
from airdrome.enums import DecisionOrigin, Source
from airdrome.library import QUARANTINE_SUBDIR
from airdrome.mcpserver import schedule
from airdrome.models import AirdromeBase, PlaylistMirror
from airdrome.playlists.inbox import TRASH
from airdrome.playlists.mirrors import list_mirrors
from airdrome.terminal.app import app
from tests.subsonic_fake import PASSWORD, ROOT, FakeSubsonic, NavidromeStore
from tests.test_playlist_names import _nv_playlist, _nv_state, _track


@pytest.fixture()
def library(test_engine: Engine, nv: Session) -> Iterator[Engine]:
    """A committed library with one Spotify playlist "Road" of tracks A and B, mirrored, never built."""
    assert test_engine.url.database.endswith("_test")
    with Session(test_engine) as s:
        pl = SourcePlaylist(provider=Source.SPOTIFY, source_id="road", name="Road", folder=False)
        s.add(pl)
        s.flush()
        for pos, title in enumerate("AB", start=1):
            st = SourceTrack(
                provider=Source.SPOTIFY, source_id=title, title=title, track_id=_track(s, nv, title).id
            )
            s.add(st)
            s.flush()
            s.add(SourcePlaylistTrack(playlist_id=pl.id, track_id=st.id, position=pos))
        s.add(
            PlaylistMirror(
                service="spotify",
                name_key="road",
                name="Road",
                decided_at=datetime.now(UTC),
                origin=DecisionOrigin.CLI,
            )
        )
        s.commit()
    yield test_engine
    names = ", ".join(f'"{t.name}"' for t in AirdromeBase.metadata.sorted_tables)
    with test_engine.begin() as conn:
        conn.execute(text(f"TRUNCATE {names} RESTART IDENTITY CASCADE"))


@pytest.fixture()
def player_api(nv: Session, monkeypatch: pytest.MonkeyPatch) -> Iterator[FakeSubsonic]:
    """The fake player, configured as the live one."""
    with FakeSubsonic(NavidromeStore(nv.get_bind())).serve() as fake:
        monkeypatch.setattr(settings, "navidrome_url", fake.url)
        monkeypatch.setattr(settings, "navidrome_user", "owner")
        monkeypatch.setattr(settings, "navidrome_password", SecretStr(PASSWORD))
        monkeypatch.setattr(settings, "navidrome_music_root", ROOT)
        yield fake


def _script(monkeypatch: pytest.MonkeyPatch, results: list[bool]) -> tuple[Callable[..., bool], list[float]]:
    """Replace a run by one answering `results` in turn, and time by the list of waits asked for."""
    waits: list[float] = []
    left = list(results)

    class Clock(threading.Event):
        """An event whose wait returns at once, noting how long it was asked to; set after the last run."""

        def wait(self, timeout: float | None = None) -> bool:
            waits.append(timeout)
            if not left:
                self.set()
            return self.is_set()

    monkeypatch.setattr(schedule, "threading", type("T", (), {"Event": Clock, "Thread": threading.Thread}))
    return lambda _engine, _lock: left.pop(0), waits


def test_a_run_builds_every_mirror_and_the_next_changes_nothing(library, nv, player_api, capsys):
    """The owner did nothing: the playlist appears, is saved with its id, and is only written on a change."""
    assert schedule.run_due(library, threading.Lock())
    assert _nv_state(nv) == {"🛬 Road": ["mf-A", "mf-B"]}
    assert "🛬 Road" in capsys.readouterr().out
    with Session(library) as s:
        assert list_mirrors(s)[0].player_id is not None

    writes = list(player_api.writes)
    assert schedule.run_due(library, threading.Lock())
    assert player_api.writes == writes
    assert capsys.readouterr().out == ""


def test_a_run_waits_for_an_edit_in_progress(library, nv, player_api):
    """The run shares the server's write lock: nothing is written until the edit lets it go."""
    lock = threading.Lock()
    lock.acquire()
    run = threading.Thread(target=schedule.run_due, args=(library, lock), daemon=True)
    run.start()
    run.join(0.3)
    assert run.is_alive() and player_api.calls == []
    lock.release()
    run.join(20)
    assert _nv_state(nv) == {"🛬 Road": ["mf-A", "mf-B"]}


def test_an_unreachable_player_is_retried_soon_and_ends_nothing(library, player_api, monkeypatch, capsys):
    """The player down (it often starts after the server): said without the password, and the mirror stays."""
    monkeypatch.setattr(settings, "navidrome_url", "http://127.0.0.1:1")
    assert schedule.run_due(library, threading.Lock()) is False
    out = capsys.readouterr().out
    assert "cannot reach" in out and PASSWORD not in out
    with Session(library) as s:
        assert [m.name for m in list_mirrors(s)] == ["Road"]


def test_an_unexpected_error_does_not_end_the_schedule(library, player_api, monkeypatch, capsys):
    """Any other failure is named by its type alone (its text may hold values), and reported as failed."""

    def broken(*_args: object) -> None:
        raise RuntimeError("row values here")

    monkeypatch.setattr(schedule, "run_mirrors", broken)
    assert schedule.run_due(library, threading.Lock()) is False
    out = capsys.readouterr().out
    assert "RuntimeError" in out and "row values" not in out


def test_no_mirror_and_no_inbox_writes_nothing(library, player_api, capsys):
    """Nothing mirrored and no inbox made: the run only reads the player, and never makes the inbox."""
    with Session(library) as s:
        s.execute(text("delete from playlistmirror"))
        s.commit()
    assert schedule.run_due(library, threading.Lock())
    assert player_api.writes == []
    assert capsys.readouterr().out == ""


def test_a_run_empties_the_inbox_with_no_mirror(library, nv, player_api, tmp_path, monkeypatch, capsys):
    """The owner's mark is acted on by the schedule alone, once the inbox exists."""
    monkeypatch.setattr(settings, "library_dir", tmp_path)
    song = tmp_path / "Library/Artist/Album/A.mp3"
    song.parent.mkdir(parents=True)
    song.write_bytes(b"A")
    with Session(library) as s:
        s.execute(text("delete from playlistmirror"))
        s.commit()
    _nv_playlist(nv, "in", TRASH, ["A"])

    assert schedule.run_due(library, threading.Lock())

    assert _nv_state(nv) == {TRASH: []}
    assert not song.exists()
    assert (tmp_path / QUARANTINE_SUBDIR / "Library/Artist/Album/A.mp3").read_bytes() == b"A"
    assert "A" in capsys.readouterr().out


def test_the_schedule_runs_at_the_start_then_each_period(monkeypatch):
    """First at once, then after the period; a failed run is tried again after the short wait."""
    run, waits = _script(monkeypatch, [True, False, True])
    monkeypatch.setattr(schedule, "run_due", run)
    stop = schedule.start(None, threading.Lock(), 24)
    for t in threading.enumerate():
        if t.name == "mirrors":
            t.join(5)
    assert stop.is_set()
    assert waits == [86400, schedule.RETRY_SECONDS, 86400]


def test_the_period_is_off_by_default_and_positive():
    """Unset, nothing runs on its own; zero or less is refused at startup."""
    assert Settings.model_fields["mirror_period_hours"].default is None
    with pytest.raises(ValidationError, match="mirror_period_hours"):
        Settings(mirror_period_hours=0)


@pytest.mark.parametrize(
    ("period", "url", "started"),
    [(None, True, False), (12.0, False, False), (12.0, True, True)],
)
def test_the_server_starts_the_schedule_only_when_it_can_run(monkeypatch, player_api, period, url, started):
    """`airdrome mcp`: no period, no schedule; a period with no player set up, a note and no schedule."""
    calls: list[float] = []
    monkeypatch.setattr("airdrome.terminal.mcp.schedule.start", lambda _e, _l, hours: calls.append(hours))
    monkeypatch.setattr("airdrome.terminal.mcp.uvicorn.run", lambda *a, **k: None)
    monkeypatch.setattr("airdrome.terminal.mcp.schema_state", lambda: "head")
    monkeypatch.setattr(settings, "airdrome_mcp_token", SecretStr("t" * 43))
    monkeypatch.setattr(settings, "mirror_period_hours", period)
    if not url:
        monkeypatch.setattr(settings, "navidrome_url", None)

    result = CliRunner().invoke(app, ["mcp"])

    assert result.exit_code == 0, result.output
    assert calls == ([12.0] if started else [])
    assert ("no mirror schedule" in result.output) == (period is not None and not started)
