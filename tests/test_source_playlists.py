"""Taking playlists from a source (airdrome-20): import, follow new-only / mirror, seen sets.

docs/model.md *Followed playlist* is the spec. Sources are real `SourcePlaylist` rows;
Navidrome is the throwaway SQLite file of `test_playlist_names`, driven through the real adapter.
`_sync_all` is what `sync all` runs, minus the stopped-server guard.
"""

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest
from sqlalchemy import delete, select
from sqlalchemy.orm import Session
from test_playlist_names import (
    _copies,
    _hub,
    _link,
    _members,
    _nv_by_id,
    _nv_playlist,
    _nv_rename,
    _nv_state,
    _track,
)

from airdrome.cloud.sources import SourcePlaylist, SourcePlaylistTrack, SourceTrack
from airdrome.enums import FollowMode, Source
from airdrome.models import FollowedPlaylist, Playlist, PlaylistSeen, PlaylistTrack, Track, playlist_key
from airdrome.navidrome.adapter import NavidromeAdapter
from airdrome.navidrome.models import PlaylistTracks
from airdrome.normalize.dedup.store import export_decisions
from airdrome.playlists.orchestrator import reconcile
from airdrome.playlists.take import (
    PickError,
    apply_follows,
    follow_playlists,
    import_playlists,
    mirrored_playlist_ids,
    unfollow_playlists,
)
from tests.factories import import_file, make_track


def _source(
    session: Session,
    provider: Source,
    name: str,
    tracks: list[Track | None],
    *,
    modified: datetime | None = None,
) -> None:
    """Set `provider`'s playlist `name` to `tracks` (a None is a source track not landed yet)."""
    key = playlist_key(name)
    pl = session.scalars(select(SourcePlaylist).filter_by(provider=provider, source_id=key)).one_or_none()
    if pl is None:
        pl = SourcePlaylist(provider=provider, source_id=key, name=name, folder=False)
        session.add(pl)
        session.flush()
    pl.date_modified = modified
    session.execute(delete(SourcePlaylistTrack).where(SourcePlaylistTrack.playlist_id == pl.id))
    for pos, t in enumerate(tracks, start=1):
        sid = f"{provider.value}-{t.id}" if t is not None else f"{provider.value}-unlanded-{pos}"
        st = session.scalars(select(SourceTrack).filter_by(provider=provider, source_id=sid)).one_or_none()
        if st is None:
            extra = {"persistent_id": f"PID-{sid}"} if provider is Source.APPLE_XML else {}
            st = SourceTrack(
                provider=provider,
                source_id=sid,
                title=t.title if t else "unlanded",
                track_id=t.id if t else None,
                extra=extra,
            )
            session.add(st)
            session.flush()
        session.add(SourcePlaylistTrack(playlist_id=pl.id, track_id=st.id, position=pos))
    session.flush()
    session.expire_all()


def _sync_sources(session: Session) -> set[int]:
    """The source half of `sync all`."""
    return apply_follows(session, ["apple", "spotify"])


def _sync_all(session: Session) -> None:
    """`sync all`: the followed playlists, then Navidrome with every mirror forced."""
    mirrored = _sync_sources(session)
    with NavidromeAdapter(session, "owner") as adapter:
        reconcile(session, [adapter], forced=mirrored | mirrored_playlist_ids(session))


def _nv_remove(nvs: Session, title: str) -> None:
    """The owner removes `title` from every Navidrome playlist."""
    nvs.execute(delete(PlaylistTracks).where(PlaylistTracks.media_file_id == f"mf-{title}"))
    nvs.commit()


def _hub_names(session: Session) -> set[str]:
    """Every hub playlist's name."""
    return set(session.scalars(select(Playlist.name)))


# ── new only ───────────────────────────────────────────────────────────────────


