"""The MusicBrainz client (#56): disk cache, one request a second, 503 retries, offline mode. No network."""

import io
import json
import urllib.error
import urllib.parse

import pytest

from airdrome.cloud.musicbrainz import api
from airdrome.cloud.musicbrainz.api import (
    LIST_TTL,
    MIN_INTERVAL,
    MusicBrainz,
    MusicBrainzError,
    NotCachedError,
    NotFoundError,
)
from airdrome.enums import Advisory


REL = "11111111-1111-1111-1111-111111111111"
ART = "22222222-2222-2222-2222-222222222222"


class Clock:
    """A fake monotonic clock that `sleep` advances, so throttling is observable without waiting."""

    def __init__(self) -> None:
        """Start at 100 s with no sleeps."""
        self.t = 100.0
        self.sleeps: list[float] = []

    def __call__(self) -> float:
        """The current time."""
        return self.t

    def sleep(self, seconds: float) -> None:
        """Record and advance."""
        self.sleeps.append(seconds)
        self.t += seconds


class Server:
    """Canned answers by URL path; records every URL asked. A list value answers in turn (errors too)."""

    def __init__(self, answers: dict[str, object]) -> None:
        """`answers` maps a path (after /ws/2/) to a body dict, an HTTP code, or a list of those."""
        self.answers = answers
        self.urls: list[str] = []

    def __call__(self, url: str) -> bytes:
        """Answer one GET."""
        self.urls.append(url)
        parsed = urllib.parse.urlsplit(url)
        path = parsed.path.removeprefix("/ws/2/")
        answer = self.answers[path]
        if isinstance(answer, list):
            answer = answer.pop(0)
        if isinstance(answer, int):
            raise urllib.error.HTTPError(url, answer, "error", {}, io.BytesIO(b""))  # ty: ignore[invalid-argument-type]
        if path == "release-group":  # a paged browse
            q = urllib.parse.parse_qs(parsed.query)
            offset, limit = int(q["offset"][0]), int(q["limit"][0])
            items = answer["release-groups"]  # ty: ignore[not-subscriptable]
            return json.dumps(
                {"release-groups": items[offset : offset + limit], "release-group-count": len(items)}
            ).encode()
        return json.dumps(answer).encode()


def _release_body() -> dict:
    """A two-disc release with credits and a release group."""
    return {
        "id": REL,
        "title": "Meteora",
        "artist-credit": [{"name": "Band", "joinphrase": " & "}, {"name": "Guest", "joinphrase": ""}],
        "release-group": {"id": "rg-1", "primary-type": "Album", "secondary-types": ["Remix"]},
        "media": [
            {
                "position": 1,
                "tracks": [{"position": 1, "title": "One", "length": 185000, "recording": {"id": "r1"}}],
            },
            {
                "position": 2,
                "tracks": [{"position": 1, "recording": {"id": "r2", "title": "Two", "length": None}}],
            },
        ],
    }


def _client(tmp_path, server: Server, clock: Clock | None = None, **kw) -> MusicBrainz:
    """A client over `server` with a fake clock and a cache under tmp_path."""
    clock = clock or Clock()
    return MusicBrainz(tmp_path / "mb", fetch=server, clock=clock, sleep=clock.sleep, now=clock, **kw)


def test_release_parsed_and_kept(tmp_path):
    server = Server({f"release/{REL}": _release_body()})
    mb = _client(tmp_path, server)

    first = mb.release(REL)
    again = _client(tmp_path, server).release(REL)  # a new client: the disk answers

    assert first == again
    assert len(server.urls) == 1
    assert first.artist == "Band & Guest"
    assert (first.release_group_mbid, first.primary_type, first.secondary_types) == (
        "rg-1",
        "Album",
        ("Remix",),
    )
    assert [(t.disc, t.position, t.title, t.recording_mbid, t.length) for t in first.tracks] == [
        (1, 1, "One", "r1", 185.0),
        (2, 1, "Two", "r2", None),
    ]
    assert "inc=recordings%2Bartist-credits%2Brelease-groups" in server.urls[0]
    assert "fmt=json" in server.urls[0]


def test_requests_start_a_second_apart(tmp_path):
    clock = Clock()
    server = Server({f"release/{REL}": _release_body(), f"artist/{ART}": {"name": "Band"}})
    mb = _client(tmp_path, server, clock)

    mb.release(REL)
    mb.artist_name(ART)

    assert clock.sleeps == [pytest.approx(MIN_INTERVAL)]


def test_503_is_retried_then_answered(tmp_path):
    clock = Clock()
    server = Server({f"release/{REL}": [503, 503, _release_body()]})
    mb = _client(tmp_path, server, clock)

    assert mb.release(REL).title == "Meteora"
    assert len(server.urls) == 3
    assert mb.requests == 3
    # The backoff pauses (2 s, then 4 s) are among the sleeps; the throttle adds none after them.
    assert [s for s in clock.sleeps if s >= 2] == [2.0, 4.0]


def test_503_gives_up_after_the_retries_and_keeps_nothing(tmp_path):
    server = Server({f"release/{REL}": [503] * (api.RETRIES + 1)})
    mb = _client(tmp_path, server)

    with pytest.raises(MusicBrainzError, match="HTTP 503"):
        mb.release(REL)
    assert not (tmp_path / "mb").exists() or not list((tmp_path / "mb").iterdir())


