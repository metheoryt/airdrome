"""The library player through its Subsonic API (#91): what the shared engine tests do not reach.

The engine tests (`test_playlist_sync`, `test_orchestrator`, `test_playlist_names`) already run through
`SubsonicAdapter` against the fake server; these pin the adapter's own rules: writes held until `commit`,
a dry run that calls nothing, real paths or no run, the user's own playlists only, and credentials that
never leave the request body.
"""

import json
import urllib.error

import pytest
from pydantic import SecretStr
from sqlalchemy import select

from airdrome.models import Playlist, PlaylistLink
from airdrome.playlists.adapter import ExternalTrackRef
from airdrome.playlists.orchestrator import reconcile
from airdrome.subsonic.adapter import SongPathsError, SubsonicAdapter
from airdrome.subsonic.client import SubsonicClient, SubsonicError
from tests.subsonic_fake import PASSWORD, ROOT, FakeSubsonic, NavidromeStore
from tests.test_playlist_names import _hub, _link, _members, _nv_playlist, _nv_state, _track


@pytest.fixture
def fake(nv):
    """A fake Subsonic server over the test's Navidrome file."""
    with FakeSubsonic(NavidromeStore(nv.get_bind())).serve() as server:
        yield server


def _adapter(session, fake, *, dry_run: bool = False) -> SubsonicAdapter:
    """A Subsonic adapter on the fake, as the owner."""
    return SubsonicAdapter(
        session, SubsonicClient(fake.url, "owner", SecretStr(PASSWORD)), ROOT, dry_run=dry_run
    )


def test_a_dry_run_makes_no_write_call(session, nv, fake):
    """`-n` with a fold, a deleted link and a playlist to create: the player is read, never written."""
    a, b = _track(session, nv, "A"), _track(session, nv, "B")
    _nv_playlist(nv, "p1", "Untitled", ["A"])
    _nv_playlist(nv, "p2", "untitled", ["B"])
    gone = _hub(session, "Gone", [b])
    _link(session, gone, "missing", [b.id])
    _hub(session, "New", [a, b])
    before = _nv_state(nv)

    with _adapter(session, fake, dry_run=True) as adapter:
        reconcile(session, [adapter], dry_run=True)

    assert fake.writes == []
    assert _nv_state(nv) == before


def test_track_edits_and_deletions_wait_for_commit(session, nv, fake):
    """Held edits show in the adapter's reads, reach the player on `commit`; `rollback` drops them."""
    _track(session, nv, "A")
    _track(session, nv, "B")
    _nv_playlist(nv, "p1", "One", ["A"])
    _nv_playlist(nv, "p2", "Two", ["B"])

    with _adapter(session, fake) as adapter:
        adapter.add_track("p1", ExternalTrackRef(id="mf-B"))
        adapter.delete("p2")
        assert [r.id for r in adapter.get_track_refs("p1")] == ["mf-A", "mf-B"]
        assert adapter.get("p2") is None
        assert fake.writes == []
        adapter.rollback()
        assert _nv_state(nv) == {"One": ["mf-A"], "Two": ["mf-B"]}

        adapter.add_track("p1", ExternalTrackRef(id="mf-B"))
        adapter.remove_track("p1", ExternalTrackRef(id="mf-A"))
        adapter.delete("p2")
        adapter.commit()

    assert fake.writes == ["createPlaylist", "deletePlaylist"]  # one whole list, then the deletion
    assert _nv_state(nv) == {"One": ["mf-B"]}


def test_a_fold_reaches_the_player_only_after_airdrome_committed(session, nv, fake, monkeypatch):
    """A crash right after airdrome's commit of a fold: the player still has both playlists, no link is lost.

    Writing the deletion at once would leave airdrome's uncommitted links pointing at a deleted playlist,
    which the next sync reads as "deleted in the player" and drops the hub playlist.
    """
    _track(session, nv, "A")
    _track(session, nv, "B")
    _nv_playlist(nv, "p1", "Untitled", ["A"])
    _nv_playlist(nv, "p2", "untitled", ["B"])
    adapter = _adapter(session, fake)

    def crash() -> None:
        raise RuntimeError("power cut")

    monkeypatch.setattr(adapter, "commit", crash)
    with adapter, pytest.raises(RuntimeError, match="power cut"):
        reconcile(session, [adapter])

    assert fake.writes == []
    assert _nv_state(nv) == {"Untitled": ["mf-A"], "untitled": ["mf-B"]}


def test_a_run_without_real_paths_stops_before_any_write(session, nv, fake):
    """Paths made from tags would read every track as missing from the player: the run is refused."""
    _track(session, nv, "A")
    fake.real_path = False

    with pytest.raises(SongPathsError, match="Report Real Path"), _adapter(session, fake):
        pass
    assert fake.writes == []


