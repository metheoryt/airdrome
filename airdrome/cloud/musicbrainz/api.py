"""A small MusicBrainz web service client: rate-limited, retrying, every answer kept on disk.

docs/model.md *Gap*. MusicBrainz allows one request a second per client and answers 503 beyond it, so
requests start at least `MIN_INTERVAL` apart and a 503 (or a network failure) is retried with a growing
pause. Every answer is kept as one JSON file per request URL under the cache directory, so a rerun asks
nothing again: a release's tracklist is kept for good, the lists that grow (an artist's release groups,
an artist search) are asked again after `LIST_TTL`. An error is never kept.

`offline=True` is the AI tools' mode: it serves only what is kept (a stale list too) and raises
`NotCached` for the rest, so an MCP call never waits on the network; the CLI fetches.
"""

import hashlib
import http.client
import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path

from airdrome.enums import Advisory


BASE_URL = "https://musicbrainz.org/ws/2/"
MIN_INTERVAL = 1.0  # MusicBrainz: at most one request per second
TIMEOUT = 30  # seconds per request
RETRIES = 4  # attempts after the first, on a 503 / 429 or a network failure
BACKOFF = 2.0  # seconds before the first retry, doubled each time
LIST_TTL = 7 * 24 * 3600.0  # an artist's release groups (and a search) are asked again after a week
BROWSE_LIMIT = 100  # MusicBrainz's page size cap for browse requests
RELEASE_BROWSE_LIMIT = 25  # a page of releases with their recordings stays small


def _user_agent() -> str:
    """The generic User-Agent MusicBrainz asks for: the application, its version and where it lives."""
    try:
        v = version("airdrome")
    except PackageNotFoundError:
        v = "dev"
    return f"airdrome/{v} ( https://github.com/metheoryt/airdrome )"


USER_AGENT = _user_agent()

type Fetch = Callable[[str], bytes]
"""GET one URL and return the body; raises `urllib.error.HTTPError` / `URLError` / `OSError` on failure."""


class MusicBrainzError(RuntimeError):
    """A request failed for good (after its retries), or MusicBrainz answered something unreadable."""


class NotFoundError(MusicBrainzError):
    """MusicBrainz knows no entity with this id (HTTP 404)."""


class NotCachedError(MusicBrainzError):
    """Offline, and no answer to this request is kept on disk yet."""


@dataclass(frozen=True)
class ReleaseTrack:
    """One tracklist entry of a release: where it sits, what it is called, and its recording."""

    disc: int
    position: int
    title: str
    artist: str
    recording_mbid: str
    length: float | None  # seconds
    # The tracklist entry's own id (Picard's "MusicBrainz Release Track Id"): the tagging hint (#66).
    track_mbid: str = ""
    # Explicit or clean, by the recording's disambiguation, else the release's; None when neither says.
    advisory: Advisory | None = None


@dataclass(frozen=True)
class Release:
    """One release (an edition) with its release group and its tracklist in order."""

    mbid: str
    title: str
    artist: str
    release_group_mbid: str | None
    primary_type: str | None
    secondary_types: tuple[str, ...]
    tracks: tuple[ReleaseTrack, ...]
    # What picks the original among equally matching editions (#66): when, where, how official, on what.
    date: str = ""
    country: str = ""
    status: str | None = None
    formats: tuple[str, ...] = ()
    disambiguation: str = ""


@dataclass(frozen=True)
class ReleaseGroup:
    """One release group (every edition of an album, EP, single...) as an artist's browse lists it."""

    mbid: str
    title: str
    artist: str
    primary_type: str | None
    secondary_types: tuple[str, ...]
    first_release_date: str


@dataclass(frozen=True)
class ArtistMatch:
    """One artist search result."""

    mbid: str
    name: str
    disambiguation: str
    score: int


def _credit(credits: list[dict] | None) -> str:
    """An artist credit as MusicBrainz prints it: each name followed by its join phrase."""
    return "".join(c.get("name", "") + c.get("joinphrase", "") for c in credits or [])


