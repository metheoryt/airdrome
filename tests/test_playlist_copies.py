"""Every export's copy of a source playlist is kept whole, and only the current copy is read (#94).

docs/model.md *Source playlist* is the spec. `store_copy` is what every importer stores a playlist through;
the exports themselves are covered in `test_apple_reimport.py` and `test_spotify_library.py`.
"""

from datetime import UTC, datetime

import pytest
from sqlalchemy import func, select
from sqlalchemy.orm import Session
from test_playlist_names import _members

from airdrome.cloud.sources import (
    PlaylistImport,
    SourcePlaylist,
    SourcePlaylistTrack,
    SourceTrack,
    store_copy,
)
from airdrome.enums import FollowMode, Source
from airdrome.playlists.source_remote import SourcePlaylistRemote
from airdrome.playlists.take import apply_follows, follow_playlists, seen_ids
from airdrome.terminal.status import pipeline_counts

from factories import make_track


JAN = datetime(2026, 1, 1, tzinfo=UTC)
FEB = datetime(2026, 2, 1, tzinfo=UTC)


@pytest.fixture()
def songs(session: Session) -> dict[str, SourceTrack]:
    """Landed Spotify source tracks A, B and C by title."""
    out = {}
    for title in "ABC":
        st = SourceTrack(
            provider=Source.SPOTIFY,
            source_id=f"uri-{title}",
            title=title,
            track_id=make_track(session, title).id,
        )
        session.add(st)
        out[title] = st
    session.flush()
    return out


def _import(
    session: Session,
    songs: dict[str, SourceTrack],
    titles: str,
    modified: datetime | None = None,
    *,
    name: str = "Mix",
    source_id: str = "mix",
) -> PlaylistImport:
    """Store one export's copy of the playlist `source_id` listing `titles`."""
    result = PlaylistImport()
    store_copy(
        session,
        SourcePlaylist(provider=Source.SPOTIFY, source_id=source_id, name=name, date_modified=modified),
        [songs[t] for t in titles],
        result,
    )
    session.expire_all()
    return result


def _copies(session: Session) -> list[str]:
    """The titles of every stored copy, in the order they were stored."""
    rows = session.scalars(select(SourcePlaylist).order_by(SourcePlaylist.id))
    return ["".join(m.track.title for m in sorted(pl.members, key=lambda m: m.position)) for pl in rows]


def _read(session: Session, key: str = "mix") -> tuple[str, str]:
    """The titles the reader gives for a playlist name: (every row of the name, the newest alone)."""
    view = SourcePlaylistRemote(session, "spotify").get(key)
    assert view is not None
    entries, newest = ("".join(e.native[1][-1] for e in part) for part in (view.entries, view.newest))
    return entries, newest


@pytest.mark.parametrize("order", [("ABC", "CA"), ("CA", "ABC")])
def test_both_copies_are_kept_whole_in_either_order(session, songs, order):
    """Two exports are two copies whichever comes first; the later dated one is read."""
    dates = {"ABC": JAN, "CA": FEB}
    for titles in order:
        _import(session, songs, titles, dates[titles])

    assert _copies(session) == list(order)
    assert _read(session) == ("CA", "CA")


def test_the_import_counts_playlists_copies_and_older_ones(session, songs):
    """The summary tells a new playlist, a further copy, and a copy older than the current one apart."""
    first = _import(session, songs, "AB", FEB)
    same = _import(session, songs, "AB", FEB)
    older = _import(session, songs, "A", JAN)

    assert (first.created, first.copies, first.older) == (1, 0, [])
    assert (same.created, same.copies, same.older) == (0, 0, [])
    assert (older.created, older.copies, older.older) == (0, 1, ["Mix"])
    assert older.summary() == "[green]0[/green] new, 1 with another copy (1 not the current copy)"


