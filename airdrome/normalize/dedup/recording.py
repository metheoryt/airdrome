"""Recording identity as a `dedup` grouping input: a shared recording id, or matching audio.

`dedup` rebuilds every `canon_id` from scratch, so links the identity ladder made at `land` would
be erased by the next run unless `dedup` reproduces them. This module finds them again from the
evidence on the files (docs/design/identity-ladder.md, *Recording-identity groups survive dedup*):

- **Recording id.** Tracks whose files agree on one `recording_mbid` (`recording_of_track`) group.
  A track whose files carry *different* ids is *conflicted*: it joins no recording group (one
  mis-bound file must not chain two groups together) and is reported instead.
- **Fingerprint.** Each track contributes one representative file (its highest-bitrate fingerprinted
  file, then the lowest id; never the main flag, which moves with the group), looked up through
  `FingerprintIndex`, so no pass compares every pair. A match at or above `FP_MATCH` links
  automatically when the durations differ by at most `FP_MAX_DURATION_GAP`; with a larger gap it is
  only a review candidate.

Two different agreed recording ids never end in one group: a fingerprint edge between them is
dropped, and a component never collects a second id (an id-less track matching an X track and a
Y track joins only the first it reaches).
"""

import threading
from dataclasses import dataclass, field
from itertools import combinations, product

from sqlalchemy import and_, case, func, select
from sqlalchemy.orm import Session

from airdrome.enums import BindMethod
from airdrome.library.fingerprint import FP_MATCH, FingerprintIndex
from airdrome.library.ladder import FP_MAX_DURATION_GAP, MBID_CONFIDENCE
from airdrome.models import Track, TrackFile

from .grouping import CanonStrategy, canon_order


@dataclass
class RecordingScan:
    """Everything one recording pass found; `compute_recording_groups` is its public view."""

    auto: list[tuple[str, list[Track]]] = field(default_factory=list)  # (label, canon-ordered)
    review: list[list[Track]] = field(default_factory=list)
    conflicted: list[Track] = field(default_factory=list)
    # Track id -> the strongest evidence that put it in its auto group (method, confidence).
    evidence: dict[int, tuple[BindMethod, float]] = field(default_factory=dict)


class _Components:
    """Union-find over track ids that keeps each component's set of agreed recording ids."""

    def __init__(self) -> None:
        """Start with no tracks."""
        self.parent: dict[int, int] = {}
        self.ids: dict[int, set[str]] = {}  # root -> recording ids its members agree on

    def add(self, tid: int, rid: str | None) -> None:
        """Register track `tid` (agreeing on `rid`, if any) as its own component."""
        self.parent[tid] = tid
        self.ids[tid] = {rid} if rid else set()

    def find(self, x: int) -> int:
        """Root of `x`'s component, halving the path as it goes."""
        while self.parent[x] != x:
            self.parent[x] = self.parent[self.parent[x]]
            x = self.parent[x]
        return x

    def union(self, a: int, b: int) -> bool:
        """Join `a` and `b` unless the result would hold two recording ids; True if they are joined."""
        ra, rb = self.find(a), self.find(b)
        if ra == rb:
            return True
        if len(self.ids[ra] | self.ids[rb]) > 1:
            return False
        self.parent[ra] = rb
        self.ids[rb] |= self.ids.pop(ra)
        return True

    def groups(self, order: dict[int, int]) -> list[list[int]]:
        """Components of two or more tracks, members and components sorted by `order`."""
        out: dict[int, list[int]] = {}
        for tid in sorted(self.parent, key=order.__getitem__):
            out.setdefault(self.find(tid), []).append(tid)
        return [g for g in out.values() if len(g) >= 2]


def representative(t: Track) -> TrackFile | None:
    """The file whose fingerprint stands for `t`: its highest-bitrate fingerprinted file, then the lowest id.

    Never `is_main`: the main file moves with the group a track ends in, so reading it would make the next
    run's grouping depend on the last one (and an edit's plan differ from the `dedup` after it).
    """
    usable = [f for f in t.files if f.fingerprint and f.fp_duration is not None]
    return min(usable, key=lambda f: (-(f.bitrate or 0), f.id)) if usable else None


