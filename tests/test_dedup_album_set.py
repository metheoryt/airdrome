"""A source row that knows no album artist joins its song's file track as a twin, at `dedup` (#33).

docs/model.md *Recording*: the same title, artist and album is one recording. A Spotify saved track has
no album artist, duration or year, so none of the duration/year-gated sets fires; the `artist,album` set
of `RECOMMENDED_SETS` groups it with the file's track instead. Nothing is joined at `land` (#32's join was
reverted): the Spotify row keeps its own `(title, artist, album, NULL)` track.
"""

from datetime import UTC, datetime
from itertools import count
from pathlib import Path

import pytest
from sqlalchemy import select
from test_playlist_names import OLD
from test_source_playlists import _sync_all

from airdrome.cloud.sources import SourcePlaylist, SourcePlaylistTrack, SourceTrack
from airdrome.enums import FollowMode, Source
from airdrome.library.unify import do_unify
from airdrome.models import Track, TrackFile
from airdrome.navidrome.models import MediaFile, Playlist as NVPlaylist, PlaylistTracks
from airdrome.normalize.dedup.auto import auto_deduplicate
from airdrome.normalize.dedup.grouping import RECOMMENDED_SETS
from airdrome.playlists.take import follow_playlists
from tests.factories import make_track


SONG = {"title": "No Role Modelz", "artist": "J. Cole", "album": "2014 Forest Hills Drive"}
_ids = count(1)


@pytest.fixture(autouse=True)
def _no_fpcalc(monkeypatch: pytest.MonkeyPatch) -> None:
    """The files below do not exist on disk, so `land` must never try to fingerprint one."""
    monkeypatch.setattr("airdrome.library.fingerprint.compute", lambda _p: pytest.fail("fpcalc called"))


def _file(s, rel: str | None = None, **tags: str | None) -> TrackFile:
    """An unbound, imported file with these tags; placed at `Library/<rel>` when `rel` is given.

    It carries a length and a year, as a real file does: the source rows below have neither, so only the
    `artist,album` set can join the two (a blank length or year matches nothing, see #35).
    """
    tags = {"duration": 212.0, "date": "2014", **tags}
    tf = TrackFile(
        source_path=Path(f"/music/missing/{next(_ids)}.mp3"),
        library_path=Path("Library", rel) if rel else None,
        **tags,
    )
    s.add(tf)
    s.flush()
    return tf


def _spotify(s, **fields: object) -> SourceTrack:
    """A Spotify saved track as the export gives it: no album artist, duration or year."""
    st = SourceTrack(provider=Source.SPOTIFY, source_id=f"spotify:track:{next(_ids):022d}", **fields)
    s.add(st)
    s.flush()
    return st


def _liked(s, *members: SourceTrack) -> None:
    """The synthetic "Liked Songs" playlist of the Spotify export, listing `members` in order."""
    pl = SourcePlaylist(provider=Source.SPOTIFY, source_id="liked songs", name="Liked Songs")
    s.add(pl)
    s.flush()
    for pos, st in enumerate(members, start=1):
        s.add(SourcePlaylistTrack(playlist_id=pl.id, track_id=st.id, position=pos))
    s.flush()


def _dedup(s) -> None:
    """`dedup` with no `--set`: the recommended sets."""
    auto_deduplicate(s, flag_sets=RECOMMENDED_SETS)
    s.expire_all()


def _root(t: Track) -> int:
    """The id of `t`'s group root."""
    return t.canon_id or t.id


