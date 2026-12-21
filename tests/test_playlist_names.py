"""A player playlist is its id, not its name (#93): same names, renames and deletions in Navidrome.

Navidrome is a throwaway SQLite file per test, driven through the real `NavidromeAdapter` (and through
the `SubsonicAdapter` over a fake Subsonic server on that same file, `player`) and
`reconcile`. The helpers here are shared with `test_source_playlists.py`.
"""

import sys
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path

import pytest
from pydantic import SecretStr
from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from airdrome.enums import Source
from airdrome.models import Playlist, PlaylistLink, PlaylistTrack, Track, TrackFile
from airdrome.navidrome.adapter import NavidromeAdapter
from airdrome.navidrome.models import MediaFile, Playlist as NVPlaylist, PlaylistTracks
from airdrome.playlists.adapter import PlaylistAdapter
from airdrome.playlists.orchestrator import reconcile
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


def _copies(session: Session) -> dict[str | None, tuple[str, list[int]]]:
    """Airdrome's copy of each linked player playlist, by the player's id: its name and track ids."""
    return {
        link.external_id: (
            session.get_one(Playlist, link.playlist_id).name,
            list(
                session.scalars(
                    select(PlaylistTrack.track_id)
                    .where(PlaylistTrack.playlist_id == link.playlist_id)
                    .order_by(PlaylistTrack.position)
                )
            ),
        )
        for link in session.scalars(select(PlaylistLink))
    }


def _hub(session: Session, name: str, tracks: list[Track]) -> Playlist:
    """A hub playlist holding `tracks` in order."""
    pl = Playlist(name=name)
    session.add(pl)
    session.flush()
    for pos, t in enumerate(tracks, start=1):
        session.add(PlaylistTrack(playlist_id=pl.id, track_id=t.id, position=pos))
    session.flush()
    return pl


def _link(
    session: Session, pl: Playlist, ext_id: str, base: list[int], remote: Source = Source.NAVIDROME
) -> None:
    """Link `pl` to a remote playlist with `base` as the last synced list."""
    session.add(
        PlaylistLink(
            playlist_id=pl.id, remote=remote, external_id=ext_id, synced_track_ids=base, synced_at=OLD
        )
    )
    session.flush()


def _members(session: Session, name: str) -> list[int]:
    """Track ids of the hub playlist named `name`, in order."""
    pl = session.scalars(select(Playlist).where(Playlist.name_key == name.strip().casefold())).one()
    return list(
        session.scalars(
            select(PlaylistTrack.track_id)
            .where(PlaylistTrack.playlist_id == pl.id)
            .order_by(PlaylistTrack.position)
        )
    )


def _sync_navidrome(session: Session, *, dry_run: bool = False) -> None:
    """What `sync navidrome` runs, minus the stopped-server guard: through the player's DB or its API."""
    with _PLAYER(session, dry_run) as adapter:
        reconcile(session, [adapter], dry_run=dry_run)


def _sqlite_player(session: Session, dry_run: bool) -> PlaylistAdapter:
    """The adapter that writes Navidrome's SQLite file."""
    return NavidromeAdapter(session, "owner", dry_run=dry_run)


_PLAYER: Callable[[Session, bool], PlaylistAdapter] = _sqlite_player


@pytest.fixture(autouse=True, params=["sqlite", "subsonic"])
def player(request, monkeypatch):
    """Run every test through the SQLite adapter, then through the Subsonic one (#91).

    The fake Subsonic server keeps its playlists in the same Navidrome file the tests seed and read, so
    each assertion holds for both. Only tests that take `nv` reach Navidrome at all.
    """
    if request.param == "sqlite" or "nv" not in request.fixturenames:
        yield request.param
        return
    nv = request.getfixturevalue("nv")
    with FakeSubsonic(NavidromeStore(nv.get_bind())).serve() as fake:
        client = SubsonicClient(fake.url, "owner", SecretStr(PASSWORD))
        monkeypatch.setattr(
            sys.modules[__name__],
            "_PLAYER",
            lambda session, dry_run: SubsonicAdapter(session, client, ROOT, dry_run=dry_run),
        )
        yield request.param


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


def test_a_second_playlist_of_a_linked_name_gets_its_own_copy(session, nv):
    """The linked "Mix" keeps its link and tracks; the player's older "mix" comes in beside it."""
    a, b = _track(session, nv, "A"), _track(session, nv, "B")
    _nv_playlist(nv, "old", "mix", ["B"], created=OLD)
    _nv_playlist(nv, "new", "Mix", ["A"], created=NEW)
    _link(session, _hub(session, "Mix", [a]), "new", [a.id])
    before = _nv_by_id(nv)

    _sync_navidrome(session)

    assert _nv_by_id(nv) == before
    assert _copies(session) == {"new": ("Mix", [a.id]), "old": ("mix", [b.id])}


