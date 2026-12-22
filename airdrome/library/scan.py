"""`classify`: every copy under some music folders against the library, by one rule.

Each recording found is **surely the same** as a library file (`have`, or `upgrade` when it ranks
higher at the same advisory), **surely different** from everything (`new`), or **unsure** — its tags or
recording id match a library track while its audio does not surely match any of that group's files
(docs/model.md, *Folder import*; ``library/sameness.py``). Matching tags alone never make it `have`.
Spec: ``docs/design/identity-ladder.md`` (*`import <dirs>`*).
"""

import os
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from pathlib import Path

from mutagen import MutagenError
from rich.markup import escape
from sqlalchemy import select
from sqlalchemy.orm import Session

from airdrome.console import console
from airdrome.enums import BindMethod
from airdrome.library import fingerprint
from airdrome.library.dates import earliest_files
from airdrome.library.enrich import fingerprint_files
from airdrome.library.fingerprint import FP_MATCH, Fingerprint, FingerprintIndex
from airdrome.library.ladder import LadderContext, label_of, match_file
from airdrome.library.sameness import Reason, compare, surely_same
from airdrome.library.tags import AUDIO_EXTENSIONS, FileTags, file_md5, read_tags
from airdrome.models import ScanCache, Track, TrackFile, TrackGroup, file_rank


# Parallel file probes (`fpcalc` + md5) on a cache miss: each `fpcalc` is its own process, so threads are
# enough. Capped like `maint enrich --workers 8`, the setting the live rebuild used.
PROBE_WORKERS = min(8, os.cpu_count() or 4)


class ImportOutcome(StrEnum):
    """What importing a recording would add (docs/model.md, *Folder import*)."""

    NEW = "new"  # surely different from everything: imported, `land` makes its track
    HAVE = "have"  # surely the same as a file the library has, and no better: skipped
    UPGRADE = "upgrade"  # surely the same, and better at the same advisory: imported, may become main
    UNSURE = "unsure"  # tags or an id match, the audio does not surely: imported, flagged for review
    REMOVED = "removed"  # matches a track the owner removed: skipped, whatever its quality


# Outcomes that import nothing.
SKIPPED = frozenset({ImportOutcome.HAVE, ImportOutcome.REMOVED})


@dataclass
class Candidate:
    """One recording found in the scanned folders: every copy seen, the best one, and its outcome.

    `draft` is the transient TrackFile the import adds for `best` (carrying the scan's tags, hash and
    fingerprint, and `copies_date`). `in_library` marks a `best` the library already holds (by path or
    bytes): it is reported like any other copy but never imported again. `match` is the file the outcome
    was decided against when it has no track yet (an imported, not yet landed file). `reason` says why
    an `unsure` copy is not surely the same.
    """

    paths: list[Path]
    best: Path
    tags: FileTags
    fp: Fingerprint | None
    content_hash: str
    outcome: ImportOutcome
    group_canon: Track | None
    draft: TrackFile
    in_library: bool = False
    match: TrackFile | None = None
    reason: Reason | None = None

    def to_trackfile(self) -> TrackFile:
        """The transient TrackFile for `best` (the same object on every call)."""
        return self.draft


def _trackfile(path: Path, t: FileTags, fp: Fingerprint | None, content_hash: str | None) -> TrackFile:
    """A transient TrackFile for `path` filled from a scan: what `enrich` reads, plus the fingerprint."""
    tf = TrackFile(
        source_path=path,
        title=t.title,
        artist=t.artist,
        album=t.album,
        album_artist=t.album_artist,
        date=t.date,
        duration=t.duration,
        bitrate=t.bitrate,
        codec=t.codec,
        advisory=t.advisory,
        acoustid_id=t.acoustid_id,
        release_mbid=t.release_mbid,
        release_group_mbid=t.release_group_mbid,
        album_artist_mbids=t.album_artist_mbids,
        content_hash=content_hash,
    )
    if t.recording_mbid:
        tf.recording_mbid = t.recording_mbid
        tf.mbid_source = BindMethod.MBID
    if fp is not None:
        # Stored now so `land` and later classifies never fingerprint this file again.
        tf.fingerprint = fp.raw
        tf.fp_duration = fp.duration
    return tf


