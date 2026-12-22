"""Airdrome's copy of the player's playlists (#96): what a refresh takes, and that it only reads the player.

Names, renames and deletions are `test_playlist_names`; the copy an edit or a build leaves, theirs.
"""

import threading

import pytest
from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from airdrome.models import Playlist, Track, TrackFile
from airdrome.navidrome.models import Playlist as NVPlaylist, PlaylistTracks
from airdrome.playlists.adapter import ExternalPlaylist
from airdrome.playlists.copy import Refreshed, _set
from airdrome.subsonic.client import SubsonicError
from tests.factories import make_track
from tests.test_playlist_names import (
    _copies,
    _copy,
    _nv_by_id,
    _nv_playlist,
    _sync_navidrome,
    _track,
    player,  # noqa: F401
)


def test_the_copy_is_the_players_list(session, nv):
    """Order, repeats, the comment and an empty playlist; whatever the copy held before."""
    a, b, c = (_track(session, nv, t) for t in "ABC")
    _copy(session, "p1", "Mix", [a, b, c])
    _nv_playlist(nv, "p1", "Mix", ["C", "A", "C"], comment="for the road")
    _nv_playlist(nv, "p2", "Empty", [])

    done = _sync_navidrome(session)

    assert _copies(session) == {"p1": ("Mix", [c.id, a.id, c.id]), "p2": ("Empty", [])}
    assert (done.total, done.new, done.changed) == (2, ["Empty"], ["Mix"])
    assert session.scalars(select(Playlist.description).filter_by(player_id="p1")).one() == "for the road"


def test_a_refresh_never_writes_the_player(session, nv, player):  # noqa: F811
    """The copy differs from the player in every way; the player gets no write call and stays as it was."""
    a, b = _track(session, nv, "A"), _track(session, nv, "B")
    fileless = make_track(session, "wanted")
    _copy(session, "p1", "Old", [b, fileless, a])
    _copy(session, "gone", "Gone", [a])
    _nv_playlist(nv, "p1", "New", ["A"])
    before = _nv_by_id(nv)

    _sync_navidrome(session)

    assert player.writes == []
    assert _nv_by_id(nv) == before
    assert _copies(session) == {"p1": ("New", [a.id])}


def test_a_second_refresh_changes_nothing(session, nv):
    """Also after a `dedup` made an entry's track a twin: the player's list is the same."""
    a, b = _track(session, nv, "A"), _track(session, nv, "B")
    _nv_playlist(nv, "p1", "Mix", ["A", "B"])
    assert _sync_navidrome(session).new == ["Mix"]
    assert _sync_navidrome(session).touched == 0

    canon = make_track(session, "A (album)")
    a.canon_id = canon.id
    session.flush()

    assert _sync_navidrome(session).touched == 0
    assert _copies(session) == {"p1": ("Mix", [a.id, b.id])}


def test_a_song_airdrome_does_not_index_is_left_out(session, nv, player):  # noqa: F811
    """It stays in the player, and does not make the copy look changed."""
    a, x = _track(session, nv, "A"), _track(session, nv, "X")
    session.execute(delete(TrackFile).where(TrackFile.track_id == x.id))
    session.expire_all()
    _nv_playlist(nv, "p1", "Mix", ["X", "A"])

    _sync_navidrome(session)

    assert _copies(session) == {"p1": ("Mix", [a.id])}
    assert _sync_navidrome(session).touched == 0
    assert (_nv_by_id(nv), player.writes) == ({"p1": ("Mix", ["mf-X", "mf-A"])}, [])


def test_a_song_the_search_skips_stays_in_the_copy(session, nv, player):  # noqa: F811
    """A file the player marks missing is left out of its search, but a playlist entry names its path."""
    a, b = _track(session, nv, "A"), _track(session, nv, "B")
    _nv_playlist(nv, "p1", "Mix", ["A", "B"])
    player.missing = {"mf-B"}

    _sync_navidrome(session)

    assert _copies(session) == {"p1": ("Mix", [a.id, b.id])}