@dataclass(frozen=True, slots=True)
class _FileRow:
    """The columns of one bound file the scan reads; the fingerprint itself only as a digest."""

    id: int
    track_id: int
    recording_mbid: str | None
    mbid_source: BindMethod | None
    fp_duration: float | None
    bitrate: int | None
    fp_digest: str | None  # md5 of the fingerprint's bytes; None when it has no usable fingerprint


def _file_rows(s: Session) -> dict[int, list[_FileRow]]:
    """Track id -> its files' scan columns, from one light query (fingerprints digested in SQL, not loaded).

    Reading the files from the database, not `Track.files`, also keeps a long-lived identity map's stale
    collections out of the scan.
    """
    usable = and_(TrackFile.fingerprint.is_not(None), func.cardinality(TrackFile.fingerprint) > 0)
    digest = case((usable, func.md5(func.array_send(TrackFile.fingerprint))), else_=None)
    query = select(
        TrackFile.id,
        TrackFile.track_id,
        TrackFile.recording_mbid,
        TrackFile.mbid_source,
        TrackFile.fp_duration,
        TrackFile.bitrate,
        digest,
    ).where(TrackFile.track_id.is_not(None))
    rows: dict[int, list[_FileRow]] = {}
    for row in s.execute(query):
        f = _FileRow(*row)
        rows.setdefault(f.track_id, []).append(f)
    return rows


def _representative_row(files: list[_FileRow]) -> _FileRow | None:
    """`representative` over file rows: the highest-bitrate fingerprinted file, then the lowest id."""
    usable = [f for f in files if f.fp_digest is not None and f.fp_duration is not None]
    return min(usable, key=lambda f: (-(f.bitrate or 0), f.id)) if usable else None


def _id_method(files: list[_FileRow], rid: str) -> BindMethod:
    """How a track got recording id ``rid``: ACOUSTID if any of its files carrying it got it by lookup."""
    lookup = any(f.recording_mbid == rid and f.mbid_source == BindMethod.ACOUSTID for f in files)
    return BindMethod.ACOUSTID if lookup else BindMethod.MBID


class MatchCache:
    """The fingerprint matches between track representatives, kept between scans by a long-lived process.

    The matches (index build, candidate lookups, similarity: nearly all of a scan's time) are a pure
    function of the fingerprints, so the cache holds them between *fingerprints*, each named by the md5 of
    its bytes (read in SQL on every scan), and each scan maps its tracks onto them afresh. A match between
    two fingerprints never changes, so the cache stays valid as long as it covers every representative
    fingerprint of the scan: a file moving to another track (a version label, a `land` re-bind), a file or
    fingerprint going away, a different file standing for a track among the fingerprints known — none of
    these recomputes. A fingerprint the cache has not seen (`maint enrich`, an `import` + `land`) does,
    whoever wrote it, so nothing needs to invalidate the cache by hand. Everything else the scan reads
    (recording ids, durations, canon order) is re-read on every scan. One lock makes a rebuild
    single-flight: two callers never build two indexes at once (each holds hundreds of MB while built).
    """

    def __init__(self) -> None:
        """Start empty."""
        self._lock = threading.Lock()
        self._digests: frozenset[str] = frozenset()  # the fingerprints the matches cover
        self._matches: dict[str, list[tuple[str, float]]] = {}  # digest -> (other digest, score), both ways
        self.rebuilds = 0  # how many times the matches were recomputed (tests and measurements read it)

    def pairs(self, s: Session, reps: dict[int, _FileRow], known: dict[str, int]) -> list[Match]:
        """Every pair `(a, b, score)` of the tracks in `reps` whose representatives match, `a < b`.

        `known` is every usable fingerprint of a bound file (digest -> a file carrying it), representative
        or not. Recomputes the matches, over all of them, only when a representative's fingerprint is not
        covered; matching every bound fingerprint, not only today's representatives, is what lets a file
        that becomes one (its track's better file moved away under a version label) cost nothing.
        """
        tracks_of: dict[str, list[int]] = {}
        for tid, f in reps.items():
            if f.fp_digest is not None:
                tracks_of.setdefault(f.fp_digest, []).append(tid)
        with self._lock:
            if not self._digests.issuperset(tracks_of):
                # Stored under the digests of the fingerprints actually read: a write committed between the
                # scan's two reads costs one more rebuild later, never a stale match.
                self._matches, self._digests = _fingerprint_matches(s, known)
                self.rebuilds += 1
            matches = self._matches
        out: list[Match] = []
        for d, tids in tracks_of.items():
            for other, score in matches.get(d, ()):
                if other < d or other not in tracks_of:
                    continue  # each pair of fingerprints once; one no track stands on now
                # Tracks sharing one fingerprint match each other, as two index keys of it did.
                partners = tracks_of[other]
                pairs = combinations(tids, 2) if other == d else product(tids, partners)
                out.extend((min(a, b), max(a, b), score) for a, b in pairs)
        return out