@pytest.mark.parametrize("spotify_first", [True, False], ids=["spotify-landed-first", "file-landed-first"])
def test_saved_track_and_file_track_are_one_group_in_either_land_order(session, spotify_first: bool) -> None:
    """Two separate lands, either order (the cross-land case of #33): `dedup` makes the two one group."""
    if spotify_first:
        st = _spotify(session, **SONG)
        do_unify(session)
        tf = _file(
            session, title="NO ROLE MODELZ", artist="j. cole", album=SONG["album"], album_artist="J. Cole"
        )
        do_unify(session)
    else:
        tf = _file(
            session, title="NO ROLE MODELZ", artist="j. cole", album=SONG["album"], album_artist="J. Cole"
        )
        do_unify(session)
        st = _spotify(session, **SONG)
        do_unify(session)

    assert st.track_id != tf.track_id  # nothing is joined at land: the Spotify row keeps its own key
    assert st.track.album_artist is None

    _dedup(session)

    assert _root(st.track) == _root(tf.track)
    assert tf.is_main  # the only file of the group is its main, whichever track is canon


def test_itunes_xml_row_without_album_artist_groups_too(session) -> None:
    """The iTunes XML case #32 left open: an XML row with no album artist joins the same way."""
    tf = _file(session, **SONG, album_artist="J. Cole")
    st = SourceTrack(provider=Source.APPLE_XML, source_id="1", **SONG)
    session.add(st)
    session.flush()
    do_unify(session)

    _dedup(session)

    assert _root(st.track) == _root(tf.track)


def test_a_blank_album_groups_nothing(session) -> None:
    """Same title and artist, no album on either: the `artist,album` set must not group them.

    Lengths and years differ, so no other recommended set joins them either.
    """
    a = make_track(session, "Intro", "J. Cole", duration=100, year=2001)
    b = make_track(session, "Intro", "J. Cole", album="", duration=200, year=2002)
    c = make_track(session, "Intro", "J. Cole", album="  ", duration=300, year=2003)

    _dedup(session)

    assert {_root(a), _root(b), _root(c)} == {a.id, b.id, c.id}


def test_two_saved_tracks_on_different_albums_stay_apart(session) -> None:
    """Two Spotify saved tracks, one title and artist, no length or year, different albums (#35).

    Both unknown is no evidence: no recommended set joins them.
    """
    a = _spotify(session, title="Intro", artist="J. Cole", album="2014 Forest Hills Drive")
    b = _spotify(session, title="Intro", artist="J. Cole", album="Born Sinner")
    do_unify(session)

    _dedup(session)

    assert _root(a.track) != _root(b.track)


def test_followed_liked_songs_reach_the_file_in_navidrome(session, nv) -> None:
    """Liked Songs lists the Spotify row; after `dedup` the Navidrome copy holds the file's media file.

    The Spotify track is added earlier, so it is the group's canon and the hub playlist holds it: the
    media file must come from the group's main file, which is its twin's.
    """
    st = _spotify(session, **SONG, date_added=datetime(2015, 1, 1, tzinfo=UTC))
    tf = _file(
        session, rel="J. Cole/2014 Forest Hills Drive/No Role Modelz.mp3", **SONG, album_artist="J. Cole"
    )
    _liked(session, st)
    do_unify(session)
    tf.track.date_added = datetime(2020, 1, 1, tzinfo=UTC)
    session.flush()
    _dedup(session)
    assert st.track.canon_id is None and tf.track.canon_id == st.track_id  # the file-less track is canon
    nv.add(
        MediaFile(
            id="mf-nrm",
            path="J. Cole/2014 Forest Hills Drive/No Role Modelz.mp3",
            title=SONG["title"],
            artist="J. Cole",
            album=SONG["album"],
            album_id="alb",
            birth_time=OLD,
            created_at=OLD,
            duration=212.0,
            size=10,
        )
    )
    nv.commit()
    follow_playlists(session, "spotify", ["Liked Songs"], FollowMode.MIRROR)

    _sync_all(session)

    nv_pl = nv.scalars(select(NVPlaylist).where(NVPlaylist.name == "Liked Songs")).one()
    assert list(
        nv.scalars(select(PlaylistTracks.media_file_id).where(PlaylistTracks.playlist_id == nv_pl.id))
    ) == ["mf-nrm"]
