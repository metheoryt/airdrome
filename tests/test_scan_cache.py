"""The MCP server's recording-scan cache (`MatchCache`): reused between edits, never stale after a write.

Outside writes here go through raw SQL, as a CLI `land` / `import` / `maint enrich` in another process
would: no ORM event of this session sees them, only the database does.
"""

import random
from datetime import UTC, datetime
from pathlib import Path

import pytest
from sqlalchemy import select, text

from airdrome.library.edits import (
    bind_aliases,
    choose_canon,
    mark_different,
    mark_same,
    mark_same_files,
    set_version_label,
)
from airdrome.models import Track, TrackAlias, TrackFile
from airdrome.normalize.dedup.auto import auto_deduplicate, edit_scope, plan_dedup
from airdrome.normalize.dedup.grouping import RECOMMENDED_SETS, CanonStrategy
from airdrome.normalize.dedup.recording import (
    SCAN_CACHE_KEY,
    MatchCache,
    install_match_cache,
    scan_recordings,
)

from factories import make_track


REC_X = "11111111-1111-1111-1111-111111111111"
REC_Y = "22222222-2222-2222-2222-222222222222"


def _at(day: int) -> datetime:
    """A fixed tz-aware UTC date, so `canon_order` (date_added first) is explicit in each test."""
    return datetime(2020, 1, day, tzinfo=UTC)


def _fp(seed: int, n: int = 120) -> list[int]:
    """A deterministic fingerprint with values spread enough to fill the index's coarse buckets."""
    rng = random.Random(seed)
    return [rng.getrandbits(31) for _ in range(n)]


def _file(
    s, track: Track, name: str, bitrate: int, fp: int | None = None, rec: str | None = None
) -> TrackFile:
    """Attach one file to `track` (tagged as it, own content hash), fingerprinted with seed `fp` if given."""
    tf = TrackFile(
        source_path=Path(f"/src/{name}.mp3"),
        track_id=track.id,
        title=track.title,
        artist=track.artist,
        content_hash=f"h-{name}",
        bitrate=bitrate,
        recording_mbid=rec,
        fingerprint=_fp(fp) if fp is not None else None,
        fp_duration=200.0 if fp is not None else None,
    )
    s.add(tf)
    s.flush()
    return tf


def _library(s) -> dict[str, Track]:
    """Recording-id pairs, a fingerprint trio, a length-gap pair and loners — every edge kind the scan makes.

    P holds two fingerprinted files (seed 1 at 128k, seed 2 at 256k: seed 2 represents it), Q matches seed
    2, R seed 1; L is a loner with an unfingerprinted file; G matches seed 3 like H, 30 s shorter (review).
    """
    t = {
        "a": make_track(s, "Rec A", "Band A", date_added=_at(1)),
        "b": make_track(s, "Rec B", "Band B", date_added=_at(2)),
        "p": make_track(s, "Print P", "Band P", date_added=_at(3)),
        "q": make_track(s, "Print Q", "Band Q", date_added=_at(4)),
        "r": make_track(s, "Print R", "Band R", date_added=_at(5)),
        "l": make_track(s, "Loner", "Band L", date_added=_at(6)),
        "g": make_track(s, "Gap G", "Band G", date_added=_at(7)),
        "h": make_track(s, "Gap H", "Band H", date_added=_at(8)),
    }
    _file(s, t["a"], "a", 192_000, rec=REC_X)
    _file(s, t["b"], "b", 192_000, rec=REC_X)
    _file(s, t["p"], "p1", 128_000, fp=1)
    _file(s, t["p"], "p2", 256_000, fp=2)
    _file(s, t["q"], "q", 192_000, fp=2)
    _file(s, t["r"], "r", 320_000, fp=1)
    _file(s, t["l"], "l", 192_000)
    _file(s, t["g"], "g", 192_000, fp=3)
    gap = _file(s, t["h"], "h", 192_000, fp=3)
    gap.fp_duration = 170.0
    s.flush()
    return t


@pytest.fixture()
def cache(session) -> MatchCache:
    """A `MatchCache` installed on the test session, as `tool_session` installs the server's."""
    matches = MatchCache()
    install_match_cache(session, matches)
    return matches


def _view(s) -> tuple:
    """Everything a plan and the review list decide, by track ids."""
    plan = plan_dedup(s, RECOMMENDED_SETS, CanonStrategy.ADDED)
    review = [[t.id for t in g] for g in scan_recordings(s).review]
    groups = [[t.id for t in g] for g in plan.groups]
    return groups, plan.links, plan.folded, [t.id for t in plan.conflicted], review


def _fresh_view(s) -> tuple:
    """`_view` computed with no cache: what the next `dedup` reads."""
    installed = s.info.pop(SCAN_CACHE_KEY)
    try:
        return _view(s)
    finally:
        s.info[SCAN_CACHE_KEY] = installed


