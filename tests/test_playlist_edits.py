"""The owner's AI edits of the player's playlists (#92): straight into the player, the copy refreshed after.

Every edit runs on a fake Navidrome (its Subsonic API over the test's Navidrome file) and is followed by a
real `sync navidrome` through a fresh adapter: an edit the sync would undo, duplicate or rewrite fails here.
"""

from collections.abc import Callable
from datetime import UTC, datetime

import pytest
from pydantic import SecretStr
from sqlalchemy import select

from airdrome.enums import DecisionOrigin, FollowMode
from airdrome.models import FollowedPlaylist, Playlist, PlaylistLink, playlist_key
from airdrome.navidrome.models import MediaFile
from airdrome.playlists import edits
from airdrome.playlists.edits import PlaylistEditError
from airdrome.playlists.orchestrator import reconcile
from airdrome.subsonic.adapter import SubsonicAdapter
from airdrome.subsonic.client import SubsonicClient, SubsonicError
from tests.subsonic_fake import PASSWORD, ROOT, FakeSubsonic, NavidromeStore
from tests.test_playlist_names import (
    OLD,
    _copies,
    _hub,
    _link,
    _members,
    _nv_by_id,
    _nv_playlist,
    _nv_state,
    _track,
)


@pytest.fixture
def fake(nv):
    """A fake Subsonic server over the test's Navidrome file."""
    with FakeSubsonic(NavidromeStore(nv.get_bind())).serve() as server:
        yield server


def _adapter(session, fake) -> SubsonicAdapter:
    """A Subsonic adapter on the fake, as the owner."""
    return SubsonicAdapter(session, SubsonicClient(fake.url, "owner", SecretStr(PASSWORD)), ROOT)


def _edit(session, fake, fn: Callable[[SubsonicAdapter], dict]) -> dict:
    """Run one edit with its own adapter, as one MCP tool call does."""
    with _adapter(session, fake) as adapter:
        return fn(adapter)


def _sync(session, fake) -> list[str]:
    """`sync navidrome` through the API; the write calls it made."""
    before = len(fake.calls)
    with _adapter(session, fake) as adapter:
        reconcile(session, [adapter])
    return [c for c in fake.calls[before:] if c in {"createPlaylist", "updatePlaylist", "deletePlaylist"}]


def _foreign(nv, title: str) -> None:
    """A song the player has and airdrome does not index (no airdrome file at its path)."""
    nv.add(
        MediaFile(
            id=f"mf-{title}",
            path=f"Other/{title}.mp3",
            title=title,
            artist="Other",
            album="Other",
            album_id="alb",
            birth_time=OLD,
            created_at=OLD,
            duration=100.0,
            size=10,
        )
    )
    nv.commit()


def _follow(session, name: str, mode: FollowMode) -> None:
    """The owner follows `name` from apple."""
    session.add(
        FollowedPlaylist(
            service="apple",
            name_key=playlist_key(name),
            name=name,
            mode=mode,
            decided_at=datetime.now(UTC),
            origin=DecisionOrigin.CLI,
        )
    )
    session.flush()


@pytest.fixture
def mix(session, nv):
    """A synced playlist "Mix" of A, B, C in the player and the hub, plus D to add; the tracks by title."""
    tracks = {t: _track(session, nv, t) for t in "ABCD"}
    _nv_playlist(nv, "p1", "Mix", ["A", "B", "C"])
    hub = _hub(session, "Mix", [tracks[t] for t in "ABC"])
    _link(session, hub, "p1", [tracks[t].id for t in "ABC"])
    return tracks


EDITS = {
    "add at the end": (lambda s, a, t: edits.add(s, a, "p1", track_ids=[t["D"].id]), {"Mix": "ABCD"}),
    "add by song id at an index": (lambda s, a, t: edits.add(s, a, "p1", song_ids=["mf-D"], index=1), {"Mix": "ADBC"}),  # noqa: E501
    "remove": (lambda s, a, t: edits.remove(s, a, "p1", [0, 2], ["mf-A", "mf-C"]), {"Mix": "B"}),
    "remove every entry": (lambda s, a, t: edits.remove(s, a, "p1", [0, 1, 2], ["mf-A", "mf-B", "mf-C"]), {"Mix": ""}),  # noqa: E501
    "reorder": (lambda s, a, t: edits.reorder(s, a, "p1", ["mf-C", "mf-A", "mf-B"]), {"Mix": "CAB"}),
    "rename": (lambda s, a, t: edits.rename(s, a, "p1", "Road"), {"Road": "ABC"}),
    "create": (lambda s, a, t: edits.create(s, a, "Fresh", track_ids=[t["D"].id, t["A"].id]), {"Mix": "ABC", "Fresh": "DA"}),  # noqa: E501
    "delete": (lambda s, a, t: edits.delete(s, a, "p1"), {}),
}  # fmt: skip