def test_importing_the_same_exports_again_adds_nothing(session, songs):
    """A folder of several exports, dated and undated, imported again leaves the rows as they are."""
    exports = [("AB", JAN), ("CA", FEB), ("B", FEB), ("AC", None), ("BA", None)]
    for titles, at in exports:
        _import(session, songs, titles, at)
    ids = list(session.scalars(select(SourcePlaylist.id)))
    members = session.scalar(select(func.count()).select_from(SourcePlaylistTrack))
    read = _read(session)

    for titles, at in exports:
        assert _import(session, songs, titles, at).copies == 0

    assert list(session.scalars(select(SourcePlaylist.id))) == ids
    assert session.scalar(select(func.count()).select_from(SourcePlaylistTrack)) == members
    assert _read(session) == read


def test_a_repeated_track_does_not_make_the_same_export_a_new_copy(session, songs):
    """Members keep each track once, so an export with repeats still matches its stored copy."""
    _import(session, songs, "ABAB", JAN)
    assert _import(session, songs, "ABAB", JAN).copies == 0
    assert _copies(session) == ["AB"]


def test_an_undated_playlist_goes_by_its_last_import(session, songs):
    """Liked Songs carries no date: the last import is current, also when it returns to an earlier state."""
    _import(session, songs, "A")
    _import(session, songs, "AB")
    assert _read(session) == ("AB", "AB")

    _import(session, songs, "A")

    assert _read(session) == ("A", "A")
    assert _copies(session) == ["A", "AB"]


def test_an_equal_date_goes_by_the_last_import(session, songs):
    """Spotify dates a playlist to the day: two exports of one day are two copies, the last one current.

    An import without the tracks (`--no-tracks`) is the same case: the full one after it takes over.
    """
    _import(session, songs, "", JAN)
    _import(session, songs, "AB", JAN)

    assert _copies(session) == ["", "AB"]
    assert _read(session) == ("AB", "AB")


def test_an_undated_copy_is_not_current_beside_a_dated_one(session, songs):
    """An undated copy imported later cannot be ordered, so the dated one stays current."""
    _import(session, songs, "A", JAN)
    result = _import(session, songs, "AB")

    assert result.older == ["Mix"]
    assert _read(session) == ("A", "A")


def test_a_renamed_playlist_goes_by_its_new_name_only(session, songs):
    """An Apple playlist keeps its id across a rename: the older copy does not bring the old name back."""
    _import(session, songs, "A", JAN, name="Chill", source_id="PID")
    _import(session, songs, "A", FEB, name="Chill Out", source_id="PID")

    assert set(SourcePlaylistRemote(session, "spotify").playlists()) == {"chill out"}
    assert len(_copies(session)) == 2


@pytest.mark.parametrize("mode", list(FollowMode))
def test_an_older_copy_changes_no_follow(session, songs, mode):
    """B, only in an older export imported late, reaches neither the hub nor the seen set."""
    _import(session, songs, "AC", FEB)
    follow_playlists(session, "spotify", ["Mix"], mode)
    apply_follows(session, ["spotify"])
    before = _members(session, "Mix"), seen_ids(session, "spotify", "mix")

    _import(session, songs, "ABC", JAN)
    apply_follows(session, ["spotify"])

    assert (_members(session, "Mix"), seen_ids(session, "spotify", "mix")) == before


def test_a_tie_between_two_playlists_of_one_name_survives_new_copies(session, songs):
    """Two same-name playlists of one date: the first imported leads, whatever copies follow."""
    _import(session, songs, "A", JAN, source_id="p1")
    _import(session, songs, "B", JAN, source_id="p2")
    assert _read(session) == ("AB", "A")

    _import(session, songs, "BC", FEB, source_id="p2")
    _import(session, songs, "AC", FEB, source_id="p1")

    assert _read(session) == ("ACB", "AC")


def test_status_counts_playlists_not_copies(session, songs):
    """`status` keeps saying how many playlists the sources hold."""
    _import(session, songs, "A", JAN)
    _import(session, songs, "AB", FEB)
    _import(session, songs, "B", FEB, name="Other", source_id="other")

    assert pipeline_counts(session)["imported"]["source_playlists"] == 2