def probe(s: Session, path: Path) -> ScanCache:
    """The cached md5, fingerprint and tag recording id of `path`, recomputed when its size or mtime moved.

    Raises what `read_tags` raises for an unreadable file (nothing is cached for it). A failed
    fingerprint is cached as None: the same bytes would fail again.
    """
    return _probe(s, path)[0]


@dataclass
class _Measured:
    """What reading one file gave, off the session: its tags, and on a cache miss its fingerprint and md5."""

    tags: FileTags
    fresh: bool  # the cache missed, so `fp` and `md5` were computed
    fp: Fingerprint | None = None
    md5: str | None = None


def _measure(path: Path, hit: bool) -> _Measured:
    """Read `path`'s tags; on a miss also fingerprint and hash it. No session: safe to run in a thread.

    Raises what `read_tags` raises for an unreadable file. A failed fingerprint is None.
    """
    tags = read_tags(path)
    if hit:
        return _Measured(tags, fresh=False)
    try:
        fp: Fingerprint | None = fingerprint.compute(path)  # via the module, so tests can count calls
    except fingerprint.FingerprintError:
        fp = None
    return _Measured(tags, fresh=True, fp=fp, md5=file_md5(path))


def _is_hit(row: ScanCache | None, st: os.stat_result) -> bool:
    """Whether a cache row still describes the file (same size and mtime)."""
    return row is not None and row.size == st.st_size and row.mtime == st.st_mtime


def _store(s: Session, path: Path, st: os.stat_result, row: ScanCache | None, m: _Measured) -> ScanCache:
    """Write a fresh measurement into `path`'s cache row (creating it); a hit's row is returned as is."""
    if not m.fresh:
        assert row is not None
        return row
    if row is None:
        row = ScanCache(path=str(path))
        s.add(row)
    row.size = st.st_size
    row.mtime = st.st_mtime
    row.content_hash = m.md5
    row.fingerprint = m.fp.raw if m.fp else None
    row.fp_duration = m.fp.duration if m.fp else None
    row.recording_mbid = m.tags.recording_mbid
    return row


def _probe(s: Session, path: Path) -> tuple[ScanCache, FileTags]:
    """`probe`, also returning the tags: read once on a miss, re-read on a hit (R5 — mutagen is cheap)."""
    st = path.stat()
    row = s.scalars(select(ScanCache).where(ScanCache.path == str(path))).one_or_none()
    m = _measure(path, _is_hit(row, st))
    row = _store(s, path, st, row, m)
    s.flush()
    return row, m.tags


def library_context(s: Session) -> LadderContext:
    """Fingerprint library files that lack a fingerprint, then build the ladder context (R13).

    Bound files, which the context indexes, and unbound ones (imported, not yet landed), which
    `classify` compares against: without a fingerprint an untagged loose copy of either would only ever
    match by bytes. A missing file is skipped, as in land's orphan stage. Under `-n` the fingerprints
    roll back too.
    """
    unprinted = [
        tf
        for tf in s.scalars(select(TrackFile).where(TrackFile.fingerprint.is_(None)).order_by(TrackFile.id))
        if tf.absolute_path.is_file()
    ]
    if unprinted:
        console.print(f"  fingerprinting {len(unprinted)} library file(s)")
        fingerprint_files(s, unprinted)
    return LadderContext.build(s)


