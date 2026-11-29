"""The live play pull from the ListenBrainz API, and a Navidrome-made listen counted once (#47)."""

import io
import json
import urllib.error
from datetime import UTC, datetime

import pytest
from pydantic import SecretStr
from sqlalchemy import delete, func, select
from typer.testing import CliRunner

from airdrome.cloud.listenbrainz import api
from airdrome.cloud.listenbrainz.api import ListenBrainzClient, ListenBrainzError
from airdrome.cloud.listenbrainz.scrobble import ListenBrainzScrobble
from airdrome.conf import settings
from airdrome.enums import DecisionOrigin, Source
from airdrome.models import AliasReject, TrackAlias, TrackAliasScrobble, TrackFile, TrackPlay
from airdrome.navidrome.models import Album, Annotation, MediaFile, Scrobbles
from airdrome.navidrome.sync.tracks import TrackSyncer
from airdrome.normalize.dedup.decisions import alias_key, key_text
from airdrome.scrobbles.pull import REFETCH, pull_start, store_listens
from airdrome.terminal.app import app
from tests.factories import make_track
from tests.test_cli_dry_run import _assert_dry_then_real, _count, cli  # noqa: F401 (the fixture)
from tests.test_navidrome_sync import LIB_PATH, _annotation, _seed_navidrome, nv_session  # noqa: F401


T0 = 1_780_000_000  # 2026-05-28, before the export's end in the live DB; any fixed moment works
TOKEN = "s3cret-user-token"


def _raw(ts: int, title: str = "Song", *, client: str | None = None, artist: str = "Artist") -> dict:
    """One listen as the API returns it."""
    additional = {"submission_client": client} if client else {}
    return {
        "listened_at": ts,
        "recording_msid": f"msid-{ts}",
        "track_metadata": {
            "track_name": title,
            "artist_name": artist,
            "release_name": "Album",
            "additional_info": additional,
        },
    }


class FakeServer(ListenBrainzClient):
    """The API's paging, in memory: the oldest `PAGE_SIZE` listens after `min_ts`, newest first."""

    def __init__(self, listens: list[dict]) -> None:
        """Serve `listens`; record every `min_ts` asked for."""
        super().__init__("someone", SecretStr(TOKEN))
        self.store = listens
        self.asked: list[int] = []

    def _get_page(self, min_ts: int) -> list[dict]:
        """Mimic `fetch_listens` with a `min_ts`: ascending in the database, reversed in the answer."""
        self.asked.append(min_ts)
        after = sorted(
            (li for li in self.store if li["listened_at"] > min_ts), key=lambda li: li["listened_at"]
        )
        return list(reversed(after[: api.PAGE_SIZE]))


@pytest.fixture()
def small_pages(monkeypatch: pytest.MonkeyPatch) -> None:
    """Two listens per page, so every test pages."""
    monkeypatch.setattr(api, "PAGE_SIZE", 2)


def _scrobbles(session) -> list[TrackAliasScrobble]:
    """Every stored scrobble, oldest first."""
    return list(session.scalars(select(TrackAliasScrobble).order_by(TrackAliasScrobble.date)))


# --- the client ------------------------------------------------------------------------------------------


def test_client_pages_forward_through_every_listen(small_pages) -> None:
    """Five listens in pages of two: all of them, each once, and the first page starts at 1 (not 0)."""
    server = FakeServer([_raw(T0 + i) for i in range(5)])
    got = [int(li.listened_at.timestamp()) for li in server.listens(None)]
    assert sorted(got) == [T0 + i for i in range(5)]
    assert server.asked[0] == 1  # `min_ts=0` would make the server return the latest listens instead
    assert server.asked[1:] == [T0 + 1, T0 + 3, T0 + 4]


def test_client_starts_after_the_given_moment(small_pages) -> None:
    """`after` is exclusive, as the API's `min_ts` is."""
    server = FakeServer([_raw(T0 + i) for i in range(5)])
    got = [int(li.listened_at.timestamp()) for li in server.listens(datetime.fromtimestamp(T0 + 2, UTC))]
    assert sorted(got) == [T0 + 3, T0 + 4]


class _Response(io.BytesIO):
    """A urlopen answer with headers."""

    def __init__(self, body: dict, headers: dict | None = None) -> None:
        super().__init__(json.dumps(body).encode())
        self.headers = headers or {}