def test_new_only_appends_what_the_source_never_listed(session):
    """Seen {A,B}, the source now lists {B,C}: C is appended and A stays in the hub."""
    a, b, c = (make_track(session, t) for t in "abc")
    _source(session, Source.SPOTIFY, "Inbox", [a, b])
    follow_playlists(session, "spotify", ["Inbox"], FollowMode.NEW_ONLY)
    _sync_sources(session)
    assert _members(session, "Inbox") == [a.id, b.id]

    _source(session, Source.SPOTIFY, "Inbox", [b, c])
    _sync_sources(session)

    assert _members(session, "Inbox") == [a.id, b.id, c.id]


def test_a_track_removed_in_navidrome_is_not_brought_back(session, nv):
    """The owner removes C in Navidrome; the source still lists C: `sync all` leaves it out."""
    a, c = _track(session, nv, "A"), _track(session, nv, "C")
    _source(session, Source.SPOTIFY, "Inbox", [a, c])
    follow_playlists(session, "spotify", ["Inbox"], FollowMode.NEW_ONLY)
    _sync_all(session)
    assert _nv_state(nv)["Inbox"] == ["mf-A", "mf-C"]

    _nv_remove(nv, "C")
    _sync_all(session)

    assert _members(session, "Inbox") == [a.id]
    assert _nv_state(nv)["Inbox"] == ["mf-A"]


@pytest.mark.parametrize("taken", [True, False], ids=["taken before", "followed but never taken"])
def test_a_followed_playlist_renamed_in_the_player_keeps_receiving(session, nv, taken):
    """The owner renames the followed "Liked" to "Loved" in Navidrome: a new liked track lands in "Loved",
    and no "Liked" comes back, on that sync or the next."""
    a, b, c = (_track(session, nv, t) for t in "ABC")
    _source(session, Source.SPOTIFY, "Liked", [a])
    if taken:
        follow_playlists(session, "spotify", ["Liked"], FollowMode.NEW_ONLY)
        _sync_all(session)
        [pid] = _nv_by_id(nv)
        _nv_rename(nv, pid, "Loved")
    else:  # the copy came from the player, and the follow finds it by name for the first time after a rename
        pid = "p1"
        _nv_playlist(nv, pid, "Loved", ["A"])
        _link(session, _hub(session, "Liked", [a]), pid, [a.id])
        follow_playlists(session, "spotify", ["Liked"], FollowMode.NEW_ONLY)
        with NavidromeAdapter(session, "owner") as adapter:
            reconcile(session, [adapter])  # `sync navidrome` alone sees the rename before any take

    for new, tracks in ((b, [a, b]), (c, [a, b, c])):
        _source(session, Source.SPOTIFY, "Liked", tracks)
        _sync_all(session)
        assert new.id in _copies(session)[pid][1]
        assert _nv_by_id(nv) == {pid: ("Loved", [f"mf-{t.title}" for t in tracks])}
        assert _hub_names(session) == {"Loved"}


def test_a_mirror_renamed_in_the_player_is_still_overwritten(session, nv):
    """A mirror renamed in Navidrome keeps the owner's name and the source's tracks; `sync navidrome` alone
    still forces it, and another playlist now named as the source is left alone."""
    a, b = _track(session, nv, "A"), _track(session, nv, "B")
    _source(session, Source.SPOTIFY, "Curated", [a, b])
    follow_playlists(session, "spotify", ["Curated"], FollowMode.MIRROR)
    _sync_all(session)
    [pid] = _nv_by_id(nv)
    _nv_rename(nv, pid, "Best")
    _nv_remove(nv, "A")
    _nv_playlist(nv, "own", "Curated", ["B"])  # the owner's own playlist, only named so

    with NavidromeAdapter(session, "owner") as adapter:
        reconcile(session, [adapter], forced=mirrored_playlist_ids(session))
    assert _nv_by_id(nv) == {pid: ("Best", ["mf-A", "mf-B"]), "own": ("Curated", ["mf-B"])}

    _sync_all(session)
    assert _nv_by_id(nv) == {pid: ("Best", ["mf-A", "mf-B"]), "own": ("Curated", ["mf-B"])}


