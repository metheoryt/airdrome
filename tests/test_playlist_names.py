"""A player playlist is its id, not its name (#93): same names, renames and deletions in Navidrome.

Navidrome is a throwaway SQLite file per test behind a fake Subsonic server (`player`), driven through the
real `SubsonicAdapter` and `refresh`. The helpers here are shared with the other playlist tests.
"""

import sys
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from pathlib import Path

import pytest
from pydantic import SecretStr
from sqlalchemy import select
from sqlalchemy.orm import Session

from airdrome.models import Playlist, PlaylistTrack, Track, TrackFile
from airdrome.navidrome.models import MediaFile, Playlist as NVPlaylist, PlaylistTracks
from airdrome.playlists.adapter import PlaylistAdapter
from airdrome.playlists.copy import Refreshed, refresh
from airdrome.subsonic.adapter import SubsonicAdapter
from airdrome.subsonic.client import SubsonicClient
from tests.factories import make_track
from tests.subsonic_fake import PASSWORD, ROOT, FakeSubsonic, NavidromeStore


OLD, NEW = datetime(2020, 1, 1, tzinfo=UTC), datetime(2021, 1, 1, tzinfo=UTC)


def _track(session: Session, nvs: Session, title: str) -> Track:
    """A track whose main file Navidrome indexes as media file `mf-<title>`."""
    track = make_track(session, title=title)
    rel = f"Artist/Album/{title}.mp3"
    session.add(
        TrackFile(
            source_path=Path(f"/src/{title}.mp3"), library_path=f"Library/{rel}", is_main=True, track=track
        )
    )
    session.flush()
    nvs.add(
        MediaFile(
            id=f"mf-{title}",
            path=rel,
            title=title,
            artist="Artist",
            album="Album",
            album_id="alb",
            birth_time=OLD,
            created_at=OLD,
            duration=100.0,
            size=10,
        )
    )
    nvs.commit()
    return track


def _nv_playlist(
    nvs: Session, pid: str, name: str, titles: list[str], *, created: datetime = OLD, **kw
) -> None:
    """Seed an NV playlist owned by "owner" holding `titles` in order."""
    nvs.add(NVPlaylist(id=pid, name=name, owner_id="u1", created_at=created, **kw))
    nvs.flush()
    for i, title in enumerate(titles, start=1):
        nvs.add(PlaylistTracks(id=i, playlist_id=pid, media_file_id=f"mf-{title}"))
    nvs.commit()


def _nv_state(nvs: Session) -> dict[str, list[str]]:
    """Every NV playlist by name, with its media files in order (a fresh read of the file)."""
    nvs.expire_all()
    state = {
        pl.name: list(
            nvs.scalars(
                select(PlaylistTracks.media_file_id)
                .where(PlaylistTracks.playlist_id == pl.id)
                .order_by(PlaylistTracks.id)
            )
        )
        for pl in nvs.scalars(select(NVPlaylist))
    }
    nvs.rollback()  # end the read, so SQLite lets the adapter's own session write
    return state


def _nv_by_id(nvs: Session) -> dict[str, tuple[str, list[str]]]:
    """Every NV playlist by id: its name and media files, so two of exactly one name stay apart."""
    nvs.expire_all()
    state = {
        pl.id: (
            pl.name,
            list(
                nvs.scalars(
                    select(PlaylistTracks.media_file_id)
                    .where(PlaylistTracks.playlist_id == pl.id)
                    .order_by(PlaylistTracks.id)
                )
            ),
        )
        for pl in nvs.scalars(select(NVPlaylist))
    }
    nvs.rollback()
    return state


def _nv_rename(nvs: Session, pid: str, name: str) -> None:
    """The owner renames an NV playlist."""
    nvs.get_one(NVPlaylist, pid).name = name
    nvs.commit()


def _copies(session: Session) -> dict[str, tuple[str, list[int]]]:
    """Airdrome's copy of each player playlist, by the player's id: its name and track ids."""
    return {
        copy.player_id: (
            copy.name,
            list(
                session.scalars(
                    select(PlaylistTrack.track_id)
                    .where(PlaylistTrack.playlist_id == copy.id)
                    .order_by(PlaylistTrack.position)
                )
            ),
        )
        for copy in session.scalars(select(Playlist))
    }


def _copy(session: Session, player_id: str, name: str, tracks: list[Track]) -> Playlist:
    """Airdrome's copy, as an earlier sync left it, of a player playlist holding `tracks` in order."""
    pl = Playlist(player_id=player_id, name=name)
    session.add(pl)
    session.flush()
    for pos, t in enumerate(tracks, start=1):
        session.add(PlaylistTrack(playlist_id=pl.id, track_id=t.id, position=pos))
    session.flush()
    return pl


def _no_player(session: Session, dry_run: bool) -> PlaylistAdapter:
    """What `_PLAYER` is until `player` puts a server behind it."""
    raise AssertionError("this test needs the `nv` fixture to reach a player")


_PLAYER: Callable[[Session, bool], PlaylistAdapter] = _no_player


@pytest.fixture(autouse=True)
def player(request, monkeypatch) -> Iterator[FakeSubsonic | None]:
    """A running player over the test's Navidrome file; None for a test that takes no `nv`."""
    if "nv" not in request.fixturenames:
        yield None
        return
    nv = request.getfixturevalue("nv")
    with FakeSubsonic(NavidromeStore(nv.get_bind())).serve() as fake:
        client = SubsonicClient(fake.url, "owner", SecretStr(PASSWORD))
        monkeypatch.setattr(
            sys.modules[__name__],
            "_PLAYER",
            lambda session, dry_run: SubsonicAdapter(session, client, ROOT, dry_run=dry_run),
        )
        yield fake


