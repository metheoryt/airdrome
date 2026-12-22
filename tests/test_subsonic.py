"""The library player through its Subsonic API (#91): what the other playlist tests do not reach.

Those already run through `SubsonicAdapter` against the fake server; these pin the adapter's own rules: writes
held until `commit`, a dry run that cannot write, real paths or no run, the user's own playlists only, and
credentials that never leave the request body.
"""

import json
import urllib.error

import pytest
from pydantic import SecretStr

from airdrome.playlists.adapter import ExternalTrackRef
from airdrome.subsonic.adapter import SongPathsError, SubsonicAdapter
from airdrome.subsonic.client import SubsonicClient, SubsonicError
from tests.subsonic_fake import PASSWORD, ROOT, FakeSubsonic, NavidromeStore
from tests.test_playlist_names import _nv_playlist, _nv_state, _track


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
    """A caller that forgets to stop before a write fails loudly, and nothing reaches the player."""
    _track(session, nv, "A")
    _nv_playlist(nv, "p1", "One", ["A"])

    with _adapter(session, fake, dry_run=True) as adapter:
        with pytest.raises(RuntimeError, match="dry run"):
            adapter.create("New", ["mf-A"])
        for hold in (
            lambda: adapter.replace_tracks("p1", []),
            lambda: adapter.rename("p1", "Two"),
            lambda: adapter.delete("p1"),
        ):
            hold()
            with pytest.raises(RuntimeError, match="dry run"):
                adapter.commit()

    assert (fake.writes, adapter.write_calls) == ([], 0)
    assert _nv_state(nv) == {"One": ["mf-A"]}


def test_track_edits_and_deletions_wait_for_commit(session, nv, fake):
    """Held edits show in the adapter's reads, reach the player on `commit`; `rollback` drops them."""
    _track(session, nv, "A")
    _track(session, nv, "B")
    _nv_playlist(nv, "p1", "One", ["A"])
    _nv_playlist(nv, "p2", "Two", ["B"])

    with _adapter(session, fake) as adapter:
        adapter.replace_tracks("p1", [ExternalTrackRef(id="mf-A"), ExternalTrackRef(id="mf-B")])
        adapter.delete("p2")
        assert [r.id for r in adapter.get_track_refs("p1")] == ["mf-A", "mf-B"]
        assert adapter.get("p2") is None
        assert fake.writes == []
        adapter.rollback()
        assert _nv_state(nv) == {"One": ["mf-A"], "Two": ["mf-B"]}

        adapter.replace_tracks("p1", [ExternalTrackRef(id="mf-B")])
        adapter.delete("p2")
        adapter.commit()

    assert fake.writes == ["createPlaylist", "deletePlaylist"]  # one whole list, then the deletion
    assert _nv_state(nv) == {"One": ["mf-B"]}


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


def test_create_is_immediate(session, nv, fake):
    """The copy needs the player's id, so `create` is the one write that does not wait."""
    _track(session, nv, "A")

    with _adapter(session, fake) as adapter:
        ext = adapter.create("Fresh", ["mf-A"])

    assert ext.name == "Fresh"
    assert fake.store.get(ext.id).songs == ["mf-A"]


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


def test_removing_every_track_empties_the_playlist_in_the_player(session, nv, fake):
    """A whole list of nothing: Navidrome keeps the list when `createPlaylist` names no song, so the
    adapter removes by position instead (measured on 0.65.0, #92)."""
    _track(session, nv, "A")
    _track(session, nv, "B")
    _nv_playlist(nv, "p1", "Mix", ["A", "B", "A"])

    with _adapter(session, fake) as adapter:
        adapter.replace_tracks("p1", [])
        adapter.commit()

    assert _nv_state(nv) == {"Mix": []}