def test_a_source_never_takes_over_one_of_several_playlists_of_its_name(session, nv):
    """Two "Mix" of the owner's and a mirror of "Mix" followed: neither is overwritten, it gets a third."""
    _a, _b, c = (_track(session, nv, t) for t in "ABC")
    _nv_playlist(nv, "p1", "Mix", ["A"])
    _nv_playlist(nv, "p2", "Mix", ["B"])
    _sync_all(session)
    _source(session, Source.SPOTIFY, "Mix", [c])
    follow_playlists(session, "spotify", ["Mix"], FollowMode.MIRROR)

    _sync_all(session)
    after = _nv_by_id(nv)
    _sync_all(session)

    assert _nv_by_id(nv) == after
    assert (after.pop("p1"), after.pop("p2")) == (("Mix", ["mf-A"]), ("Mix", ["mf-B"]))
    assert list(after.values()) == [("Mix", ["mf-C"])]


def test_a_track_the_source_drops_and_adds_back_is_not_new(session):
    """A removed by the owner, dropped by the source and listed again: it was had before, not re-added."""
    a, b = make_track(session, "a"), make_track(session, "b")
    _source(session, Source.SPOTIFY, "Inbox", [a, b])
    follow_playlists(session, "spotify", ["Inbox"], FollowMode.NEW_ONLY)
    _sync_sources(session)
    hub = session.scalars(select(Playlist).filter_by(name_key="inbox")).one()
    session.execute(
        delete(PlaylistTrack).where(PlaylistTrack.playlist_id == hub.id, PlaylistTrack.track_id == a.id)
    )

    _source(session, Source.SPOTIFY, "Inbox", [b])
    _sync_sources(session)
    _source(session, Source.SPOTIFY, "Inbox", [a, b])
    _sync_sources(session)

    assert _members(session, "Inbox") == [b.id]


def test_a_track_the_source_removes_stays_in_the_hub(session):
    """New only: a removal in the source changes nothing in airdrome."""
    a, b = make_track(session, "a"), make_track(session, "b")
    _source(session, Source.SPOTIFY, "Inbox", [a, b])
    follow_playlists(session, "spotify", ["Inbox"], FollowMode.NEW_ONLY)
    _sync_sources(session)

    _source(session, Source.SPOTIFY, "Inbox", [b])
    _sync_sources(session)

    assert _members(session, "Inbox") == [a.id, b.id]


def test_a_track_not_landed_yet_comes_in_once_it_resolves(session):
    """A source track with no canonical track is not marked seen: it arrives after `land` binds it."""
    a = make_track(session, "a")
    _source(session, Source.SPOTIFY, "Inbox", [a, None])
    follow_playlists(session, "spotify", ["Inbox"], FollowMode.NEW_ONLY)
    _sync_sources(session)
    assert _members(session, "Inbox") == [a.id]

    late = make_track(session, "late")  # what `land` would make, then bind the source track to it
    st = session.scalars(select(SourceTrack).filter_by(source_id="spotify-unlanded-2")).one()
    st.track_id = late.id
    session.flush()
    _sync_sources(session)

    assert _members(session, "Inbox") == [a.id, late.id]


# ── mirror ─────────────────────────────────────────────────────────────────────


def test_mirror_overwrites_navidrome_edits(session, nv):
    """Mirror "Curated" = [C,A]; the owner edits it in Navidrome to [A,X]: hub and Navidrome are [C,A]."""
    a, c, _x = _track(session, nv, "A"), _track(session, nv, "C"), _track(session, nv, "X")
    _source(session, Source.SPOTIFY, "Curated", [c, a])
    follow_playlists(session, "spotify", ["Curated"], FollowMode.MIRROR)
    _sync_all(session)
    assert _nv_state(nv)["Curated"] == ["mf-C", "mf-A"]

    _nv_remove(nv, "C")
    nvs_pl = _nv_state(nv)
    assert nvs_pl["Curated"] == ["mf-A"]
    with NavidromeAdapter(session, "owner") as adapter:  # the owner adds X in Navidrome
        ext = next(p for p in adapter.list_playlists() if p.name == "Curated")
        adapter.add_track(ext.id, adapter.from_canonical_track(_x.id))
        adapter.commit()
    assert _nv_state(nv)["Curated"] == ["mf-A", "mf-X"]

    _sync_all(session)

    assert _members(session, "Curated") == [c.id, a.id]
    assert sorted(_nv_state(nv)["Curated"]) == ["mf-A", "mf-C"]