def _sync_navidrome(session: Session, *, replace: bool = False) -> Refreshed:
    """What `sync navidrome` runs."""
    with _PLAYER(session, False) as adapter:
        return refresh(session, adapter, replace=replace)


# ── Navidrome ──────────────────────────────────────────────────────────────────


def test_two_playlists_of_one_name_both_stay(session, nv):
    """Two "Untitled" in NV, a third in another case: each keeps its tracks and gets its own copy, sync after
    sync, and a track added to one goes to that one's copy only."""
    tracks = {t: _track(session, nv, t) for t in "ABC"}
    _nv_playlist(nv, "p1", "Untitled", ["A", "B"], created=OLD)
    _nv_playlist(nv, "p2", "Untitled", ["C", "B"], created=NEW)
    _nv_playlist(nv, "p3", "untitled", [])
    before = _nv_by_id(nv)
    ids = {t: tracks[t].id for t in tracks}

    for _ in range(3):
        _sync_navidrome(session)
        assert _nv_by_id(nv) == before
        assert _copies(session) == {
            "p1": ("Untitled", [ids["A"], ids["B"]]),
            "p2": ("Untitled", [ids["C"], ids["B"]]),
            "p3": ("untitled", []),
        }

    nv.add(PlaylistTracks(id=3, playlist_id="p2", media_file_id="mf-A"))
    nv.commit()
    _sync_navidrome(session)
    assert _copies(session)["p1"] == ("Untitled", [ids["A"], ids["B"]])
    assert _copies(session)["p2"] == ("Untitled", [ids["C"], ids["B"], ids["A"]])
    assert len(session.scalars(select(Playlist)).all()) == 3


def test_deleting_one_of_two_playlists_of_one_name_leaves_the_other(session, nv):
    """A merge by hand (move the tracks, delete one) is a change and a deletion: only that copy goes."""
    a = _track(session, nv, "A")
    _nv_playlist(nv, "p1", "Mix", ["A"])
    _copy(session, "p1", "Mix", [a])
    _copy(session, "gone", "Mix", [a])

    _sync_navidrome(session)

    assert _nv_by_id(nv) == {"p1": ("Mix", ["mf-A"])}
    assert _copies(session) == {"p1": ("Mix", [a.id])}


def test_playlist_deleted_in_navidrome_is_deleted_in_airdrome(session, nv, player):
    """The copy of a playlist the player no longer has goes, its entries with it; nothing is re-created."""
    a = _track(session, nv, "A")
    _copy(session, "gone", "Chill", [a])

    assert _sync_navidrome(session).deleted == ["Chill"]

    assert _copies(session) == {}
    assert session.scalars(select(PlaylistTrack)).all() == []
    assert session.get(Track, a.id) is not None
    assert (_nv_state(nv), player.writes) == ({}, [])


def test_smart_playlist_beside_a_plain_one_of_its_name(session, nv):
    """An NV playlist with rules and a same-name plain one: neither is deleted."""
    a = _track(session, nv, "A")
    _nv_playlist(nv, "smart", "Mix", [], rules='{"all": []}', created=OLD)
    _nv_playlist(nv, "plain", "mix", ["A"], created=NEW)

    _sync_navidrome(session)

    assert _nv_by_id(nv) == {"smart": ("Mix", []), "plain": ("mix", ["mf-A"])}
    assert _copies(session) == {"smart": ("Mix", []), "plain": ("mix", [a.id])}


def test_rename_in_navidrome_is_a_rename(session, nv):
    """NV "Chill" renamed "Calm": the same copy is "Calm", and "Chill" never comes back."""
    a, b = _track(session, nv, "A"), _track(session, nv, "B")
    copy = _copy(session, "nv1", "Chill", [a, b])
    _nv_playlist(nv, "nv1", "Calm", ["A"])  # and the owner removed B in the same go

    assert _sync_navidrome(session).renamed == [("Chill", "Calm")]
    for _ in range(2):
        assert _nv_by_id(nv) == {"nv1": ("Calm", ["mf-A"])}
        assert _copies(session) == {"nv1": ("Calm", [a.id])}
        assert session.scalars(select(Playlist.id)).all() == [copy.id]
        assert _sync_navidrome(session).touched == 0


def test_a_rename_of_case_only_is_taken_too(session, nv):
    """The player's spelling is the owner's: "chill" → "Chill" reaches the copy."""
    a = _track(session, nv, "A")
    _copy(session, "nv1", "chill", [a])
    _nv_playlist(nv, "nv1", "Chill", ["A"])

    _sync_navidrome(session)

    assert _copies(session) == {"nv1": ("Chill", [a.id])}


def test_rename_into_a_taken_name_keeps_both(session, nv):
    """NV "Chill" renamed "Calm" beside another "Calm": two playlists, each with its own tracks."""
    a, b = _track(session, nv, "A"), _track(session, nv, "B")
    _copy(session, "nv1", "Chill", [a])
    _copy(session, "nv2", "Calm", [b])
    _nv_playlist(nv, "nv1", "Calm", ["A"])
    _nv_playlist(nv, "nv2", "Calm", ["B"])

    _sync_navidrome(session)

    assert _nv_by_id(nv) == {"nv1": ("Calm", ["mf-A"]), "nv2": ("Calm", ["mf-B"])}
    assert _copies(session) == {"nv1": ("Calm", [a.id]), "nv2": ("Calm", [b.id])}
