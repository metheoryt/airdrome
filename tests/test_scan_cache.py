"""The MCP server's recording-scan cache (`MatchCache`): reused between edits, never stale after a write.

Outside writes here go through raw SQL, as a CLI `land` / `import` / `maint enrich` in another process
would: no ORM event of this session sees them, only the database does.
"""

import random
from datetime import UTC, datetime
from pathlib import Path

import pytest
from sqlalchemy import select, text

from airdrome.library.edits import choose_canon, mark_different, mark_same
from airdrome.models import Track, TrackFile
from airdrome.normalize.dedup import recording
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
    """Attach one file to `track`, fingerprinted with seed `fp` when given."""
    tf = TrackFile(
        source_path=Path(f"/src/{name}.mp3"),
        track_id=track.id,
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

    mark_different(session, t["p"].id, t["l"].id)
    session.expire_all()
    seeds = {t["p"].id, t["l"].id}
    scope = edit_scope(session, plan_dedup(session, RECOMMENDED_SETS, CanonStrategy.ADDED), seeds)
    edited = _links(session, scope)
    session.info.pop(SCAN_CACHE_KEY)  # the next `dedup` runs in the CLI, uncached
    auto_deduplicate(session, RECOMMENDED_SETS)
    session.expire_all()

    assert _links(session, scope) == edited


def _links(s, ids: set[int]) -> dict:
    """The canon link of every track in `ids`."""
    rows = s.scalars(select(Track).where(Track.id.in_(ids)))
    return {t.id: (t.canon_id, t.canon_method, t.canon_confidence, t.canon_folded) for t in rows}


@pytest.mark.parametrize("edit", ["same", "canon"])
def test_point_edits_reuse_the_matches(session, cache, edit):
    t = _library(session)
    auto_deduplicate(session, RECOMMENDED_SETS)
    if edit == "same":
        mark_same(session, t["l"].id, t["a"].id)
    else:
        choose_canon(session, t["q"].id)
    assert cache.rebuilds == 1


def test_a_key_that_ignores_content_would_serve_a_stale_scan(session, cache, monkeypatch):
    """Negative control: with the key held constant the cached plan drifts from `dedup`, so the tests above
    can fail."""

    def constant_key(self: MatchCache, s, reps: dict) -> list:
        """`MatchCache.pairs` keyed by nothing: computed once, then served whatever changed."""
        if self._key is None:
            self._pairs, self._key = recording._match_pairs(s, reps)
        return self._pairs

    monkeypatch.setattr(MatchCache, "pairs", constant_key)
    t = _library(session)
    _view(session)
    _fp_added(session, t)

    assert _view(session) != _fresh_view(session)