def test_mirror_waits_while_a_source_track_is_not_landed(session):
    """A mirror over a partly landed source leaves the hub as it is (no wipe before `land`)."""
    a, b = make_track(session, "a"), make_track(session, "b")
    _source(session, Source.SPOTIFY, "Curated", [a, b])
    follow_playlists(session, "spotify", ["Curated"], FollowMode.MIRROR)
    _sync_sources(session)

    _source(session, Source.SPOTIFY, "Curated", [None, b])
    _sync_sources(session)

    assert _members(session, "Curated") == [a.id, b.id]


def test_mirror_takes_removals_and_order_from_the_source(session):
    """Mirror: the hub becomes exactly the source's tracks, in its order."""
    a, b, c = (make_track(session, t) for t in "abc")
    _source(session, Source.SPOTIFY, "Curated", [a, b, c])
    follow_playlists(session, "spotify", ["Curated"], FollowMode.MIRROR)
    _sync_sources(session)

    _source(session, Source.SPOTIFY, "Curated", [c, a])
    _sync_sources(session)

    assert _members(session, "Curated") == [c.id, a.id]


def test_mirror_first_contact_with_a_same_name_navidrome_playlist_overwrites_it(session, nv):
    """A mirror meeting an unlinked Navidrome playlist of its name does not union its tracks in."""
    a, c, _x = _track(session, nv, "A"), _track(session, nv, "C"), _track(session, nv, "X")

    _nv_playlist(nv, "p1", "Curated", ["A", "X"])
    _source(session, Source.SPOTIFY, "Curated", [c, a])
    follow_playlists(session, "spotify", ["Curated"], FollowMode.MIRROR)

    _sync_all(session)

    assert _members(session, "Curated") == [c.id, a.id]
    assert sorted(_nv_state(nv)["Curated"]) == ["mf-A", "mf-C"]


# ── picking ────────────────────────────────────────────────────────────────────


def test_an_unfollowed_playlist_is_ignored_by_sync(session):
    """No pick, no playlist: `sync` reads only followed playlists."""
    a = make_track(session, "a")
    _source(session, Source.SPOTIFY, "Ignored", [a])

    _sync_sources(session)

    assert _hub_names(session) == set()


def test_import_twice_does_not_bring_back_what_the_owner_removed(session):
    """`import apple "Chill"` twice, the owner removing a track in between: it is not re-added."""
    a, b, c = (make_track(session, t) for t in "abc")
    _source(session, Source.APPLE_XML, "Chill", [a, b])
    [taken] = import_playlists(session, "apple", ["chill "])
    assert (taken.created, taken.added) == (True, 2)
    hub = session.scalars(select(Playlist).filter_by(name_key="chill")).one()
    session.execute(
        delete(PlaylistTrack).where(PlaylistTrack.playlist_id == hub.id, PlaylistTrack.track_id == a.id)
    )
    _source(session, Source.APPLE_XML, "Chill", [a, b, c])

    import_playlists(session, "apple", ["Chill"])

    assert _members(session, "Chill") == [b.id, c.id]
    assert session.scalars(select(FollowedPlaylist)).all() == []  # an import follows nothing


def test_apple_follows_both_exports_as_one_playlist(session):
    """`apple` covers both Apple exports: their same-name playlists are one, tracks concatenated."""
    a, b = make_track(session, "a"), make_track(session, "b")
    _source(session, Source.APPLE_XML, "Chill", [a])
    _source(session, Source.APPLE_MS, "chill", [b, a])

    import_playlists(session, "apple", ["Chill"])

    assert _members(session, "Chill") == [a.id, b.id]