@pytest.mark.parametrize("name", EDITS)
def test_every_edit_survives_the_next_sync(session, nv, fake, mix, name):
    """The player holds the edit, the hub copy equals it, and the next sync has nothing to write."""
    edit, expected = EDITS[name]
    _edit(session, fake, lambda a: edit(session, a, mix))
    player = {name: [f"mf-{t}" for t in titles] for name, titles in expected.items()}
    hubs = {name: [mix[t].id for t in titles] for name, titles in expected.items()}

    assert _nv_state(nv) == player
    assert {p.name: _members(session, p.name) for p in session.scalars(select(Playlist))} == hubs

    assert _sync(session, fake) == []
    assert _nv_state(nv) == player
    assert {p.name: _members(session, p.name) for p in session.scalars(select(Playlist))} == hubs


def test_an_entry_airdrome_does_not_index_keeps_its_place(session, nv, fake):
    """A song airdrome has no file for stays where it was through add, remove, reorder and the next sync."""
    a, b, c = (_track(session, nv, t) for t in "ABC")
    _foreign(nv, "X")
    _nv_playlist(nv, "p1", "Mix", ["A", "X", "B"])
    hub = _hub(session, "Mix", [a, b])
    _link(session, hub, "p1", [a.id, b.id])

    _edit(session, fake, lambda ad: edits.add(session, ad, "p1", track_ids=[c.id], index=0))
    assert _nv_state(nv) == {"Mix": ["mf-C", "mf-A", "mf-X", "mf-B"]}
    _edit(session, fake, lambda ad: edits.remove(session, ad, "p1", [1], ["mf-A"]))
    assert _nv_state(nv) == {"Mix": ["mf-C", "mf-X", "mf-B"]}
    _edit(session, fake, lambda ad: edits.reorder(session, ad, "p1", ["mf-B", "mf-X", "mf-C"]))
    assert _nv_state(nv) == {"Mix": ["mf-B", "mf-X", "mf-C"]}
    assert _members(session, "Mix") == [b.id, c.id]

    assert _sync(session, fake) == []
    assert _nv_state(nv) == {"Mix": ["mf-B", "mf-X", "mf-C"]}


def test_a_hub_change_not_yet_synced_stays_for_the_sync(session, nv, fake, mix):
    """The hub gained D since the last sync: an AI edit keeps it in the hub, and the sync then pushes it."""
    hub = session.scalars(select(Playlist).where(Playlist.name_key == "mix")).one()
    from airdrome.models import PlaylistTrack

    session.add(PlaylistTrack(playlist_id=hub.id, track_id=mix["D"].id, position=4))
    session.flush()

    _edit(session, fake, lambda a: edits.remove(session, a, "p1", [0], ["mf-A"]))
    assert _nv_state(nv) == {"Mix": ["mf-B", "mf-C"]}
    assert _members(session, "Mix") == [mix["B"].id, mix["C"].id, mix["D"].id]

    _sync(session, fake)
    assert _nv_state(nv) == {"Mix": ["mf-B", "mf-C", "mf-D"]}


def test_a_playlist_made_in_the_player_since_the_last_sync_gets_its_copy(session, nv, fake):
    """No link yet: the edit makes the hub playlist of that name and links it, as the sync would."""
    a, b = _track(session, nv, "A"), _track(session, nv, "B")
    _nv_playlist(nv, "p9", "New", ["A"])

    _edit(session, fake, lambda ad: edits.add(session, ad, "p9", track_ids=[b.id]))

    assert _members(session, "New") == [a.id, b.id]
    assert session.scalars(select(PlaylistLink.external_id)).all() == ["p9"]
    assert _sync(session, fake) == []


def test_the_player_is_written_last(session, nv, fake, mix, monkeypatch):
    """Airdrome's side failing leaves the player untouched: the player is written only once it is done.

    Written first, a refresh failing after would report an error for an edit that landed, and a retry would
    add the tracks twice.
    """

    def broken(*args: object) -> bool:
        raise RuntimeError("database gone")

    monkeypatch.setattr(edits, "_refresh", broken)
    with pytest.raises(RuntimeError, match="database gone"):
        _edit(session, fake, lambda a: edits.add(session, a, "p1", track_ids=[mix["D"].id]))
    assert fake.writes == []


