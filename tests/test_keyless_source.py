"""A source that does not know the album artist joins the one track of its title, artist and album.

docs/model.md *Track*. The Spotify export has no album artist, so its saved track used to make a second
Track keyed `(title, artist, album, NULL)` beside the file's `(…, "J. Cole")`, and nothing grouped them.
Every test drives a whole `do_unify` (the `land` step), since the order of its stages is the point.
"""

from itertools import count
from pathlib import Path

import pytest
from sqlalchemy import func, select

from airdrome.cloud.sources import SourcePlaylist, SourcePlaylistTrack, SourceTrack
from airdrome.enums import Source
from airdrome.library.unify import do_unify, unify_keyless_source_tracks
from airdrome.models import Track, TrackFile
from airdrome.playlists.source_remote import SourcePlaylistRemote


SONG = {"title": "No Role Modelz", "artist": "J. Cole", "album": "2014 Forest Hills Drive"}
_ids = count(1)


@pytest.fixture(autouse=True)
def _no_fpcalc(monkeypatch: pytest.MonkeyPatch) -> None:
    """The files below do not exist on disk, so stage 3 must never try to fingerprint one."""
    monkeypatch.setattr("airdrome.library.fingerprint.compute", lambda _p: pytest.fail("fpcalc called"))


def _file(s, **tags: str | None) -> TrackFile:
    """An unbound, imported file with these tags (its path does not exist: no fingerprint, no dates)."""
    tf = TrackFile(source_path=Path(f"/music/missing/{next(_ids)}.mp3"), **tags)
    s.add(tf)
    s.flush()
    return tf


def _spotify(s, **fields: object) -> SourceTrack:
    """A Spotify saved track: no album artist, as the export has none."""
    st = SourceTrack(provider=Source.SPOTIFY, source_id=f"spotify:track:{next(_ids):022d}", **fields)
    s.add(st)
    s.flush()
    return st


def _liked(s, *members: SourceTrack) -> None:
    """The synthetic "Liked Songs" playlist of the Spotify export, listing ``members`` in order."""
    pl = SourcePlaylist(provider=Source.SPOTIFY, source_id="liked", name="Liked Songs")
    s.add(pl)
    s.flush()
    for pos, st in enumerate(members, start=1):
        s.add(SourcePlaylistTrack(playlist_id=pl.id, track_id=st.id, position=pos))
    s.flush()


def _liked_tracks(s) -> list[int | None]:
    """The canonical tracks Liked Songs resolves to, as `sync spotify` would read them."""
    view = SourcePlaylistRemote(s, "spotify").get("liked songs")
    assert view is not None
    return [e.track_id for e in view.entries]


def _track_count(s) -> int:
    """How many Track rows exist."""
    return s.scalar(select(func.count()).select_from(Track))


@pytest.mark.parametrize("spotify_first", [True, False], ids=["spotify-first", "file-first"])
def test_saved_track_joins_the_file_track_in_either_import_order(session, spotify_first: bool) -> None:
    """One land makes one Track whichever was imported first, and Liked Songs resolves to it."""
    if spotify_first:
        st = _spotify(session, **SONG, duration_ms=212_000)
        tf = _file(session, **SONG, album_artist="J. Cole")
    else:
        tf = _file(session, **SONG, album_artist="J. Cole")
        st = _spotify(session, **SONG, duration_ms=212_000)
    _liked(session, st)

    do_unify(session)

    assert _track_count(session) == 1
    assert st.track_id == tf.track_id is not None
    assert tf.track.album_artist == "J. Cole"  # the key stays the file's: nothing is re-keyed
    assert tf.track.duration == 212  # backfilled from the source, as a source row always does
    assert _liked_tracks(session) == [tf.track_id]


def test_several_candidates_make_no_guess(session) -> None:
    """Two tracks of that title, artist and album: the source row gets its own track, without album artist."""
    a = _file(session, **SONG, album_artist="J. Cole")
    b = _file(session, **SONG, album_artist="Dreamville")
    st = _spotify(session, **SONG)
    _liked(session, st)

    do_unify(session)

    assert a.track_id != b.track_id
    assert st.track_id not in {a.track_id, b.track_id}
    assert st.track.album_artist is None
    assert _liked_tracks(session) == [st.track_id]


def test_no_candidate_creates_one_track_that_later_rows_of_the_song_share(session) -> None:
    """With no track of the song the first row creates one; a second row of it then has exactly one."""
    first = _spotify(session, **SONG)
    second = _spotify(session, **SONG)

    stats = unify_keyless_source_tracks(session)

    assert first.track_id == second.track_id is not None
    assert first.track.album_artist is None
    assert (stats["created"], stats["joined"], stats["unsure"]) == (1, 1, 0)


def test_match_is_exact_and_ignores_versions(session) -> None:
    """Keys stay raw (case differs: no join), and a labeled version track is not a candidate."""
    plain = _file(session, **SONG, album_artist="J. Cole")
    session.add(Track(**SONG, album_artist="J. Cole", version="clean"))
    other_case = _spotify(session, title="no role modelz", artist="J. Cole", album=SONG["album"])
    same = _spotify(session, **SONG)

    do_unify(session)

    assert same.track_id == plain.track_id  # the "clean" version did not make it two candidates
    assert other_case.track_id != plain.track_id and other_case.track.title == "no role modelz"


def test_itunes_xml_row_without_album_artist_keeps_its_own_key(session) -> None:
    """The iTunes XML's empty album artist is a real value: its row is not matched, it keys its own track."""
    tf = _file(session, **SONG, album_artist="J. Cole")
    st = SourceTrack(provider=Source.APPLE_XML, source_id="1", **SONG)
    session.add(st)
    session.flush()

    do_unify(session)

    assert st.track_id != tf.track_id
    assert st.track.album_artist is None


def test_a_missing_album_matches_a_missing_album(session) -> None:
    """NULL fields compare as equal, as in the natural key (NULLS NOT DISTINCT)."""
    tf = _file(session, title="Intro", artist="J. Cole", album_artist="J. Cole")
    st = _spotify(session, title="Intro", artist="J. Cole")

    do_unify(session)

    assert st.track_id == tf.track_id is not None