def test_deleting_one_of_two_playlists_of_one_name_leaves_the_other(session, nv):
    """A merge by hand (move the tracks, delete one) is a change and a deletion: only that copy goes."""
    a = _track(session, nv, "A")
    _nv_playlist(nv, "p1", "Mix", ["A"])
    _link(session, _hub(session, "Mix", [a]), "p1", [a.id])
    _link(session, _hub(session, "Mix", [a]), "gone", [a.id])

    _sync_navidrome(session)

    assert _nv_by_id(nv) == {"p1": ("Mix", ["mf-A"])}
    assert _copies(session) == {"p1": ("Mix", [a.id])}


def test_playlist_deleted_in_navidrome_is_deleted_in_airdrome(session, nv):
    """A linked hub playlist whose NV playlist is gone is deleted with its links; nothing is re-created."""
    a = _track(session, nv, "A")
    hub = _hub(session, "Chill", [a])
    _link(session, hub, "gone", [a.id])
    _link(session, hub, "chill", [a.id], Source.APPLE_XML)

    _sync_navidrome(session)

    assert session.scalars(select(Playlist)).all() == []
    assert session.scalars(select(PlaylistLink)).all() == []
    assert _nv_state(nv) == {}


def test_link_without_external_id_is_not_a_deletion(session, nv):
    """A NULL external id (before a lazy create) is pushed, not read as deleted."""
    a = _track(session, nv, "A")
    hub = _hub(session, "Chill", [a])
    session.add(
        PlaylistLink(
            playlist_id=hub.id, remote=Source.NAVIDROME, external_id=None, synced_track_ids=[], synced_at=OLD
        )
    )
    session.flush()

    _sync_navidrome(session)

    assert _nv_state(nv) == {"Chill": ["mf-A"]}


def test_smart_playlist_beside_a_plain_one_of_its_name(session, nv):
    """An NV playlist with rules and a same-name plain one: neither is deleted."""
    _track(session, nv, "A")
    _nv_playlist(nv, "smart", "Mix", [], rules='{"all": []}', created=OLD)
    _nv_playlist(nv, "plain", "mix", ["A"], created=NEW)

    _sync_navidrome(session)

    assert _nv_by_id(nv) == {"smart": ("Mix", []), "plain": ("mix", ["mf-A"])}


def test_rename_in_navidrome_is_a_rename(session, nv):
    """NV "Chill" renamed "Calm": the same copy is "Calm", its base kept, and "Chill" never comes back."""
    a, b = _track(session, nv, "A"), _track(session, nv, "B")
    hub = _hub(session, "Chill", [a, b])
    _link(session, hub, "nv1", [a.id, b.id])
    _nv_playlist(nv, "nv1", "Calm", ["A"])  # and the owner removed B in the same go

    for _ in range(2):
        _sync_navidrome(session)
        assert _nv_by_id(nv) == {"nv1": ("Calm", ["mf-A"])}  # B is not unioned back: the base was kept
        assert _copies(session) == {"nv1": ("Calm", [a.id])}
        assert session.scalars(select(Playlist.id)).all() == [hub.id]


def test_a_rename_of_case_only_is_taken_too(session, nv):
    """The player's spelling is the owner's: "chill" → "Chill" reaches the copy."""
    a = _track(session, nv, "A")
    _link(session, _hub(session, "chill", [a]), "nv1", [a.id])
    _nv_playlist(nv, "nv1", "Chill", ["A"])

    _sync_navidrome(session)

    assert _copies(session) == {"nv1": ("Chill", [a.id])}


def test_rename_into_a_taken_name_keeps_both(session, nv):
    """NV "Chill" renamed "Calm" beside a synced "Calm" and a hub "Calm" not in NV yet: three playlists,
    each with its own tracks; the one not in NV yet is created there."""
    a, b, c = (_track(session, nv, t) for t in "ABC")
    _link(session, _hub(session, "Chill", [a]), "nv1", [a.id])
    _link(session, _hub(session, "Calm", [b]), "nv2", [b.id])
    _hub(session, "Calm", [c])
    _nv_playlist(nv, "nv1", "Calm", ["A"])
    _nv_playlist(nv, "nv2", "Calm", ["B"])

    _sync_navidrome(session)
    after = _nv_by_id(nv)
    _sync_navidrome(session)

    assert _nv_by_id(nv) == after
    assert (after.pop("nv1"), after.pop("nv2")) == (("Calm", ["mf-A"]), ("Calm", ["mf-B"]))
    [(created, playlist)] = after.items()
    assert playlist == ("Calm", ["mf-C"])
    assert _copies(session) == {
        "nv1": ("Calm", [a.id]),
        "nv2": ("Calm", [b.id]),
        created: ("Calm", [c.id]),
    }