# MusicBrainz marks explicit / clean as free text in a disambiguation ("deluxe, clean", "album version,
# edited"). "radio edit" is a shorter cut, not a censored one; "censored cover" is about the artwork.
_NOT_ABOUT_LYRICS = re.compile(
    r"\b(un)?censored (cover|faces)|\bexplicit cover|\bclean\W? vocals|edited banter"
)
_EXPLICIT = re.compile(r"\b(explicit|uncensored|dirty)\b")
_CLEAN = re.compile(r"\b(clean|cleaned|censored|amended|edited)\b")


def disambiguation_advisory(text: str | None) -> Advisory | None:
    """The advisory a disambiguation states; None when it says neither, or both."""
    text = _NOT_ABOUT_LYRICS.sub("", (text or "").casefold())
    explicit, clean = bool(_EXPLICIT.search(text)), bool(_CLEAN.search(text))
    if explicit == clean:
        return None
    return Advisory.EXPLICIT if explicit else Advisory.CLEAN


def _tracks(body: dict) -> tuple[ReleaseTrack, ...]:
    """Every tracklist entry of a release answer (a lookup or a browse item), medium by medium."""
    # A recording's own mark wins over its edition's.
    edition = disambiguation_advisory(body.get("disambiguation"))
    return tuple(
        ReleaseTrack(
            disc=int(medium.get("position") or 1),
            position=int(t.get("position") or 0),
            title=t.get("title") or t["recording"].get("title") or "",
            artist=_credit(t.get("artist-credit") or t["recording"].get("artist-credit")),
            recording_mbid=t["recording"]["id"],
            length=(t.get("length") or t["recording"].get("length") or 0) / 1000 or None,
            track_mbid=t.get("id") or "",
            advisory=disambiguation_advisory(t["recording"].get("disambiguation")) or edition,
        )
        for medium in body.get("media") or []
        for t in medium.get("tracks") or []
    )


def _formats(body: dict) -> tuple[str, ...]:
    """The release's medium formats in order (CD, Digital Media, 12" Vinyl...), unknown ones left out."""
    return tuple(m["format"] for m in body.get("media") or [] if m.get("format"))


def _default_fetch(url: str) -> bytes:
    """GET `url` with the User-Agent and JSON accept headers."""
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
        return resp.read()


