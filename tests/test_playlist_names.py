"""A playlist is its name (airdrome-19): Navidrome folds, deletions and renames.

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
from sqlalchemy import delete, func, select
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


def test_same_name_twice_in_navidrome_folds_into_the_older(session, nv):
    """NV "Untitled" (older; A,B) and "untitled" (C,B) become one: A,B,C; the second is deleted."""
    tracks = {t: _track(session, nv, t) for t in "ABC"}
    _nv_playlist(nv, "p1", "Untitled", ["A", "B"], created=OLD)
    _nv_playlist(nv, "p2", "untitled", ["C", "B"], created=NEW)

    _sync_navidrome(session)

    assert _nv_state(nv) == {"Untitled": ["mf-A", "mf-B", "mf-C"]}
    assert (
        nv.scalar(select(func.count()).select_from(PlaylistTracks).where(PlaylistTracks.playlist_id == "p2"))
        == 0
    )
    hubs = session.scalars(select(Playlist)).all()
    assert [h.name for h in hubs] == ["Untitled"]
    assert _members(session, "Untitled") == [tracks["A"].id, tracks["B"].id, tracks["C"].id]


def test_fold_loses_no_track_airdrome_does_not_index(session, nv):
    """A track folded in that Airdrome cannot resolve stays in the survivor through the same sync (#29)."""
    a = _track(session, nv, "A")
    nv.add(
        MediaFile(
            id="mf-loose",
            path="Elsewhere/loose.mp3",  # no TrackFile: Airdrome does not index it
            title="loose",
            artist="X",
            album="Album",
            album_id="alb",
            birth_time=OLD,
            created_at=OLD,
            duration=1.0,
            size=1,
        )
    )
    nv.commit()
    _nv_playlist(nv, "p1", "Untitled", ["A"], created=OLD)
    _nv_playlist(nv, "p2", "untitled", ["loose"], created=NEW)

    _sync_navidrome(session)

    assert _nv_state(nv) == {"Untitled": ["mf-A", "mf-loose"]}
    assert _members(session, "Untitled") == [a.id]


def test_fold_keeps_the_linked_playlist_even_when_it_is_newer(session, nv):
    """The survivor is the one airdrome already links, so the link never points at a deleted playlist."""
    a, b = _track(session, nv, "A"), _track(session, nv, "B")
    _nv_playlist(nv, "old", "mix", ["B"], created=OLD)
    _nv_playlist(nv, "new", "Mix", ["A"], created=NEW)
    hub = _hub(session, "Mix", [a])
    _link(session, hub, "new", [a.id])

    _sync_navidrome(session)

    assert _nv_state(nv) == {"Mix": ["mf-A", "mf-B"]}
    assert session.scalars(select(PlaylistLink.external_id)).all() == ["new"]
    assert _members(session, "Mix") == [a.id, b.id]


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


def test_smart_playlist_is_never_folded_or_deleted(session, nv):
    """An NV playlist with rules and a same-name plain one: neither is deleted."""
    _track(session, nv, "A")
    _nv_playlist(nv, "smart", "Mix", [], rules='{"all": []}', created=OLD)
    _nv_playlist(nv, "plain", "mix", ["A"], created=NEW)

    _sync_navidrome(session)

    nv.expire_all()
    assert sorted(nv.scalars(select(NVPlaylist.id))) == ["plain", "smart"]
    assert _nv_state(nv)["mix"] == ["mf-A"]


def test_rename_in_navidrome_is_a_new_playlist(session, nv):
    """NV "Chill" renamed "Calm": hub has "Calm" (linked, tracks kept) and "Chill" (re-created in NV)."""
    a, b = _track(session, nv, "A"), _track(session, nv, "B")
    hub = _hub(session, "Chill", [a, b])
    _link(session, hub, "nv1", [a.id, b.id])
    _nv_playlist(nv, "nv1", "Calm", ["A", "B"])

    _sync_navidrome(session)

    assert _members(session, "Calm") == [a.id, b.id]
    assert _members(session, "Chill") == [a.id, b.id]
    calm = session.scalars(select(Playlist).where(Playlist.name == "Calm")).one()
    assert (
        session.scalars(select(PlaylistLink.external_id).where(PlaylistLink.playlist_id == calm.id)).one()
        == "nv1"
    )
    assert _nv_state(nv) == {"Calm": ["mf-A", "mf-B"], "Chill": ["mf-A", "mf-B"]}


def test_rename_into_an_existing_name_merges(session, nv):
    """NV "Chill" renamed to an existing hub "Calm": the two lists union under "Calm"."""
    a, b = _track(session, nv, "A"), _track(session, nv, "B")
    chill = _hub(session, "Chill", [a])
    _link(session, chill, "nv1", [a.id])
    _hub(session, "Calm", [b])
    _nv_playlist(nv, "nv1", "calm", ["A"])

    _sync_navidrome(session)

    assert _members(session, "Calm") == [b.id, a.id]
    # Navidrome gets the hub's order too (#63; it used to keep A first, unlike the hub).
    assert _nv_state(nv) == {"calm": ["mf-B", "mf-A"], "Chill": ["mf-A"]}


def test_hub_playlist_links_to_a_same_name_navidrome_playlist(session, nv):
    """Hub "Chill" with no NV link and NV already has "chill": linked and unioned, not duplicated."""
    a, b = _track(session, nv, "A"), _track(session, nv, "B")
    _hub(session, "Chill", [a])
    _nv_playlist(nv, "nv1", "chill", ["B"])

    _sync_navidrome(session)

    assert _nv_state(nv) == {"chill": ["mf-A", "mf-B"]}  # the hub's order leads a first contact (#63)
    assert _members(session, "Chill") == [a.id, b.id]
    assert session.scalars(select(PlaylistLink.external_id)).all() == ["nv1"]
    assert sorted(_members(session, "Chill")) == sorted([a.id, b.id])


def test_navidrome_only_playlist_is_pulled_by_name(session, nv):
    """An NV playlist with no hub playlist of its name is pulled in once."""
    a = _track(session, nv, "A")
    _nv_playlist(nv, "nv1", "Fresh", ["A"])

    _sync_navidrome(session)
    _sync_navidrome(session)

    assert [p.name for p in session.scalars(select(Playlist))] == ["Fresh"]
    assert _members(session, "Fresh") == [a.id]


def test_dry_run_folds_and_deletes_nothing(session, nv):
    """`-n` with a duplicate, a deleted link and a rename: no NV or hub row changes, and no crash."""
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