@dataclass
class _Copy:
    """One readable file of a scanned folder, with its draft TrackFile (what sameness compares)."""

    path: Path
    tags: FileTags
    cache: ScanCache
    draft: TrackFile = field(init=False)

    def __post_init__(self) -> None:
        """Build the draft once: collapse, the outcome and the import all read the same object."""
        self.draft = _trackfile(self.path, self.tags, self.fp, self.cache.content_hash)

    @property
    def fp(self) -> Fingerprint | None:
        """The cached fingerprint, if `fpcalc` produced one."""
        c = self.cache
        return Fingerprint(c.fingerprint, c.fp_duration) if c.fingerprint and c.fp_duration else None


@dataclass
class _Recording:
    """Copies collapsed into one recording: every pair surely the same (`sameness`)."""

    copies: list[_Copy] = field(default_factory=list)


def _walk(roots: list[Path]) -> Iterator[Path]:
    """Every audio file under `roots`, each once, in a stable order, as an absolute path."""
    seen: set[Path] = set()
    for root in roots:
        # Resolved, so a relative CLI argument still yields the absolute `source_path` the model expects.
        for p in sorted(root.resolve().rglob("*")):
            if p.is_file() and p.suffix.lower() in AUDIO_EXTENSIONS and p not in seen:
                seen.add(p)
                yield p


def _skipped(path: Path, exc: BaseException) -> None:
    """Report one unreadable file."""
    console.print(f"  [yellow]skipped[/yellow] {escape(str(path))}: {escape(str(exc) or 'unreadable')}")


def _read(s: Session, roots: list[Path], workers: int = PROBE_WORKERS) -> list[_Copy]:
    """Probe and tag-read every audio file under `roots`; an unreadable file is reported and skipped.

    The cache is looked up and written on the session, in order; the reading itself (tags, and on a miss
    `fpcalc` and md5 — the slow part of a first import) runs on `workers` threads, like `maint enrich`.
    """
    paths = list(_walk(roots))
    rows: dict[str, ScanCache] = {}
    for i in range(0, len(paths), _LOOKUP_CHUNK):
        chunk = [str(p) for p in paths[i : i + _LOOKUP_CHUNK]]
        rows.update((r.path, r) for r in s.scalars(select(ScanCache).where(ScanCache.path.in_(chunk))))

    stats: list[tuple[Path, os.stat_result]] = []
    for path in paths:
        try:
            stats.append((path, path.stat()))
        except OSError as exc:
            _skipped(path, exc)

    def measure(item: tuple[Path, os.stat_result]) -> _Measured | BaseException:
        """`_measure` one file, handing an unreadable file's error back instead of raising it."""
        path, st = item
        try:
            return _measure(path, _is_hit(rows.get(str(path)), st))
        except (OSError, ValueError, MutagenError) as exc:
            return exc

    copies = []
    with ThreadPoolExecutor(max_workers=workers) as pool:
        for (path, st), m in zip(stats, pool.map(measure, stats), strict=True):
            if isinstance(m, BaseException):
                _skipped(path, m)
                continue
            copies.append(_Copy(path, m.tags, _store(s, path, st, rows.get(str(path)), m)))
    s.flush()
    return copies


def _collapse(copies: list[_Copy]) -> list[_Recording]:
    """Collapse repeats: identical bytes first, then copies surely the same as a recording's first copy."""
    by_hash: dict[str, _Recording] = {}
    for c in copies:
        by_hash.setdefault(c.cache.content_hash or str(c.path), _Recording()).copies.append(c)

    recordings: list[_Recording] = []
    index = FingerprintIndex()  # keyed by position in `recordings`
    for rec in by_hash.values():
        first = rec.copies[0]
        target = None
        if first.fp is not None:
            for key, _score in index.matches(first.fp.raw, threshold=FP_MATCH):
                if surely_same(first.draft, recordings[key].copies[0].draft):
                    target = recordings[key]
                    break
        if target is not None:
            target.copies.extend(rec.copies)
            continue
        if first.fp is not None:
            index.add(len(recordings), first.fp.raw)
        recordings.append(rec)
    return recordings