Match = tuple[int, int, float]  # (track a, track b, score), a < b


def _fingerprint_matches(
    s: Session, files: dict[str, int]
) -> tuple[dict[str, list[tuple[str, float]]], frozenset[str]]:
    """The matches at `FP_MATCH` among the fingerprints of `files` (digest -> a file carrying it).

    Returns digest -> every (other digest, score) it matches — both ways, and itself when its fingerprint
    is a candidate of itself (as two tracks carrying it were of each other) — and the digests covered,
    the md5s of the fingerprints read here.
    """
    fps: dict[str, list[int]] = {}
    file_ids = list(files.values())
    digest = func.md5(func.array_send(TrackFile.fingerprint))
    for i in range(0, len(file_ids), 1000):  # bounded IN lists
        chunk = file_ids[i : i + 1000]
        query = select(TrackFile.fingerprint, digest).where(TrackFile.id.in_(chunk))
        for fp, md5 in s.execute(query):
            if fp:  # emptied since the scan's first read: nothing to match
                fps[md5] = fp
    digests = list(fps)
    index = FingerprintIndex()
    for i, d in enumerate(digests):
        index.add(i, fps[d])
    matches: dict[str, list[tuple[str, float]]] = {}
    for i, d in enumerate(digests):
        # Itself (what two tracks carrying it score), then each pair once: only keys above this one.
        if (score := index.matches_itself(fps[d], threshold=FP_MATCH)) is not None:
            matches.setdefault(d, []).append((d, score))
        for j, score in index.matches(fps[d], threshold=FP_MATCH, above=i, key=i):
            matches.setdefault(d, []).append((digests[j], score))
            matches.setdefault(digests[j], []).append((d, score))
    return matches, frozenset(digests)


SCAN_CACHE_KEY = "airdrome.match_cache"


def install_match_cache(session: Session, cache: MatchCache) -> None:
    """Let every recording scan in `session` reuse `cache` (the MCP server installs one per tool session)."""
    session.info[SCAN_CACHE_KEY] = cache


def _keep_stronger(
    evidence: dict[int, tuple[BindMethod, float]], tid: int, new: tuple[BindMethod, float]
) -> None:
    """Record ``new`` as ``tid``'s evidence unless what it already has is at least as confident."""
    prev = evidence.get(tid)
    if prev is None or prev[1] < new[1]:
        evidence[tid] = new