def test_token_goes_only_into_the_header_and_a_429_is_waited_out(monkeypatch) -> None:
    """The request carries `Token <token>` in Authorization, never in the URL; a 429 sleeps then retries."""
    requests = []
    answers = [
        urllib.error.HTTPError("u", 429, "slow down", {"X-RateLimit-Reset-In": "7"}, None),  # ty: ignore[invalid-argument-type]
        _Response({"payload": {"listens": [_raw(T0)]}}),
        _Response({"payload": {"listens": []}}),
    ]

    def urlopen(request, timeout):
        requests.append(request)
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    slept = []
    monkeypatch.setattr(api.urllib.request, "urlopen", urlopen)
    client = ListenBrainzClient("someone", SecretStr(TOKEN), sleep=slept.append)
    assert [int(li.listened_at.timestamp()) for li in client.listens(None)] == [T0]
    assert slept == [7.0]
    assert all(r.get_header("Authorization") == f"Token {TOKEN}" for r in requests)
    assert all(TOKEN not in r.full_url for r in requests)


@pytest.mark.parametrize(
    ("error", "message"),
    [
        (urllib.error.HTTPError("u", 401, "no", {}, None), "rejected the user token"),  # ty: ignore[invalid-argument-type]
        (urllib.error.URLError(f"connection reset while sending {TOKEN}"), "request failed: URLError"),
    ],
)
def test_errors_never_name_the_token(monkeypatch, error, message) -> None:
    """A failure is a `ListenBrainzError` whose message (and suppressed cause) carry no token."""

    def urlopen(request, timeout):
        raise error

    monkeypatch.setattr(api.urllib.request, "urlopen", urlopen)
    with pytest.raises(ListenBrainzError) as info:
        list(ListenBrainzClient("someone", SecretStr(TOKEN)).listens(None))
    assert message in str(info.value)
    assert TOKEN not in str(info.value)
    assert info.value.__cause__ is None


# --- the pull --------------------------------------------------------------------------------------------


def _listens(raws: list[dict]) -> list[ListenBrainzScrobble]:
    return [ListenBrainzScrobble.model_validate(r) for r in raws]


def test_pull_is_incremental_and_a_rerun_stores_nothing(session, small_pages) -> None:
    """First pull stores every listen as a play; the next starts `REFETCH` before the newest and adds none."""
    track = make_track(session, "Song", "Artist", "Album")
    server = FakeServer([_raw(T0 + 60 * i) for i in range(5)])

    assert pull_start(session) is None  # nothing stored yet: fetch everything
    first = store_listens(session, server.listens(pull_start(session)))
    assert (first.fetched, first.stored, first.plays) == (5, 5, 5)
    assert session.scalar(select(func.count()).where(TrackPlay.track_id == track.id)) == 5

    newest = datetime.fromtimestamp(T0 + 240, UTC)
    assert pull_start(session) == newest - REFETCH
    again = store_listens(session, server.listens(pull_start(session)))
    assert (again.stored, again.plays) == (0, 0)
    assert again.known == again.fetched == 5  # all inside the refetch window, and all stored already

    server.store.append(_raw(T0 + 600))  # a new listen arrives
    third = store_listens(session, server.listens(pull_start(session)))
    assert (third.stored, third.plays) == (1, 1)
    assert len(_scrobbles(session)) == 6


def test_a_late_listen_inside_the_refetch_window_is_caught(session) -> None:
    """A listen that reached ListenBrainz after newer ones (older timestamp) is still stored next time."""
    make_track(session, "Song", "Artist", "Album")
    server = FakeServer([_raw(T0 + 3600)])
    store_listens(session, server.listens(pull_start(session)))

    server.store.append(_raw(T0 + 60))  # submitted late, listened an hour before the stored one
    late = store_listens(session, server.listens(pull_start(session)))
    assert late.stored == 1


def test_a_navidrome_listen_is_a_navidrome_scrobble(session) -> None:
    """`submission_client = navidrome` makes the scrobble and play Navidrome's; others stay ListenBrainz."""
    make_track(session, "Song", "Artist", "Album")
    stats = store_listens(
        session, _listens([_raw(T0, client="navidrome"), _raw(T0 + 300, client="listenbrainz")])
    )
    assert stats.from_navidrome == 1
    assert [sc.platform for sc in _scrobbles(session)] == [Source.NAVIDROME, Source.LISTENBRAINZ]
    plays = session.scalars(select(TrackPlay).order_by(TrackPlay.played_at)).all()
    assert [p.platform for p in plays] == [Source.NAVIDROME, Source.LISTENBRAINZ]
    # Both count as listens that came through ListenBrainz when the next pull picks its start.
    assert pull_start(session) == datetime.fromtimestamp(T0 + 300, UTC) - REFETCH