class MusicBrainz:
    """MusicBrainz lookups through a disk cache; `offline` serves the cache only."""

    def __init__(
        self,
        cache_dir: Path,
        *,
        offline: bool = False,
        refresh: bool = False,
        fetch: Fetch = _default_fetch,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
        now: Callable[[], float] = time.time,
    ) -> None:
        """`refresh` asks the lists (`LIST_TTL` answers) again even when a fresh copy is kept."""
        self.cache_dir = cache_dir
        self.offline = offline
        self.refresh = refresh
        self._fetch = fetch
        self._clock = clock
        self._sleep = sleep
        self._now = now
        self._last: float | None = None
        self.requests = 0  # network requests made, for the CLI summary

    # -- transport -------------------------------------------------------------------------------------

    def _path(self, url: str) -> Path:
        """The cache file of one request URL."""
        return self.cache_dir / f"{hashlib.sha1(url.encode(), usedforsecurity=False).hexdigest()}.json"

    def _read_cache(self, url: str) -> tuple[float, dict] | None:
        """The kept answer to `url` and when it was fetched, or None (a corrupt file counts as none)."""
        try:
            data = json.loads(self._path(url).read_text())
            return float(data["fetched_at"]), data["body"]
        except OSError, ValueError, KeyError, TypeError:
            return None

    def _write_cache(self, url: str, body: dict) -> None:
        """Keep `body` as the answer to `url`, written whole or not at all."""
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        path = self._path(url)
        tmp = path.with_suffix(".part")
        tmp.write_text(json.dumps({"url": url, "fetched_at": self._now(), "body": body}, ensure_ascii=False))
        os.replace(tmp, path)

    def _throttle(self) -> None:
        """Wait until `MIN_INTERVAL` has passed since the previous request started."""
        if self._last is not None:
            wait = self._last + MIN_INTERVAL - self._clock()
            if wait > 0:
                self._sleep(wait)
        self._last = self._clock()

    def _download(self, url: str) -> dict:
        """GET `url` from the network, retrying a 503 / 429 or a network failure; the decoded JSON."""
        pause = BACKOFF
        for attempt in range(RETRIES + 1):
            self._throttle()
            self.requests += 1
            try:
                return json.loads(self._fetch(url))
            except urllib.error.HTTPError as exc:
                if exc.code == 404:
                    raise NotFoundError(
                        f"MusicBrainz knows no {url.removeprefix(BASE_URL).split('?')[0]}"
                    ) from None
                if exc.code not in (429, 503) or attempt == RETRIES:
                    raise MusicBrainzError(f"MusicBrainz answered HTTP {exc.code}") from None
            except ValueError:
                raise MusicBrainzError("MusicBrainz returned a malformed response") from None
            except (urllib.error.URLError, TimeoutError, OSError, http.client.HTTPException) as exc:
                if attempt == RETRIES:
                    raise MusicBrainzError(f"MusicBrainz request failed: {type(exc).__name__}") from None
            self._sleep(pause)
            pause *= 2
        raise AssertionError("unreachable")  # the loop returns or raises on its last attempt

    def get(self, path: str, params: dict[str, str | int], *, ttl: float | None = None) -> dict:
        """The JSON answer to `path` with `params`: kept on disk, else fetched (online) and kept.

        `ttl` None keeps an answer for good; otherwise one older than `ttl` seconds is asked again (and
        `refresh` asks it again whatever its age). Offline, any kept answer is served, stale or not.
        """
        query = urllib.parse.urlencode(sorted({**params, "fmt": "json"}.items()))
        url = f"{BASE_URL}{path}?{query}"
        kept = self._read_cache(url)
        if kept is not None:
            fetched_at, body = kept
            fresh = ttl is None or (not self.refresh and self._now() - fetched_at < ttl)
            if fresh or self.offline:
                return body
        if self.offline:
            raise NotCachedError(f"not fetched from MusicBrainz yet: {path}")
        body = self._download(url)
        self._write_cache(url, body)
        return body

    def _browse(
        self, path: str, params: dict[str, str | int], key: str, limit: int, ttl: float | None
    ) -> list:
        """Every item of a paged browse: pages of `limit` until the stated count is reached."""
        items: list = []
        offset = 0
        while True:
            page = self.get(path, {**params, "limit": limit, "offset": offset}, ttl=ttl)
            got = page.get(key) or []
            items.extend(got)
            offset += len(got)
            if not got or offset >= int(page.get(f"{path}-count", 0)):
                return items

    # -- entities --------------------------------------------------------------------------------------

    def release(self, mbid: str) -> Release:
        """A release with its tracklist (every medium, in order) and its release group."""
        body = self.get(f"release/{mbid}", {"inc": "recordings+artist-credits+release-groups"})
        try:
            rg = body.get("release-group") or {}
            tracks = _tracks(body)
            return Release(
                mbid=body["id"],
                title=body.get("title") or "",
                artist=_credit(body.get("artist-credit")),
                release_group_mbid=rg.get("id"),
                primary_type=rg.get("primary-type"),
                secondary_types=tuple(rg.get("secondary-types") or ()),
                tracks=tracks,
                date=body.get("date") or "",
                country=body.get("country") or "",
                status=body.get("status"),
                formats=_formats(body),
                disambiguation=body.get("disambiguation") or "",
            )
        except KeyError, TypeError, ValueError, AttributeError:
            raise MusicBrainzError(f"MusicBrainz returned a malformed release {mbid}") from None

    def release_groups(self, artist_mbid: str) -> list[ReleaseGroup]:
        """Every release group the artist is credited on, a shared credit included (browse by artist)."""
        raw = self._browse(
            "release-group",
            {"artist": artist_mbid, "inc": "artist-credits"},
            "release-groups",
            BROWSE_LIMIT,
            LIST_TTL,
        )
        try:
            return [
                ReleaseGroup(
                    mbid=g["id"],
                    title=g.get("title") or "",
                    artist=_credit(g.get("artist-credit")),
                    primary_type=g.get("primary-type"),
                    secondary_types=tuple(g.get("secondary-types") or ()),
                    first_release_date=g.get("first-release-date") or "",
                )
                for g in raw
            ]
        except KeyError, TypeError, AttributeError:
            raise MusicBrainzError(
                f"MusicBrainz returned malformed release groups of {artist_mbid}"
            ) from None

    def _group_browse(self, release_group_mbid: str) -> list:
        """The raw releases of a release group with their recordings (one browse, kept for good)."""
        return self._browse(
            "release",
            {"release-group": release_group_mbid, "inc": "recordings"},
            "releases",
            RELEASE_BROWSE_LIMIT,
            None,
        )

    def release_group_releases(self, release_group_mbid: str) -> list[Release]:
        """Every release (edition) of the release group with its tracklist, date, status and formats.

        The same browse `release_group_recordings` reads, so either one fills the cache for both. A
        browse item carries no artist credit and no release group of its own: the group is the one asked.
        """
        raw = self._group_browse(release_group_mbid)
        try:
            return [
                Release(
                    mbid=r["id"],
                    title=r.get("title") or "",
                    artist="",
                    release_group_mbid=release_group_mbid,
                    primary_type=None,
                    secondary_types=(),
                    tracks=_tracks(r),
                    date=r.get("date") or "",
                    country=r.get("country") or "",
                    status=r.get("status"),
                    formats=_formats(r),
                    disambiguation=r.get("disambiguation") or "",
                )
                for r in raw
            ]
        except KeyError, TypeError, ValueError, AttributeError:
            raise MusicBrainzError(
                f"MusicBrainz returned malformed releases of {release_group_mbid}"
            ) from None

    def release_group_recordings(self, release_group_mbid: str) -> frozenset[str]:
        """The recording ids on any release of the release group (every edition)."""
        raw = self._group_browse(release_group_mbid)
        try:
            return frozenset(
                t["recording"]["id"]
                for r in raw
                for medium in r.get("media") or []
                for t in medium.get("tracks") or []
            )
        except KeyError, TypeError, AttributeError:
            raise MusicBrainzError(
                f"MusicBrainz returned malformed releases of {release_group_mbid}"
            ) from None

    def recording_id(self, mbid: str) -> str:
        """The id MusicBrainz now gives the recording `mbid`: itself, or the one it was merged into.

        A merged id answers with the recording it leads to, under that recording's own id.
        """
        body = self.get(f"recording/{mbid}", {})
        try:
            return str(body["id"]).lower()
        except KeyError, TypeError:
            raise MusicBrainzError(f"MusicBrainz returned a malformed recording {mbid}") from None

    def artist_name(self, mbid: str) -> str:
        """The artist's name."""
        body = self.get(f"artist/{mbid}", {})
        return str(body.get("name") or mbid)

    def search_artists(self, name: str) -> list[ArtistMatch]:
        """Artists whose name matches `name`, best first (MusicBrainz's own score, 0..100)."""
        phrase = name.replace("\\", "\\\\").replace('"', '\\"')  # a Lucene phrase query
        body = self.get("artist", {"query": f'artist:"{phrase}"', "limit": 10}, ttl=LIST_TTL)
        return [
            ArtistMatch(a["id"], a.get("name") or "", a.get("disambiguation") or "", int(a.get("score") or 0))
            for a in body.get("artists") or []
        ]