def test_the_song_index_reads_every_page_even_a_capped_one(session, nv, fake, monkeypatch):
    """A server that answers fewer songs than asked per page: every song is still indexed, none skipped."""
    tracks = [_track(session, nv, t) for t in "ABCDE"]
    monkeypatch.setattr("airdrome.subsonic.adapter.PAGE", 3)
    fake.page_cap = 2

    with _adapter(session, fake) as adapter:
        assert [adapter.from_canonical_track(t.id) for t in tracks] == [
            ExternalTrackRef(id=f"mf-{t}") for t in "ABCDE"
        ]


def test_a_playlist_song_the_search_skips_still_maps_to_its_track(session, nv, fake):
    """A file the player marks missing is left out of its search, but a playlist entry names its path.

    Read as "not airdrome's", it would drop out of the hub on the next merge (base 1, theirs 0).
    """
    a, b = _track(session, nv, "A"), _track(session, nv, "B")
    _nv_playlist(nv, "p1", "Mix", ["A", "B"])
    hub = _hub(session, "Mix", [a, b])
    _link(session, hub, "p1", [a.id, b.id])
    fake.missing = {"mf-B"}

    with _adapter(session, fake) as adapter:
        reconcile(session, [adapter])

    assert _nv_state(nv) == {"Mix": ["mf-A", "mf-B"]}
    assert _members(session, "Mix") == [a.id, b.id]


def test_only_the_users_own_playlists_are_listed_and_smart_ones_are_locked(session, nv, fake):
    """Another user's public playlist is not the owner's; a smart one is the player's own (readonly)."""
    from airdrome.navidrome.models import User

    nv.add(User(id="u2", user_name="guest"))
    nv.commit()
    _nv_playlist(nv, "mine", "Mine", [])
    _nv_playlist(nv, "smart", "Mix", [], rules='{"all": []}')
    from airdrome.navidrome.models import Playlist as NVPlaylist

    nv.add(NVPlaylist(id="theirs", name="Theirs", owner_id="u2", public=True))
    nv.commit()

    with _adapter(session, fake) as adapter:
        listed = {p.id: p.locked for p in adapter.list_playlists()}
        assert listed == {"mine": False, "smart": True}
        assert adapter.get("theirs") is None


def test_create_is_immediate_and_carries_the_comment(session, nv, fake):
    """The link needs the player's id, so `create` is the one write that does not wait."""
    pl = Playlist(name="Fresh", description="for the road")
    session.add(pl)
    session.flush()

    with _adapter(session, fake) as adapter:
        ext = adapter.create(pl)

    assert ext.name == "Fresh"
    assert fake.store.get(ext.id).comment == "for the road"


def test_credentials_stay_in_the_body_and_out_of_every_error(session, nv, fake):
    """The URL carries no parameter, and a failed call names the server and the call, never a secret."""
    seen: list[tuple[str, bytes]] = []

    def post(url: str, body: bytes) -> bytes:
        seen.append((url, body))
        return json.dumps(
            {"subsonic-response": {"status": "failed", "error": {"code": 40, "message": "no"}}}
        ).encode()

    client = SubsonicClient("http://player:4533/", "owner", SecretStr("hunter2"), post=post)
    with pytest.raises(SubsonicError) as err:
        client.call("getPlaylists")
    url, body = seen[0]
    assert url == "http://player:4533/rest/getPlaylists"
    assert b"hunter2" not in body and b"t=" in body and b"s=" in body
    token = dict(p.split("=") for p in body.decode().split("&"))["t"]
    assert "hunter2" not in str(err.value) and token not in str(err.value)


def test_an_unreachable_player_fails_with_a_clear_error(session):
    """No player at the URL: a `SubsonicError` naming the server, nothing queued."""

    def post(url: str, body: bytes) -> bytes:
        raise urllib.error.URLError("connection refused")

    client = SubsonicClient("http://player:4533", "owner", SecretStr("hunter2"), post=post)
    with pytest.raises(SubsonicError, match=r"cannot reach http://player:4533"):
        SubsonicAdapter(session, client, ROOT).__enter__()


def test_existing_links_carry_over_when_the_setting_flips(session, nv, fake):
    """A playlist synced through the database is the same one through the API: same id, no write."""
    from tests.test_playlist_names import _sync_navidrome

    a = _track(session, nv, "A")
    _hub(session, "Mix", [a])
    _sync_navidrome(session)  # through the SQLite adapter (this test is not parametrized)
    link = session.scalars(select(PlaylistLink)).one()

    with _adapter(session, fake) as adapter:
        reconcile(session, [adapter])

    assert fake.writes == []
    assert session.scalars(select(PlaylistLink)).one().external_id == link.external_id


def test_removing_every_track_empties_the_playlist_in_the_player(session, nv, fake):
    """A whole list of nothing: Navidrome keeps the list when `createPlaylist` names no song, so the
    adapter removes by position instead (measured on 0.65.0, #92)."""
    _track(session, nv, "A")
    _track(session, nv, "B")
    _nv_playlist(nv, "p1", "Mix", ["A", "B", "A"])

    with _adapter(session, fake) as adapter:
        adapter.remove_track("p1", ExternalTrackRef(id="mf-A"))
        adapter.remove_track("p1", ExternalTrackRef(id="mf-B"))
        adapter.commit()

    assert _nv_state(nv) == {"Mix": []}