class _Pending:
    """Files imported but not yet bound (from earlier imports and from this batch): `land` will bind them.

    The ladder context indexes bound files only; without this a second `import` before `land` would see
    none of the first one's files and import their repeats again.
    """

    def __init__(self, files: list[TrackFile], labels: dict[str, str]) -> None:
        """Index `files` by bytes, fingerprint and tags key (with the owner's version labels)."""
        self.labels = labels
        self.files: list[TrackFile] = []
        self.by_hash: dict[str, TrackFile] = {}
        self.by_tags: dict[tuple[str | None, ...], TrackFile] = {}
        self.index = FingerprintIndex()  # keyed by position in `files`
        for tf in files:
            self.add(tf)

    def add(self, tf: TrackFile) -> None:
        """Index one more pending file."""
        if tf.content_hash:
            self.by_hash.setdefault(tf.content_hash, tf)
        if (key := self._tags_key(tf)) is not None:
            self.by_tags.setdefault(key, tf)
        if tf.fingerprint:
            self.index.add(len(self.files), tf.fingerprint)
        self.files.append(tf)

    def same(self, tf: TrackFile) -> TrackFile | None:
        """A pending file `tf` is surely the same as (never `tf` itself), or None."""
        hit = self.by_hash.get(tf.content_hash or "")
        if hit is not None and hit is not tf:
            return hit
        if not tf.fingerprint:
            return None
        for key, _score in self.index.matches(tf.fingerprint, threshold=FP_MATCH):
            other = self.files[key]
            if other is not tf and surely_same(tf, other):
                return other
        return None

    def same_tags(self, tf: TrackFile) -> TrackFile | None:
        """A pending file with `tf`'s exact tags key (never `tf` itself), or None."""
        key = self._tags_key(tf)
        hit = self.by_tags.get(key) if key is not None else None
        return hit if hit is not tf else None

    def _tags_key(self, tf: TrackFile) -> tuple[str | None, ...] | None:
        """The tags rung's exact key of a file (its version label included), or None for a blank title."""
        if not (tf.title and tf.title.strip()):
            return None
        return (tf.title, tf.artist, tf.album, tf.album_artist, label_of(tf, self.labels))


def _group_outcome(canon: Track, best: TrackFile) -> tuple[ImportOutcome, Reason | None]:
    """The outcome of `best` against the library group of `canon`, and why when it is `unsure`.

    `have` / `upgrade` need `best` surely the same as one of the group's files; `upgrade` also needs it
    to outrank the group's best candidate (`file_rank`) at the same advisory: a copy marked differently
    is not surely the same recording (model), and the candidates are the core's sure files
    (`main_candidates`), so neither a folded twin's nor an unsure file is the bar. A group with no file
    yet (a cloud-only track) gets its first one: `new`, nothing to be the same as. A group whose every file
    the owner removed takes none: `removed` (docs/model.md *Removal*).
    """
    files = [f for m in TrackGroup.of(canon).members for f in m.files]
    if not files:
        return ImportOutcome.NEW, None
    files = [f for f in files if not f.removed]
    if not files:
        return ImportOutcome.REMOVED, None
    top = TrackGroup.select_main_file(TrackGroup.of(canon).main_candidates())
    if not any(surely_same(best, f) for f in files):
        # Reported against the file it would have to replace.
        return ImportOutcome.UNSURE, compare(best, top).reason
    if best.advisory == top.advisory and file_rank(best) > file_rank(top):
        return ImportOutcome.UPGRADE, None
    return ImportOutcome.HAVE, None


def _pending_outcome(
    pending: _Pending, best: TrackFile
) -> tuple[ImportOutcome, TrackFile | None, Reason | None]:
    """The outcome of `best` against the pending (unbound) files: same, same tags only, or nothing."""
    if (same := pending.same(best)) is not None:
        better = best.advisory == same.advisory and file_rank(best) > file_rank(same)
        return (ImportOutcome.UPGRADE if better else ImportOutcome.HAVE), same, None
    if (tagged := pending.same_tags(best)) is not None:
        return ImportOutcome.UNSURE, tagged, compare(best, tagged).reason
    return ImportOutcome.NEW, None, None


