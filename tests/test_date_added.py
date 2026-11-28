"""A track's date added is the earliest evidence of it: sources, files, first play, within 1990..now."""

import os
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy.orm import Session
from typer.testing import CliRunner

from airdrome.cloud.sources import SourceTrack
from airdrome.conf import settings
from airdrome.enums import Source
from airdrome.library.dates import earliest_evidence, file_dates, refresh_date_added
from airdrome.library.edits import bind_aliases
from airdrome.library.organize import FileOrganizer
from airdrome.models import Track, TrackAlias, TrackAliasScrobble, TrackFile, TrackGroup, TrackPlay
from airdrome.terminal.app import app
from tests.factories import make_track


D1985 = datetime(1985, 6, 1, tzinfo=UTC)
D2010 = datetime(2010, 3, 1, tzinfo=UTC)
D2012 = datetime(2012, 5, 1, tzinfo=UTC)
D2015 = datetime(2015, 7, 1, tzinfo=UTC)
D2020 = datetime(2020, 1, 1, tzinfo=UTC)


@pytest.fixture()
def lib_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """An empty library root; `settings.library_dir` points at it so no test reads the live one."""
    d = tmp_path / "lib"
    d.mkdir()
    monkeypatch.setattr(settings, "library_dir", d)
    return d


def _file(tmp_path: Path, name: str, mtime: datetime) -> Path:
    """A file on disk whose mtime is `mtime` (its Linux ctime stays at now)."""
    p = tmp_path / name
    p.write_bytes(b"\x00" * 16)
    os.utime(p, (mtime.timestamp(), mtime.timestamp()))
    return p


def _bind_file(s: Session, track: Track, path: Path, **kw: object) -> TrackFile:
    """A TrackFile row for `path`, bound to `track`."""
    tf = TrackFile(source_path=path, track=track, **kw)
    s.add(tf)
    s.flush()
    return tf


def _source(s: Session, track: Track, added: datetime | None, sid: str = "1") -> SourceTrack:
    """An Apple XML source track bound to `track`, dated `added`."""
    st = SourceTrack(
        provider=Source.APPLE_XML, source_id=sid, title=track.title, date_added=added, track=track
    )
    s.add(st)
    s.flush()
    return st


def _play(s: Session, track: Track, at: datetime) -> None:
    """One play of `track` at `at`."""
    s.add(TrackPlay(track=track, played_at=at, platform=Source.LASTFM))
    s.flush()


# ── file_dates ──────────────────────────────────────────────────────────────────


def test_file_dates_takes_the_older_mtime(tmp_path: Path) -> None:
    """An old mtime beats the (now) inode-change time."""
    assert file_dates(_file(tmp_path, "a.mp3", D2012)) == D2012


@pytest.mark.parametrize("mtime", [D1985, datetime.now(UTC) + timedelta(days=400)])
def test_file_dates_drops_an_out_of_window_mtime(tmp_path: Path, mtime: datetime) -> None:
    """An mtime before 1990 or in the future is no evidence; the ctime (now) is what remains."""
    got = file_dates(_file(tmp_path, "a.mp3", mtime))
    assert got is not None
    assert datetime.now(UTC) - got < timedelta(minutes=5)


def test_file_dates_of_a_missing_file_is_none(tmp_path: Path) -> None:
    """An unreadable path gives no evidence rather than raising."""
    assert file_dates(tmp_path / "gone.mp3") is None


# ── refresh_date_added ──────────────────────────────────────────────────────────


def test_older_file_beats_source_date(session, tmp_path: Path, lib_dir: Path) -> None:
    """A source dated 2015 and a bound file modified in 2012: the track is from 2012."""
    t = make_track(session, title="Song", date_added=D2015)
    _source(session, t, D2015)
    _bind_file(session, t, _file(tmp_path, "a.mp3", D2012))

    assert refresh_date_added(session) == 1
    assert t.date_added == D2012


def test_organized_copy_counts_as_evidence(session, tmp_path: Path, lib_dir: Path) -> None:
    """The library copy is read too: it is all that is left once the source folder is gone."""
    t = make_track(session, title="Song", date_added=D2015)
    rel = Path("Library/a.mp3")
    rel_abs = lib_dir / rel
    rel_abs.parent.mkdir()
    _file(lib_dir / "Library", "a.mp3", D2012)
    _bind_file(session, t, tmp_path / "gone.mp3", library_path=rel)

    assert earliest_evidence(t) == D2012
    refresh_date_added(session)
    assert t.date_added == D2012


def test_first_play_beats_source_date(session, lib_dir: Path) -> None:
    """A first play in 2010 and a source dated 2015: 2010."""
    t = make_track(session, title="Song", date_added=D2015)
    _source(session, t, D2015)
    _play(session, t, D2010)
    _play(session, t, D2012)

    refresh_date_added(session)
    assert t.date_added == D2010