def _set(s, sql: str, **params: object) -> None:
    """Run one outside write and forget every loaded row (another process wrote it)."""
    s.execute(text(sql), params)
    s.expire_all()


def _file_id(s, track: Track, bitrate: int | None = None) -> int:
    """The id of `track`'s file (of that bitrate, when it has several)."""
    q = select(TrackFile.id).where(TrackFile.track_id == track.id)
    return s.scalar(q.where(TrackFile.bitrate == bitrate) if bitrate else q)


def _fp_added(s, t: dict[str, Track]) -> None:
    """`maint enrich` fingerprints the loner's file with Q's audio."""
    _set(
        s,
        "UPDATE trackfile SET fingerprint = :fp, fp_duration = 200 WHERE id = :i",
        fp=_fp(2),
        i=_file_id(s, t["l"]),
    )


def _fp_near(s, t: dict[str, Track]) -> None:
    """`maint enrich` gives the loner's file a near copy of Q's fingerprint: one the cache never saw."""
    near = _fp(2)
    near[0] ^= 1
    sql = "UPDATE trackfile SET fingerprint = :fp, fp_duration = 200 WHERE id = :i"
    _set(s, sql, fp=near, i=_file_id(s, t["l"]))


def _fp_removed(s, t: dict[str, Track]) -> None:
    """Q's fingerprint goes away (bytes changed, not re-fingerprinted yet)."""
    _set(s, "UPDATE trackfile SET fingerprint = NULL WHERE id = :i", i=_file_id(s, t["q"]))


def _fp_changed(s, t: dict[str, Track]) -> None:
    """Q is re-fingerprinted with other audio: P and Q part."""
    _set(s, "UPDATE trackfile SET fingerprint = :fp WHERE id = :i", fp=_fp(9), i=_file_id(s, t["q"]))


def _mbid_changed(s, t: dict[str, Track]) -> None:
    """`maint acoustid` gives B another recording id: A and B part."""
    _set(s, "UPDATE trackfile SET recording_mbid = :r WHERE id = :i", r=REC_Y, i=_file_id(s, t["b"]))


def _mbid_conflict(s, t: dict[str, Track]) -> None:
    """Q's two files come to disagree on the recording id: Q turns conflicted and leaves P."""
    _file(s, t["q"], "q2", 96_000, rec=REC_Y)
    _set(s, "UPDATE trackfile SET recording_mbid = :r WHERE id = :i", r=REC_X, i=_file_id(s, t["q"], 192_000))


def _rebound(s, t: dict[str, Track]) -> None:
    """`land` re-binds Q's file to the loner."""
    _set(s, "UPDATE trackfile SET track_id = :t WHERE id = :i", t=t["l"].id, i=_file_id(s, t["q"]))


def _deleted(s, t: dict[str, Track]) -> None:
    """Q's file is deleted: P is left alone."""
    _set(s, "DELETE FROM trackfile WHERE id = :i", i=_file_id(s, t["q"]))


def _inserted(s, t: dict[str, Track]) -> None:
    """`import` + `land` bind a new fingerprinted file (R's audio) to the loner (inserted on the session's
    connection; the scan reads it from the database, not from any loaded collection)."""
    _file(s, t["l"], "new", 999_000, fp=1)
    s.expire_all()


def _bitrate(s, t: dict[str, Track]) -> None:
    """P's seed-1 file gets the higher bitrate: it now represents P, which matches R instead of Q."""
    _set(s, "UPDATE trackfile SET bitrate = 512000 WHERE id = :i", i=_file_id(s, t["p"], 128_000))


def _duration(s, t: dict[str, Track]) -> None:
    """H is re-fingerprinted at full length: the gap closes, G and H group instead of a review row."""
    _set(s, "UPDATE trackfile SET fp_duration = 200 WHERE id = :i", i=_file_id(s, t["h"]))


def _date_added(s, t: dict[str, Track]) -> None:
    """Q's date moves before P's: Q becomes the canon of their group; the matches do not change."""
    _set(s, "UPDATE track SET date_added = :d WHERE id = :i", d=datetime(2019, 1, 1, tzinfo=UTC), i=t["q"].id)


OUTSIDE = [
    _fp_added,
    _fp_near,
    _fp_removed,
    _fp_changed,
    _mbid_changed,
    _mbid_conflict,
    _rebound,
    _deleted,
    _inserted,
    _bitrate,
    _duration,
    _date_added,
]


def test_second_scan_reuses_the_matches(session, cache):
    _library(session)
    first = _view(session)
    assert cache.rebuilds == 1
    assert _view(session) == first == _fresh_view(session)
    assert cache.rebuilds == 1