def test_one_moment_under_two_names_is_one_scrobble(session) -> None:
    """Two listens at the same second (different names) in one batch: the first is stored, nothing breaks."""
    stats = store_listens(session, _listens([_raw(T0, "First"), _raw(T0, "Second")]))
    assert (stats.stored, stats.known) == (1, 1)
    assert [sc.alias.title for sc in _scrobbles(session)] == ["First"]


def test_pull_matches_only_the_aliases_it_touched(session) -> None:
    """An older unbound alias is left for `land`; the pulled one is matched and its play copied."""
    make_track(session, "Old", "Artist", "Album")
    make_track(session, "Song", "Artist", "Album")
    old = TrackAlias(title="Old", artist="Artist", album="Album")
    session.add(old)
    session.flush()

    stats = store_listens(session, _listens([_raw(T0)]))
    assert (stats.matched, stats.unmatched, stats.plays) == (1, 0, 1)
    assert old.track_id is None


def test_pull_never_binds_a_rejected_alias(session) -> None:
    """A pulled listen of a rejected alias is stored, but neither matched nor played."""
    make_track(session, "Song", "Artist", "Album")
    store_listens(session, _listens([_raw(T0)]))
    alias = session.scalars(select(TrackAlias)).one()
    alias.track_id = None
    session.execute(delete(TrackPlay))
    session.add(
        AliasReject(key=key_text(alias_key(alias)), decided_at=datetime.now(UTC), origin=DecisionOrigin.MCP)
    )
    session.flush()

    stats = store_listens(session, _listens([_raw(T0 + 300)]))
    assert (stats.stored, stats.plays) == (1, 0)
    assert alias.track_id is None


# --- navi push: one listen, counted once -----------------------------------------------------------------


def _main_with_play(session, at: int, platform: Source) -> None:
    """A track whose main file is Navidrome's `mf1`, with one play at `at`."""
    track = make_track(session, "Song", "Test Artist", "Test Album")
    session.add(
        TrackFile(source_path="/src/song.mp3", track_id=track.id, is_main=True, library_path=LIB_PATH)
    )
    session.add(TrackPlay(track_id=track.id, played_at=datetime.fromtimestamp(at, UTC), platform=platform))
    session.flush()


def _other_file(nvs, *, missing: bool = False) -> MediaFile:
    """A second Navidrome file of the same song (a copy the user played, not airdrome's main)."""
    mf = MediaFile(
        id="mf2",
        path="Music/Test Artist/Test Album/song copy.mp3",
        title="Song",
        artist="Test Artist",
        album="Test Album",
        album_id=nvs.get(Album, "alb1").id,
        birth_time=datetime(2020, 1, 1, tzinfo=UTC),
        created_at=datetime(2020, 1, 1, tzinfo=UTC),
        duration=180.0,
        size=1000,
        missing=missing,
    )
    nvs.add(mf)
    nvs.flush()
    return mf


def _rows(nvs, mf_id: str) -> int:
    return nvs.scalar(select(func.count()).select_from(Scrobbles).where(Scrobbles.media_file_id == mf_id))


def test_navidrome_play_on_the_main_file_counts_once(session, nv_session) -> None:  # noqa: F811 (the fixture)
    """Navidrome's own scrobble and the same listen back from ListenBrainz (same second) are one play."""
    user = _seed_navidrome(nv_session)
    nv_session.add(Scrobbles(user_id=user.id, media_file_id="mf1", submission_time=T0))
    _main_with_play(session, T0, Source.NAVIDROME)

    TrackSyncer("me").sync_all(session, nv_session)
    assert _rows(nv_session, "mf1") == 1
    ann = _annotation(nv_session, user)
    assert ann is not None and ann.play_count == 1