# Copies per lookup query: two bind parameters each, well under Postgres's 65535-parameter cap.
_LOOKUP_CHUNK = 5000


def _library_files(s: Session, copies: list[_Copy]) -> dict[Path | str, TrackFile]:
    """Library files these copies already are, keyed by source path and by md5; not the whole table."""
    known: dict[Path | str, TrackFile] = {}
    for i in range(0, len(copies), _LOOKUP_CHUNK):
        chunk = copies[i : i + _LOOKUP_CHUNK]
        paths = [c.path for c in chunk]
        hashes = [c.cache.content_hash for c in chunk if c.cache.content_hash]
        stmt = select(TrackFile).where(TrackFile.source_path.in_(paths) | TrackFile.content_hash.in_(hashes))
        for tf in s.scalars(stmt):
            known[tf.source_path] = tf
            if tf.content_hash:
                known.setdefault(tf.content_hash, tf)
    return known


def classify(s: Session, roots: list[Path], ctx: LadderContext | None = None) -> list[Candidate]:
    """Report every recording under `roots` as new / have / upgrade / unsure / removed against the library.

    Writes only `ScanCache` rows (and fingerprints of library files that had none). The library is its
    bound files (through the ladder's rungs, `match_file`) and its pending ones — imported, not yet
    landed — so two imports before a `land` follow the same rule as one. Within the batch, a recording
    sharing an earlier one's tags but not its audio is `unsure` too. Copies the library already holds
    (a `TrackFile.source_path`, or one with the same bytes) are still reported, from that file's own
    group, so a re-run lists the same recordings, now as `have`. Pass `ctx` to reuse it.
    """
    ctx = ctx or library_context(s)
    copies = _read(s, roots)
    known = _library_files(s, copies)
    pending = _Pending(list(s.scalars(select(TrackFile).where(TrackFile.track_id.is_(None)))), ctx.labels)

    def held(c: _Copy) -> TrackFile | None:
        """The library file that is this copy, by path or by bytes."""
        return known.get(c.path) or known.get(c.cache.content_hash or "")

    candidates = []
    for rec in _collapse(copies):
        best = TrackGroup.select_main_file([c.draft for c in rec.copies])
        best_copy = next(c for c in rec.copies if c.draft is best)
        others = [c.path for c in rec.copies if c is not best_copy]
        best.copies_date = earliest_files(others)
        holder = held(best_copy)
        bound = next((tf.track for c in rec.copies if (tf := held(c)) and tf.track is not None), None)
        canon = (bound.canon or bound) if bound else match_file(s, best, ctx)
        match = reason = None
        if canon is not None:
            outcome, reason = _group_outcome(canon, holder if holder is not None else best)
        else:
            outcome, match, reason = _pending_outcome(pending, holder if holder is not None else best)
        if holder is None and outcome not in SKIPPED:
            pending.add(best)  # later recordings of this batch compare against it too
        candidates.append(
            Candidate(
                paths=[c.path for c in rec.copies],
                best=best_copy.path,
                tags=best_copy.tags,
                fp=best_copy.fp,
                content_hash=best_copy.cache.content_hash or "",
                outcome=outcome,
                group_canon=canon,
                draft=best,
                in_library=holder is not None,
                match=match,
                reason=reason,
            )
        )
    return candidates


def lower_copies_date(tf: TrackFile, date: datetime | None) -> None:
    """Move `tf.copies_date` down to `date` when that is earlier (a skipped copy of a pending file)."""
    if date is not None and (tf.copies_date is None or date < tf.copies_date):
        tf.copies_date = date