def test_a_player_refusing_the_write_raises(session, nv, fake, mix, monkeypatch):
    """The player answers an error: the edit raises (its caller rolls back), the player is unchanged."""
    real = fake.handle

    def refuse(endpoint: str, q: dict) -> dict:
        if endpoint == "createPlaylist":
            return {"status": "failed", "error": {"code": 0, "message": "disk full"}}
        return real(endpoint, q)

    monkeypatch.setattr(fake, "handle", refuse)
    with pytest.raises(SubsonicError, match="disk full"):
        _edit(session, fake, lambda a: edits.add(session, a, "p1", track_ids=[mix["D"].id]))
    assert _nv_state(nv) == {"Mix": ["mf-A", "mf-B", "mf-C"]}


def test_edits_sync_would_undo_are_refused(session, nv, fake, mix):
    """Each refusal comes before any write, with what to do instead."""
    _nv_playlist(nv, "p2", "Mirror", ["A"])
    _link(session, _hub(session, "Mirror", [mix["A"]]), "p2", [mix["A"].id])
    _follow(session, "Mirror", FollowMode.MIRROR)
    _nv_playlist(nv, "p3", "Liked", ["A"])
    _follow(session, "Liked", FollowMode.NEW_ONLY)
    _nv_playlist(nv, "p4", "Smart", [], rules='{"all": []}')
    _hub(session, "Pending", [mix["A"]])
    _follow(session, "Later", FollowMode.MIRROR)
    d = mix["D"].id

    refused = [
        ("mirrors apple", lambda a: edits.add(session, a, "p2", track_ids=[d])),
        ("mirrors apple", lambda a: edits.reorder(session, a, "p2", ["mf-A"])),
        ("followed from apple: deleting it", lambda a: edits.delete(session, a, "p3")),
        ("read-only", lambda a: edits.add(session, a, "p4", track_ids=[d])),
        ("the player already has a playlist named 'Liked'", lambda a: edits.rename(session, a, "p1", "liked")),  # noqa: E501
        ("airdrome already has a playlist named 'Pending'", lambda a: edits.create(session, a, "pending")),
        ("'Later' is the name of a playlist followed from apple", lambda a: edits.create(session, a, "Later")),  # noqa: E501
        ("no song in the player for track", lambda a: edits.add(session, a, "p1", track_ids=[d + 1000])),
        (r"the player has no song \['nope'\]", lambda a: edits.add(session, a, "p1", song_ids=["nope"])),
    ]  # fmt: skip
    for message, edit in refused:
        with pytest.raises(PlaylistEditError, match=message):
            _edit(session, fake, edit)
    assert fake.writes == []

    _edit(session, fake, lambda a: edits.add(session, a, "p3", track_ids=[d]))  # new only: edits are fine
    _edit(session, fake, lambda a: edits.rename(session, a, "p1", "MIX"))  # its own name in another case
    _edit(session, fake, lambda a: edits.rename(session, a, "p3", "Loved"))  # the follow goes with it
    assert session.scalars(select(Playlist.name).where(Playlist.source_key == "liked")).all() == ["Loved"]
    with pytest.raises(PlaylistEditError, match="deleting it"):
        _edit(session, fake, lambda a: edits.delete(session, a, "p3"))
    _edit(session, fake, lambda a: edits.rename(session, a, "p2", "Best"))
    with pytest.raises(PlaylistEditError, match="mirrors apple"):
        _edit(session, fake, lambda a: edits.add(session, a, "p2", track_ids=[d]))
    _edit(session, fake, lambda a: edits.rename(session, a, "p2", "Mirror"))  # and back
    assert _nv_state(nv)["MIX"] == ["mf-A", "mf-B", "mf-C"]


def test_a_reorder_that_drops_an_entry_is_refused(session, nv, fake, mix):
    """A list cut short (or with an extra song) is refused: a reorder never changes what a playlist holds."""
    with pytest.raises(PlaylistEditError, match=r"missing \['mf-C'\]"):
        _edit(session, fake, lambda a: edits.reorder(session, a, "p1", ["mf-B", "mf-A"]))
    with pytest.raises(PlaylistEditError, match=r"not in it \['mf-D'\]"):
        _edit(session, fake, lambda a: edits.reorder(session, a, "p1", ["mf-B", "mf-A", "mf-C", "mf-D"]))
    assert fake.writes == []


def test_show_lists_entries_with_their_track_or_none(session, nv, fake, mix):
    """Each entry: its index, the player's song id, its tags and airdrome's track (None when not indexed)."""
    _foreign(nv, "X")
    _nv_playlist(nv, "p5", "Two", ["A", "X"])

    page = _edit(session, fake, lambda a: edits.show(session, a, "p5", offset=1, limit=1))

    assert page["song_count"] == 2
    assert page["next_offset"] is None
    [entry] = page["entries"]
    assert (entry.index, entry.song_id, entry.title, entry.track_id) == (1, "mf-X", "X", None)
    first = _edit(session, fake, lambda a: edits.show(session, a, "p5", limit=1))
    assert first["entries"][0].track_id == mix["A"].id
    assert first["next_offset"] == 1