def test_navidrome_play_on_another_file_is_not_added_to_the_main(session, nv_session) -> None:  # noqa: F811 (the fixture)
    """Played from a copy Navidrome also shows: the copy keeps it, the main does not get it twice."""
    user = _seed_navidrome(nv_session)
    _other_file(nv_session)
    nv_session.add(Scrobbles(user_id=user.id, media_file_id="mf2", submission_time=T0))
    _main_with_play(session, T0, Source.NAVIDROME)

    TrackSyncer("me").sync_all(session, nv_session)
    assert (_rows(nv_session, "mf1"), _rows(nv_session, "mf2")) == (0, 1)


def test_navidrome_play_is_pushed_when_navidrome_lost_it(session, nv_session) -> None:  # noqa: F811 (the fixture)
    """A fresh Navidrome DB, or one whose file holding the play is gone: the play goes on the main file."""
    user = _seed_navidrome(nv_session)
    _other_file(nv_session, missing=True)
    nv_session.add(Scrobbles(user_id=user.id, media_file_id="mf2", submission_time=T0))
    _main_with_play(session, T0, Source.NAVIDROME)

    TrackSyncer("me").sync_all(session, nv_session)
    assert _rows(nv_session, "mf1") == 1


def test_other_plays_keep_the_per_file_rule(session, nv_session) -> None:  # noqa: F811 (the fixture)
    """A Spotify listen at a second some other file holds is still added to the main file."""
    user = _seed_navidrome(nv_session)
    _other_file(nv_session)
    nv_session.add(Scrobbles(user_id=user.id, media_file_id="mf2", submission_time=T0))
    _main_with_play(session, T0, Source.LISTENBRAINZ)

    TrackSyncer("me").sync_all(session, nv_session)
    assert _rows(nv_session, "mf1") == 1
    assert nv_session.scalar(select(Annotation.play_count).where(Annotation.item_id == "mf1")) == 1


# --- the command -----------------------------------------------------------------------------------------


@pytest.fixture()
def lb_account(monkeypatch: pytest.MonkeyPatch) -> FakeServer:
    """A configured account whose API is the in-memory server (the suite never reaches the network)."""
    server = FakeServer([_raw(T0), _raw(T0 + 300, client="navidrome")])
    monkeypatch.setattr(settings, "listenbrainz_user", "someone")
    monkeypatch.setattr(settings, "listenbrainz_user_token", SecretStr(TOKEN))
    monkeypatch.setattr(ListenBrainzClient, "_get_page", lambda self, min_ts: server._get_page(min_ts))
    return server


def test_sync_listenbrainz_dry_run(cli, session, lb_account) -> None:  # noqa: F811 (the fixture)
    """`sync listenbrainz -n` stores no scrobble; without `-n` it stores both and reports them."""
    _assert_dry_then_real(cli, session, ["sync", "listenbrainz"], lambda: _count(session, TrackAliasScrobble))
    assert _count(session, TrackAliasScrobble) == 2


def test_sync_listenbrainz_since(cli, session, lb_account) -> None:  # noqa: F811
    """`--since` overrides the start: only the listen after it is fetched."""
    since = datetime.fromtimestamp(T0 + 60, UTC)
    out = cli("sync", "listenbrainz", "--since", f"{since:%Y-%m-%dT%H:%M:%S}")
    assert "1 fetched" in out
    assert lb_account.asked[0] == T0 + 60


def test_sync_listenbrainz_needs_an_account(cli, monkeypatch) -> None:  # noqa: F811
    """No `LISTENBRAINZ_USER`: exit 1, nothing fetched."""
    monkeypatch.setattr(settings, "listenbrainz_user", None)
    result = CliRunner().invoke(app, ["sync", "listenbrainz"])
    assert result.exit_code == 1
    assert "LISTENBRAINZ_USER" in result.output


def test_sync_listenbrainz_failure_never_prints_the_token(cli, session, monkeypatch) -> None:  # noqa: F811
    """A network failure exits 1 and stores nothing; the token reaches neither the output nor a traceback."""
    monkeypatch.setattr(settings, "listenbrainz_user", "someone")
    monkeypatch.setattr(settings, "listenbrainz_user_token", SecretStr(TOKEN))

    def urlopen(request, timeout):
        raise urllib.error.URLError(f"reset while sending {request.get_header('Authorization')}")

    monkeypatch.setattr(api.urllib.request, "urlopen", urlopen)
    result = CliRunner().invoke(app, ["sync", "listenbrainz"])
    assert result.exit_code == 1
    assert TOKEN not in result.output
    assert TOKEN not in repr(result.exception)
    assert _count(session, TrackAliasScrobble) == 0