@pytest.mark.parametrize("change", OUTSIDE, ids=lambda f: f.__name__.strip("_"))
def test_outside_write_never_serves_a_stale_scan(session, cache, change):
    t = _library(session)
    before = _view(session)  # primes the cache

    change(session, t)

    assert _view(session) == _fresh_view(session)
    assert _view(session) != before  # each change matters, or the test proves nothing


@pytest.mark.parametrize("change", OUTSIDE, ids=lambda f: f.__name__.strip("_"))
def test_edit_after_outside_write_equals_full_dedup(session, cache, change):
    """The issue's correctness line: an edit on a primed cache, after an outside write, equals `dedup`."""
    t = _library(session)
    auto_deduplicate(session, RECOMMENDED_SETS)  # primes the cache
    change(session, t)
    _edit_equals_dedup(session, t)


def _edit_equals_dedup(session, t: dict[str, Track]) -> None:
    """Edit P and the loner apart on the installed cache: the tracks it reaches equal an uncached `dedup`."""
    mark_different(session, t["p"].id, t["l"].id)
    session.expire_all()
    seeds = {t["p"].id, t["l"].id}
    scope = edit_scope(session, plan_dedup(session, RECOMMENDED_SETS, CanonStrategy.ADDED), seeds)
    edited = _links(session, scope)
    installed = session.info.pop(SCAN_CACHE_KEY)  # the next `dedup` runs in the CLI, uncached
    auto_deduplicate(session, RECOMMENDED_SETS)
    session.expire_all()
    session.info[SCAN_CACHE_KEY] = installed

    assert _links(session, scope) == edited


def _links(s, ids: set[int]) -> dict:
    """The canon link of every track in `ids`."""
    rows = s.scalars(select(Track).where(Track.id.in_(ids)))
    return {t.id: (t.canon_id, t.canon_method, t.canon_confidence, t.canon_folded) for t in rows}


def _label(s, t: dict[str, Track]) -> None:
    """The owner labels P's seed-1 file "live": it moves to a track of its own."""
    set_version_label(s, _file_id(s, t["p"], 128_000), "live")


def _same_files(s, t: dict[str, Track]) -> None:
    """The owner marks P's two files the same recording."""
    mark_same_files(s, _file_id(s, t["p"], 128_000), _file_id(s, t["p"], 256_000))


def _bind(s, t: dict[str, Track]) -> None:
    """The owner binds a scrobbled alias to the loner."""
    alias = TrackAlias(title="Loner", artist="Band L", album="")
    s.add(alias)
    s.flush()
    bind_aliases(s, [alias.id], t["l"].id)


def _same(s, t: dict[str, Track]) -> None:
    """The owner marks the loner the same track as A."""
    mark_same(s, t["l"].id, t["a"].id)


def _canon(s, t: dict[str, Track]) -> None:
    """The owner makes Q the canon of its group."""
    choose_canon(s, t["q"].id)


@pytest.mark.parametrize(
    "own", [_label, _same_files, _bind, _same, _canon], ids=lambda f: f.__name__.strip("_")
)
def test_own_edits_keep_the_matches_and_equal_full_dedup(session, cache, own):
    """The server's own edits, file-moving ones included, change no fingerprint: no rebuild, still exact."""
    t = _library(session)
    auto_deduplicate(session, RECOMMENDED_SETS)  # primes the cache
    own(session, t)
    session.expire_all()

    _edit_equals_dedup(session, t)
    assert cache.rebuilds == 1


def test_a_known_fingerprint_rebuilds_nothing_a_new_one_rebuilds(session, cache):
    t = _library(session)
    _view(session)
    # Only fingerprints the cache knows: P's representative switches, R's file goes, Q's moves to the loner.
    _bitrate(session, t)
    _set(session, "DELETE FROM trackfile WHERE id = :i", i=_file_id(session, t["r"]))
    _rebound(session, t)
    assert _view(session) == _fresh_view(session)
    assert cache.rebuilds == 1
    # A fingerprint it has not seen: G's file is re-fingerprinted.
    near = _fp(3)
    near[0] ^= 1
    g = _file_id(session, t["g"])
    _set(session, "UPDATE trackfile SET fingerprint = :fp WHERE id = :i", fp=near, i=g)
    assert _view(session) == _fresh_view(session)
    assert cache.rebuilds == 2


def test_a_key_that_ignores_content_would_serve_a_stale_scan(session, cache):
    """Negative control: a cache that claims to cover every fingerprint drifts from `dedup` after a new
    one, so the tests above can fail."""

    class Everything(frozenset):
        """A digest set that covers any other."""

        def issuperset(self, other: object) -> bool:
            """Claim to cover everything."""
            return True

    t = _library(session)
    _view(session)
    cache._digests = Everything()
    _fp_near(session, t)

    assert _view(session) != _fresh_view(session)