UNLINKED_EDITS = {
    "add": (lambda s, a, t: edits.add(s, a, "p1", track_ids=[t["D"].id]), {"Mix": "ABCD"}),
    "remove": (lambda s, a, t: edits.remove(s, a, "p1", [1], ["mf-B"]), {"Mix": "AC"}),
    "reorder": (lambda s, a, t: edits.reorder(s, a, "p1", ["mf-C", "mf-B", "mf-A"]), {"Mix": "CBA"}),
    "rename": (lambda s, a, t: edits.rename(s, a, "p1", "Road"), {"Road": "ABC"}),
    "delete": (lambda s, a, t: edits.delete(s, a, "p1"), {}),
}  # fmt: skip


@pytest.mark.parametrize("name", UNLINKED_EDITS)
def test_an_edit_of_a_playlist_not_linked_yet_survives_the_next_sync(session, nv, fake, name):
    """A hub playlist of the same name, not yet linked (made by `playlists import` or `gaps playlist`):
    the edit links it first, so the sync's first union does not bring a removed track or the old name back."""
    tracks = {t: _track(session, nv, t) for t in "ABCD"}
    _nv_playlist(nv, "p1", "Mix", ["A", "B", "C"])
    _hub(session, "Mix", [tracks[t] for t in "ABC"])
    edit, expected = UNLINKED_EDITS[name]

    _edit(session, fake, lambda a: edit(session, a, tracks))

    player = {n: [f"mf-{t}" for t in titles] for n, titles in expected.items()}
    assert _nv_state(nv) == player
    assert _sync(session, fake) == []
    assert _nv_state(nv) == player
    assert {p.name: _members(session, p.name) for p in session.scalars(select(Playlist))} == {
        n: [tracks[t].id for t in titles] for n, titles in expected.items()
    }


def test_each_of_two_playlists_of_one_name_is_edited_on_its_own(session, nv, fake, mix):
    """Two "Mix" in the player: an edit of one, linked already or not, never touches the other."""
    _nv_playlist(nv, "p2", "Mix", ["D", "A"])
    a, b, c, d = (mix[t].id for t in "ABCD")

    _edit(session, fake, lambda ad: edits.remove(session, ad, "p2", [1], ["mf-A"]))
    _edit(session, fake, lambda ad: edits.add(session, ad, "p1", track_ids=[d]))

    player = {"p1": ("Mix", ["mf-A", "mf-B", "mf-C", "mf-D"]), "p2": ("Mix", ["mf-D"])}
    assert _nv_by_id(nv) == player
    assert _sync(session, fake) == []
    assert _nv_by_id(nv) == player
    assert _copies(session) == {"p1": ("Mix", [a, b, c, d]), "p2": ("Mix", [d])}


def test_a_playlist_only_named_like_a_followed_one_is_the_owners(session, nv, fake, mix):
    """The mirror was renamed and a new playlist took its old name: that one is edited and deleted freely."""
    _nv_playlist(nv, "p2", "Best", ["A"])
    hub = _hub(session, "Best", [mix["A"]])
    hub.source_key = "curated"
    _link(session, hub, "p2", [mix["A"].id])
    _follow(session, "Curated", FollowMode.MIRROR)
    _nv_playlist(nv, "p3", "Curated", ["B"])

    listed = {
        p["id"]: p["followed"]
        for p in _edit(session, fake, lambda a: edits.list_playlists(session, a))["playlists"]
    }
    assert listed == {"p1": None, "p2": "mirror of apple", "p3": None}
    _edit(session, fake, lambda a: edits.add(session, a, "p3", track_ids=[mix["C"].id]))
    _edit(session, fake, lambda a: edits.delete(session, a, "p3"))
    with pytest.raises(PlaylistEditError, match="mirrors apple"):
        _edit(session, fake, lambda a: edits.add(session, a, "p2", track_ids=[mix["C"].id]))


def test_a_remove_names_the_song_it_expects_at_each_index(session, nv, fake, mix):
    """The playlist changed since the AI read it: a bare index would remove another song, so it is refused."""
    with pytest.raises(PlaylistEditError, match=r"index 1 holds 'mf-B', not 'mf-C'"):
        _edit(session, fake, lambda a: edits.remove(session, a, "p1", [1], ["mf-C"]))
    assert fake.writes == []

    done = _edit(session, fake, lambda a: edits.remove(session, a, "p1", [2, 0], ["mf-C", "mf-A"]))
    assert [(e.index, e.song_id) for e in done["removed"]] == [(0, "mf-A"), (2, "mf-C")]