OLD, NEW = datetime(2026, 1, 1, tzinfo=UTC), datetime(2026, 6, 1, tzinfo=UTC)


@pytest.mark.parametrize(
    ("newer", "older"), [(Source.APPLE_XML, Source.APPLE_MS), (Source.APPLE_MS, Source.APPLE_XML)]
)
def test_apple_mirror_drops_a_track_the_newest_export_dropped(session, newer, older):
    """#43: a mirror reads the newest Apple copy only, so an older export still listing X does not keep it."""
    a, x = make_track(session, "a"), make_track(session, "x")
    _source(session, older, "Chill", [a, x], modified=OLD)
    _source(session, newer, "Chill", [a, x], modified=NEW)
    follow_playlists(session, "apple", ["Chill"], FollowMode.MIRROR)
    _sync_sources(session)
    assert _members(session, "Chill") == [a.id, x.id]

    _source(session, newer, "Chill", [a], modified=NEW)  # the newer export drops X
    _sync_sources(session)

    assert _members(session, "Chill") == [a.id]


def test_apple_new_only_still_adds_from_every_copy(session):
    """New only reads every Apple copy: a track only the older export lists still comes in."""
    a, b = make_track(session, "a"), make_track(session, "b")
    _source(session, Source.APPLE_XML, "Inbox", [a], modified=NEW)
    _source(session, Source.APPLE_MS, "Inbox", [b], modified=OLD)
    follow_playlists(session, "apple", ["Inbox"], FollowMode.NEW_ONLY)

    _sync_sources(session)

    assert _members(session, "Inbox") == [a.id, b.id]


def test_apple_mirror_is_not_frozen_by_an_unlanded_track_of_an_older_copy(session):
    """Only the newest copy's unlanded tracks hold a mirror back; an older copy's do not."""
    a = make_track(session, "a")
    _source(session, Source.APPLE_MS, "Chill", [None], modified=OLD)
    _source(session, Source.APPLE_XML, "Chill", [a], modified=NEW)
    follow_playlists(session, "apple", ["Chill"], FollowMode.MIRROR)

    _sync_sources(session)

    assert _members(session, "Chill") == [a.id]


def test_apple_mirror_seen_set_still_counts_every_copy(session):
    """A mirror grows the seen set by every copy, so a later new-only follow treats the older copy as had."""
    a, b = make_track(session, "a"), make_track(session, "b")
    _source(session, Source.APPLE_XML, "Chill", [a], modified=NEW)
    _source(session, Source.APPLE_MS, "Chill", [b], modified=OLD)
    follow_playlists(session, "apple", ["Chill"], FollowMode.MIRROR)
    _sync_sources(session)
    assert _members(session, "Chill") == [a.id]

    follow_playlists(session, "apple", ["Chill"], FollowMode.NEW_ONLY)
    _sync_sources(session)

    assert _members(session, "Chill") == [a.id]


def test_unknown_names_fail_before_writing(session):
    """One unknown name refuses the whole pick: nothing imported, nothing followed."""
    a = make_track(session, "a")
    _source(session, Source.SPOTIFY, "Known", [a])

    with pytest.raises(PickError, match="Nope"):
        import_playlists(session, "spotify", ["Known", "Nope"])
    with pytest.raises(PickError, match="Nope"):
        follow_playlists(session, "spotify", ["Known", "Nope"], FollowMode.NEW_ONLY)
    with pytest.raises(PickError, match="Known"):
        unfollow_playlists(session, "spotify", ["Known"])  # not followed

    assert _hub_names(session) == set()
    assert session.scalars(select(FollowedPlaylist)).all() == []