def test_an_ambiguous_name_links_nothing(session, nv):
    """A hub "Mix" not in NV yet, and two "Mix" there airdrome does not hold: neither is picked over the
    other, so no list of the owner's gets tracks of a guess."""
    a, b, c = (_track(session, nv, t) for t in "ABC")
    _hub(session, "Mix", [a])
    _nv_playlist(nv, "p1", "Mix", ["B"])
    _nv_playlist(nv, "p2", "mix", ["C"])

    _sync_navidrome(session)

    state = _nv_by_id(nv)
    assert (state.pop("p1"), state.pop("p2")) == (("Mix", ["mf-B"]), ("mix", ["mf-C"]))
    [(created, playlist)] = state.items()
    assert playlist == ("Mix", ["mf-A"])
    assert _copies(session) == {
        "p1": ("Mix", [b.id]),
        "p2": ("mix", [c.id]),
        created: ("Mix", [a.id]),
    }


def test_hub_playlist_links_to_a_same_name_navidrome_playlist(session, nv):
    """Hub "Chill" with no NV link and NV already has "chill": linked and unioned, not duplicated."""
    a, b = _track(session, nv, "A"), _track(session, nv, "B")
    _hub(session, "Chill", [a])
    _nv_playlist(nv, "nv1", "chill", ["B"])

    _sync_navidrome(session)

    assert _nv_state(nv) == {"chill": ["mf-A", "mf-B"]}  # the hub's order leads a first contact (#63)
    assert _copies(session) == {"nv1": ("Chill", [a.id, b.id])}


def test_navidrome_only_playlist_is_pulled_by_name(session, nv):
    """An NV playlist with no hub playlist of its name is pulled in once."""
    a = _track(session, nv, "A")
    _nv_playlist(nv, "nv1", "Fresh", ["A"])

    _sync_navidrome(session)
    _sync_navidrome(session)

    assert [p.name for p in session.scalars(select(Playlist))] == ["Fresh"]
    assert _members(session, "Fresh") == [a.id]


def test_dry_run_renames_and_deletes_nothing(session, nv):
    """`-n` with two of one name, a deleted link and a rename: no NV or hub row changes, and no crash."""
    a, b = _track(session, nv, "A"), _track(session, nv, "B")
    _nv_playlist(nv, "p1", "Untitled", ["A"], created=OLD)
    _nv_playlist(nv, "p2", "untitled", ["B"], created=NEW)
    _nv_playlist(nv, "nv3", "Calm", ["A"])
    untitled = _hub(session, "Untitled", [a])
    _link(session, untitled, "p1", [a.id])
    gone = _hub(session, "Gone", [b])
    _link(session, gone, "missing", [b.id])
    chill = _hub(session, "Chill", [a])
    _link(session, chill, "nv3", [a.id])
    session.commit()

    def probe() -> tuple:
        nv.expire_all()
        return (
            _nv_state(nv),
            sorted(session.scalars(select(Playlist.name))),
            sorted((link.playlist_id, link.external_id) for link in session.scalars(select(PlaylistLink))),
        )

    before = probe()
    _sync_navidrome(session, dry_run=True)
    session.rollback()  # the CLI's close hook under -n
    assert probe() == before


def test_a_track_inserted_mid_list_keeps_its_place_in_navidrome(session, nv):
    """#63 through the real adapter: rows are read by id, so an insert must renumber, not append."""
    a, b, c = (_track(session, nv, t) for t in "ABC")
    hub = _hub(session, "NFS", [a, c])
    _sync_navidrome(session)
    assert _nv_state(nv)["NFS"] == ["mf-A", "mf-C"]

    session.execute(delete(PlaylistTrack).where(PlaylistTrack.playlist_id == hub.id))
    for pos, t in enumerate([a, b, c], start=1):
        session.add(PlaylistTrack(playlist_id=hub.id, track_id=t.id, position=pos))
    session.flush()
    _sync_navidrome(session)

    assert _nv_state(nv)["NFS"] == ["mf-A", "mf-B", "mf-C"]
    nv_pl = nv.scalars(select(NVPlaylist).where(NVPlaylist.name == "NFS")).one()
    assert nv_pl.song_count == 3