def test_a_player_failing_half_way_changes_nothing(session, nv, player, monkeypatch):  # noqa: F811
    """The second playlist cannot be read: the first one's change and the deletion are not taken either."""
    a, _ = _track(session, nv, "A"), _track(session, nv, "B")
    _copy(session, "p1", "One", [a])
    _copy(session, "gone", "Gone", [a])
    _nv_playlist(nv, "p1", "One", ["A", "B"])
    _nv_playlist(nv, "p2", "Two", ["B"])
    before = _copies(session)
    real = player.handle

    def fail(endpoint: str, q: dict) -> dict:
        """The player answers an error for "Two"."""
        if endpoint == "getPlaylist" and q["id"] == ["p2"]:
            return {"status": "failed", "error": {"code": 0, "message": "disk error"}}
        return real(endpoint, q)

    monkeypatch.setattr(player, "handle", fail)
    with pytest.raises(SubsonicError, match="disk error"):
        _sync_navidrome(session)

    assert _copies(session) == before


def test_a_playlist_deleted_while_the_refresh_reads_is_deleted(session, nv, player, monkeypatch):  # noqa: F811
    """Listed, then gone: read as a deletion, not as a playlist emptied by hand."""
    a = _track(session, nv, "A")
    _copy(session, "p1", "One", [a])
    _copy(session, "p2", "Two", [a])
    _nv_playlist(nv, "p1", "One", ["A"])
    _nv_playlist(nv, "p2", "Two", ["A"])
    real = player.handle

    def delete_after_listing(endpoint: str, q: dict) -> dict:
        """The owner deletes "Two" right after the listing."""
        answer = real(endpoint, q)
        if endpoint == "getPlaylists":
            player.store.remove("p2")
        return answer

    monkeypatch.setattr(player, "handle", delete_after_listing)

    assert _sync_navidrome(session).deleted == ["Two"]
    assert _copies(session) == {"p1": ("One", [a.id])}


@pytest.mark.parametrize("made_since", [False, True])
def test_a_player_that_lost_its_playlists_keeps_the_copy(session, nv, made_since):
    """A new player database lists none of them, though perhaps one made since: the copy is the only backup
    left, so it is not emptied until the owner says so."""
    a = _track(session, nv, "A")
    for pid in ("p1", "p2"):
        _nv_playlist(nv, pid, pid, ["A"])
    _sync_navidrome(session)
    before = _copies(session)

    nv.execute(delete(PlaylistTracks))
    nv.execute(delete(NVPlaylist))
    nv.commit()
    if made_since:
        _nv_playlist(nv, "new", "New", ["A"])
    done = _sync_navidrome(session)

    assert (done.lost, done.total, done.touched) == (True, 2, 0)
    assert _copies(session) == before == {"p1": ("p1", [a.id]), "p2": ("p2", [a.id])}

    assert _sync_navidrome(session, replace=True).deleted == ["p1", "p2"]
    assert _copies(session) == ({"new": ("New", [a.id])} if made_since else {})


def test_a_playlist_or_two_deleted_by_hand_is_no_loss(session, nv):
    """One at a time, down to the last: each is a deletion."""
    for pid in ("p1", "p2", "p3"):
        _nv_playlist(nv, pid, pid, [])
    _sync_navidrome(session)

    nv.execute(delete(NVPlaylist).where(NVPlaylist.id == "p1"))
    nv.commit()
    assert _sync_navidrome(session).deleted == ["p1"]
    nv.execute(delete(NVPlaylist).where(NVPlaylist.id == "p2"))
    nv.commit()
    assert _sync_navidrome(session).deleted == ["p2"]


def test_two_writers_of_one_copy_leave_one_list(session, test_engine):
    """The server and a `sync` are two processes: the second waits for the first, then writes its own list."""
    with Session(test_engine) as first, Session(test_engine) as second:
        tracks = [make_track(first, title=t) for t in "AB"]
        first.commit()
        ids = [t.id for t in tracks]
        try:
            ext = ExternalPlaylist(id="race", name="Race")
            _set(first, ext, ids[:1], Refreshed())
            waiting = threading.Thread(target=lambda: (_set(second, ext, ids, Refreshed()), second.commit()))
            waiting.start()
            waiting.join(0.3)
            assert waiting.is_alive()  # on the first one's row
            first.commit()
            waiting.join(5)
            assert not waiting.is_alive()
            assert _copies(first) == {"race": ("Race", ids)}
        finally:
            first.rollback()
            first.execute(delete(Playlist))
            first.execute(delete(Track))
            first.commit()