def test_one_mirror_per_name(session):
    """A mirrored name is followed from no other service; a mirror is refused beside any other follow."""
    a = make_track(session, "a")
    _source(session, Source.SPOTIFY, "Mix", [a])
    _source(session, Source.APPLE_XML, "Mix", [a])
    follow_playlists(session, "spotify", ["Mix"], FollowMode.MIRROR)

    with pytest.raises(PickError, match="one service only"):
        follow_playlists(session, "apple", ["Mix"], FollowMode.NEW_ONLY)

    follow_playlists(session, "spotify", ["Mix"], FollowMode.NEW_ONLY)  # its own follow changes mode
    follow_playlists(session, "apple", ["Mix"], FollowMode.NEW_ONLY)  # two new-only flows are fine
    with pytest.raises(PickError, match="one service only"):
        follow_playlists(session, "apple", ["Mix"], FollowMode.MIRROR)
    modes = {f.service: f.mode for f in session.scalars(select(FollowedPlaylist))}
    assert modes == {"spotify": FollowMode.NEW_ONLY, "apple": FollowMode.NEW_ONLY}


def test_unfollow_keeps_the_playlist_and_its_tracks(session):
    """Unfollow only stops the flow."""
    a, b = make_track(session, "a"), make_track(session, "b")
    _source(session, Source.SPOTIFY, "Inbox", [a])
    follow_playlists(session, "spotify", ["Inbox"], FollowMode.NEW_ONLY)
    _sync_sources(session)

    assert unfollow_playlists(session, "spotify", ["inbox"]) == ["Inbox"]
    _source(session, Source.SPOTIFY, "Inbox", [a, b])
    _sync_sources(session)

    assert _members(session, "Inbox") == [a.id]


# ── the decisions file ─────────────────────────────────────────────────────────


def test_a_rebuilt_hub_keeps_follows_and_seen_and_brings_nothing_back(session):
    """Follows and seen sets survive a rebuild of the hub playlists; a sync re-adds nothing removed."""
    a, b, c = (make_track(session, t) for t in "abc")
    _source(session, Source.SPOTIFY, "Inbox", [a, b, c])
    follow_playlists(session, "spotify", ["Inbox"], FollowMode.NEW_ONLY)
    session.commit()
    _sync_sources(session)  # commits per playlist, the seen set with it
    doc = export_decisions(session)
    assert doc["follows"] == [
        {
            "service": "spotify",
            "playlist": "Inbox",
            "mode": "new_only",
            "decided_at": doc["follows"][0]["decided_at"],
            "origin": "cli",
        }
    ]
    assert len(doc["seen"][0]["tracks"]) == 3

    # The rebuild: the hub playlists go, the owner's follow and the seen set stay.
    session.execute(delete(Playlist))
    session.flush()

    _sync_sources(session)

    assert session.scalars(select(FollowedPlaylist.name)).all() == ["Inbox"]
    assert _members(session, "Inbox") == []  # all seen: the hub comes back empty, Navidrome refills it


def test_a_decisions_file_brings_follows_and_seen_into_a_db_with_decisions(session, tmp_path: Path):
    """`dedup-import`'s reader takes a file's follows and seen sets beside the decisions already in the DB."""
    from datetime import UTC, datetime

    from airdrome.enums import DecisionKind, DecisionOrigin
    from airdrome.normalize.dedup.decisions import Decisions, Seen, dump_v3, follow, load_document, pair
    from airdrome.normalize.dedup.store import upsert_pair

    at = datetime(2026, 1, 1, tzinfo=UTC)
    doc = dump_v3(
        Decisions(
            follows=[follow("apple", "Chill", FollowMode.MIRROR, at, DecisionOrigin.CLI)],
            seen=[Seen("apple", "chill", (("apple_xml", "PID-1"),))],
        )
    )
    assert load_document(doc).follows[0].name_key == "chill"
    mirror = tmp_path / "decisions.json"
    mirror.write_text(json.dumps(doc))
    upsert_pair(
        session,
        pair('["x",null,null,null]', '["y",null,null,null]', DecisionKind.SAME, at, DecisionOrigin.MCP),
    )

    assert import_file(session, mirror).created == 2
    assert session.scalars(select(FollowedPlaylist.mode)).one() is FollowMode.MIRROR
    assert session.scalars(select(PlaylistSeen.track_ids)).one() == [["apple_xml", "PID-1"]]