def test_out_of_window_evidence_is_ignored(session, tmp_path: Path, lib_dir: Path) -> None:
    """A 1985 file, a 1904 source and a 1970 play all drop out; the 2015 source wins."""
    t = make_track(session, title="Song", date_added=D2020)
    _source(session, t, D2015, sid="1")
    _source(session, t, datetime(1904, 1, 1, tzinfo=UTC), sid="2")
    _play(session, t, datetime(1970, 1, 1, tzinfo=UTC))
    _bind_file(session, t, _file(tmp_path, "a.mp3", D1985))

    refresh_date_added(session)
    assert t.date_added == D2015


def test_future_file_is_ignored(session, tmp_path: Path, lib_dir: Path) -> None:
    """A file modified in the future leaves the other evidence to win."""
    t = make_track(session, title="Song", date_added=D2020)
    _play(session, t, D2015)
    _bind_file(session, t, _file(tmp_path, "a.mp3", datetime.now(UTC) + timedelta(days=400)))

    refresh_date_added(session)
    assert t.date_added == D2015


def test_no_evidence_leaves_the_date(session, lib_dir: Path) -> None:
    """A track with no source, file or play keeps its stored date."""
    t = make_track(session, title="Song", date_added=D2015)

    assert refresh_date_added(session) == 0
    assert t.date_added == D2015


def test_later_evidence_never_raises_the_date(session, lib_dir: Path) -> None:
    """Lower-only: a play after the stored date changes nothing."""
    t = make_track(session, title="Song", date_added=D2010)
    _play(session, t, D2015)

    assert refresh_date_added(session) == 0
    assert t.date_added == D2010


def test_refresh_is_scoped_to_the_given_tracks(session, lib_dir: Path) -> None:
    """`track_ids` limits the refresh; an empty list does nothing."""
    a = make_track(session, title="A", date_added=D2020)
    b = make_track(session, title="B", date_added=D2020)
    _play(session, a, D2010)
    _play(session, b, D2010)

    assert refresh_date_added(session, []) == 0
    assert refresh_date_added(session, [a.id]) == 1
    assert (a.date_added, b.date_added) == (D2010, D2020)


def test_group_takes_the_earliest_member(session) -> None:
    """`TrackGroup.date_added` is its earliest member's date."""
    canon = make_track(session, title="Song", date_added=D2015)
    make_track(session, title="Song", album="Other", date_added=D2010, canon_id=canon.id)
    session.refresh(canon)

    assert TrackGroup.of(canon).date_added == D2010


def test_bind_aliases_lowers_the_date(session, lib_dir: Path) -> None:
    """A hand-bound alias's first scrobble is evidence."""
    t = make_track(session, title="Song", artist="A", date_added=D2015)
    alias = TrackAlias(title="Song", artist="A", album="")
    session.add(alias)
    session.flush()
    session.add(TrackAliasScrobble(alias_id=alias.id, date=D2010, platform=Source.LASTFM))
    session.flush()

    bind_aliases(session, [alias.id], t.id)
    assert t.date_added == D2010


# ── organize keeps mtime ────────────────────────────────────────────────────────


def test_organized_copy_keeps_the_source_mtime(session, tmp_path: Path) -> None:
    """Copy mode copies with metadata, so the library copy's mtime is the source's."""
    src = _file(tmp_path, "a.mp3", D2012)
    t = make_track(session, title="Song", artist="A", album="B")
    tf = _bind_file(session, t, src, bitrate=320000)
    dst_dir = tmp_path / "library"
    dst_dir.mkdir()

    FileOrganizer(dst_dir=dst_dir, copy=True).organize(session)

    assert tf.library_path is not None
    assert (dst_dir / tf.library_path).stat().st_mtime == src.stat().st_mtime


# ── land ────────────────────────────────────────────────────────────────────────


@pytest.fixture()
def cli(session: Session, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Callable[..., str]:
    """Run the CLI on the test session; return its output, failing on a non-zero exit."""
    monkeypatch.setattr("airdrome.terminal.app.upgrade_to_head", lambda: None)
    monkeypatch.setattr("airdrome.terminal.app.Session", lambda *a, **k: session)
    monkeypatch.setattr(settings, "duplicates_filepath", tmp_path / "mirror" / "duplicates.json")

    def run(*args: str) -> str:
        result = CliRunner().invoke(app, list(args))
        assert result.exit_code == 0, result.output
        return result.output

    return run


def test_land_moves_dates_once(cli, session, tmp_path: Path, lib_dir: Path) -> None:
    """`land` lowers the date to the file's in step 5; a second run changes nothing."""
    t = make_track(session, title="Song", date_added=D2015)
    _source(session, t, D2015)
    _bind_file(session, t, _file(tmp_path, "a.mp3", D2012))
    session.commit()
    track_id = t.id

    assert "1 dates moved earlier" in cli("land")
    # The command's close hook closed the shared session, detaching `t`: read the row back.
    assert session.get(Track, track_id).date_added == D2012
    assert "0 dates moved earlier" in cli("land")