def test_404_is_not_found_and_not_retried(tmp_path):
    server = Server({f"release/{REL}": [404]})
    with pytest.raises(NotFoundError):
        _client(tmp_path, server).release(REL)
    assert len(server.urls) == 1


def test_offline_serves_the_cache_only(tmp_path):
    with pytest.raises(NotCachedError):
        _client(tmp_path, Server({}), offline=True).release(REL)

    _client(tmp_path, Server({f"release/{REL}": _release_body()})).release(REL)
    offline = _client(tmp_path, Server({}), offline=True)
    assert offline.release(REL).title == "Meteora"
    assert offline.requests == 0


def _groups(n: int) -> dict:
    """An artist browse answer of `n` release groups."""
    return {
        "release-groups": [
            {"id": f"g{i}", "title": f"G{i}", "primary-type": "Album", "artist-credit": [{"name": "Band"}]}
            for i in range(n)
        ]
    }


def test_release_groups_page_through_the_browse(tmp_path):
    server = Server({"release-group": _groups(150)})
    groups = _client(tmp_path, server).release_groups(ART)

    assert [g.mbid for g in groups] == [f"g{i}" for i in range(150)]
    assert len(server.urls) == 2


def test_lists_are_asked_again_after_a_week_releases_never(tmp_path):
    clock = Clock()
    server = Server({"release-group": _groups(1), f"release/{REL}": _release_body()})
    _client(tmp_path, server, clock).release_groups(ART)
    _client(tmp_path, server, clock).release(REL)
    clock.t += LIST_TTL + 1

    mb = _client(tmp_path, server, clock)
    mb.release_groups(ART)
    mb.release(REL)

    assert [u.split("?")[0].rsplit("/", 1)[-1] for u in server.urls] == [
        "release-group",
        REL,
        "release-group",
    ]


def test_refresh_asks_a_fresh_list_again(tmp_path):
    server = Server({"release-group": _groups(1), f"release/{REL}": _release_body()})
    _client(tmp_path, server).release_groups(ART)
    _client(tmp_path, server).release(REL)

    mb = _client(tmp_path, server, refresh=True)
    mb.release_groups(ART)
    mb.release(REL)  # a tracklist is kept for good, refresh or not

    assert len(server.urls) == 3


def test_offline_serves_a_stale_list(tmp_path):
    clock = Clock()
    server = Server({"release-group": _groups(1)})
    _client(tmp_path, server, clock).release_groups(ART)
    clock.t += LIST_TTL + 1

    assert [g.mbid for g in _client(tmp_path, Server({}), clock, offline=True).release_groups(ART)] == ["g0"]


def test_release_group_recordings_cover_every_edition(tmp_path):
    body = {
        "release-count": 2,
        "releases": [
            {"media": [{"tracks": [{"recording": {"id": "r1"}}, {"recording": {"id": "r2"}}]}]},
            {"media": [{"tracks": [{"recording": {"id": "r3"}}]}]},
        ],
    }
    assert _client(tmp_path, Server({"release": body})).release_group_recordings("rg") == {"r1", "r2", "r3"}


def test_artist_search_quotes_the_name(tmp_path):
    body = {"artists": [{"id": ART, "name": 'The "Band"', "score": 100, "disambiguation": "US rock"}]}
    server = Server({"artist": body})
    found = _client(tmp_path, server).search_artists('The "Band"')

    assert [(a.mbid, a.name, a.score) for a in found] == [(ART, 'The "Band"', 100)]
    assert urllib.parse.parse_qs(urllib.parse.urlsplit(server.urls[0]).query)["query"] == [
        'artist:"The \\"Band\\""'
    ]


def test_user_agent_names_only_the_application():
    assert api.USER_AGENT.startswith("airdrome/")
    assert api.USER_AGENT.endswith("( https://github.com/metheoryt/airdrome )")


@pytest.mark.parametrize(
    ("text", "want"),
    [
        ("explicit", "explicit"),
        ("Deluxe, Explicit", "explicit"),
        ("uncensored", "explicit"),
        ("album version \u2013 dirty", "explicit"),
        ("clean", "clean"),
        ("deluxe, clean", "clean"),
        ("cleaned", "clean"),
        ("censored version", "clean"),
        ("amended version", "clean"),
        ("album version, edited", "clean"),
        ("clean lyrics", "clean"),
        ("radio edit", None),
        ("uncredited instrumental", None),
        ("unedited remix", None),
        ("live, Toronto, edited banter", None),
        ("uncensored cover", None),
        ("with 'clean' vocals", None),
        ("explicit or clean", None),
        ("clean except for 2 explicit tracks", None),
        ("", None),
    ],
)
def test_disambiguation_advisory(text, want):
    assert api.disambiguation_advisory(text) == (Advisory(want) if want else None)


def test_a_track_takes_its_recordings_mark_else_its_releases(tmp_path):
    body = _release_body()
    body["disambiguation"] = "clean"
    body["media"][0]["tracks"][0]["recording"]["disambiguation"] = "explicit"
    client = _client(tmp_path, Server({f"release/{body['id']}": body}), Clock())
    first, *rest = client.release(body["id"]).tracks
    assert first.advisory == Advisory.EXPLICIT
    assert rest and all(t.advisory == Advisory.CLEAN for t in rest)