def scan_recordings(
    s: Session, strategy: CanonStrategy = CanonStrategy.ADDED, tracks: list[Track] | None = None
) -> RecordingScan:
    """Find recording-identity groups, review candidates and conflicted tracks; no writes.

    Groups come back in `canon_order(strategy)`, so group[0] is the canon candidate exactly as for
    the flag-set groups they are merged with. `tracks` is every track already in that order (the caller's
    one load), else they are loaded here. The fingerprint matches come from the session's `MatchCache`
    when one is installed, else they are computed for this scan alone.
    """
    if tracks is None:
        tracks = list(s.scalars(select(Track).order_by(*canon_order(strategy))))
    order = {t.id: i for i, t in enumerate(tracks)}
    by_id = {t.id: t for t in tracks}
    files_of = _file_rows(s)
    scan = RecordingScan()

    comps = _Components()
    rid_of: dict[int, str | None] = {}
    for t in tracks:
        ids = {f.recording_mbid for f in files_of.get(t.id, ()) if f.recording_mbid}
        if len(ids) > 1:  # `is_conflicted`: the files disagree on the id
            scan.conflicted.append(t)
            continue
        rid = ids.pop() if ids else None  # `recording_of_track`
        rid_of[t.id] = rid
        comps.add(t.id, rid)

    # Recording id: every track agreeing on one id joins one component.
    first_with: dict[str, int] = {}
    for tid, rid in rid_of.items():
        if rid is None:
            continue
        if rid in first_with:
            first = first_with[rid]
            comps.union(first, tid)
            # The link is as strong as its weaker end: an id either side got from AcoustID is a lookup's.
            methods = {_id_method(files_of[first], rid), _id_method(files_of[tid], rid)}
            method = BindMethod.ACOUSTID if BindMethod.ACOUSTID in methods else BindMethod.MBID
            link = (method, MBID_CONFIDENCE[method])
            scan.evidence[tid] = link
            # The first track pairs with every later one: keep its strongest link, not its last.
            _keep_stronger(scan.evidence, first, link)
        else:
            first_with[rid] = tid

    # Fingerprint: one file per track, each pair of matching tracks once. The matches are taken over every
    # track's representative, conflicted ones included, so a track turning conflicted (or back) does not
    # change the cache key; the conflicted are dropped here.
    reps = {tid: f for tid, files in files_of.items() if (f := _representative_row(files)) is not None}
    cache = s.info.get(SCAN_CACHE_KEY)
    known = {
        f.fp_digest: f.id
        for files in files_of.values()
        for f in files
        if f.fp_digest is not None and f.fp_duration is not None  # the files `_representative_row` takes
    }
    pairs = (cache if isinstance(cache, MatchCache) else MatchCache()).pairs(s, reps, known)
    auto_edges: list[tuple[float, int, int]] = []
    review_edges: list[tuple[float, int, int]] = []
    for tid, other, score in pairs:
        if tid not in rid_of or other not in rid_of:
            continue  # a conflicted track joins no recording group
        a, b = rid_of[tid], rid_of[other]
        if a and b and a != b:
            continue  # different recordings by their ids, however alike the audio
        if abs((reps[tid].fp_duration or 0.0) - (reps[other].fp_duration or 0.0)) <= FP_MAX_DURATION_GAP:
            auto_edges.append((score, tid, other))
        else:
            review_edges.append((score, tid, other))

    # Strongest matches first, so a track that could join either of two ids joins the closer one.
    for score, a, b in sorted(auto_edges, key=lambda e: (-e[0], order[e[1]], order[e[2]])):
        if not comps.union(a, b):
            continue
        for tid in (a, b):
            prev = scan.evidence.get(tid)
            if prev is None or (prev[0] is BindMethod.FINGERPRINT and prev[1] < score):
                scan.evidence[tid] = (BindMethod.FINGERPRINT, score)

    for j, ids in enumerate(comps.groups(order)):
        method = "mbid" if all(scan.evidence[tid][0] in MBID_CONFIDENCE for tid in ids) else "fp"
        scan.auto.append((f"rec[{method}]#{j}", [by_id[tid] for tid in ids]))

    # Review: the larger-gap matches between tracks the automatic pass left apart.
    # In canon order of the first track, best match first: a fixed order, whatever order the matches came in.
    review = _Components()
    for _, a, b in sorted(review_edges, key=lambda e: (order[e[1]], -e[0], order[e[2]])):
        if comps.find(a) == comps.find(b):
            continue
        for tid in (a, b):
            if tid not in review.parent:
                review.add(tid, rid_of[tid])
        review.union(a, b)
    scan.review = [[by_id[tid] for tid in ids] for ids in review.groups(order)]
    return scan


def compute_recording_groups(
    s: Session, strategy: CanonStrategy = CanonStrategy.ADDED
) -> tuple[list[list[Track]], list[list[Track]]]:
    """`(auto, review)` recording groups, each in canon order; conflicted tracks are in neither."""
    scan = scan_recordings(s, strategy)
    return [g for _, g in scan.auto], scan.review
