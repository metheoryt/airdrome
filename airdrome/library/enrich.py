"""Re-enrich existing `TrackFile` rows: tags, ids, md5 and chromaprint fingerprint.

`reenrich` is also how a source re-tagged in Picard is picked up (docs/model.md *File*): it reads the copy
the owner tags (`TrackFile.tag_path`, the source while it exists), and when those bytes changed it copies
them over the library copy and moves the owner's decisions keyed by the old content hash to the new one.
"""

import os
import shutil
from collections.abc import Collection, Iterable, Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path

from mutagen import MutagenError
from sqlalchemy import select
from sqlalchemy.orm import Session

from airdrome.conf import settings
from airdrome.enums import Advisory
from airdrome.library import fingerprint
from airdrome.library.sameness import same_audio
from airdrome.library.tags import file_md5
from airdrome.models import TrackFile
from airdrome.normalize.dedup.store import carry_file_decisions


@dataclass
class EnrichStats:
    """Counters for one `reenrich` pass; `with_*` are coverage over the files seen."""

    seen: int = 0
    updated: int = 0
    missing: int = 0  # file absent or unreadable (corrupt tags/container)
    fp_failed: int = 0
    with_mbid: int = 0
    with_fp: int = 0
    tags_changed: int = 0  # files whose tags (`_TAG_FIELDS`) differ from what was stored
    ids_gained: int = 0  # files that had no recording id and have one now
    copies_refreshed: int = 0  # library copies overwritten (or, dry run, to be) from their re-tagged source
    decisions_moved: int = 0  # version labels and file pairs moved to a re-tagged file's new hash
    audio_changed: int = 0  # files whose new bytes are not the same audio: their decisions stay behind
    # Organized files read from the library copy because the source is gone: `organize --move`, or a
    # source Picard moved or renamed (its re-tag is then never seen), so the summary shows the count.
    source_gone: int = 0


# What "the tags changed" compares: the fields a re-tag in Picard can change and airdrome reads.
_TAG_FIELDS = (
    "title",
    "artist",
    "album",
    "album_artist",
    "date",
    "recording_mbid",
    "release_mbid",
    "release_group_mbid",
    "album_artist_mbids",
    "advisory",
)


@dataclass(frozen=True)
class _Before:
    """A file's stored evidence before the pass: what a re-tag is compared against (a `sameness.Copy`)."""

    content_hash: str | None
    fingerprint: list[int] | None
    fp_duration: float | None
    recording_mbid: str | None
    advisory: Advisory | None
    tags: tuple

    @classmethod
    def of(cls, f: TrackFile) -> _Before:
        """Snapshot `f` as it is stored now."""
        return cls(
            f.content_hash,
            f.fingerprint,
            f.fp_duration,
            f.recording_mbid,
            f.advisory,
            tuple(getattr(f, n) for n in _TAG_FIELDS),
        )


def _compute_or_none(path: Path) -> fingerprint.Fingerprint | None:
    """Fingerprint one path (runs in a worker thread, so it touches no ORM state); failure yields None."""
    try:
        return fingerprint.compute(path)
    except fingerprint.FingerprintError:
        return None


def fingerprint_files(s: Session, files: list[TrackFile], workers: int = 4) -> int:
    """Fingerprint `files` in parallel and store the result; return how many succeeded.

    Only the `fpcalc` subprocess runs in the pool threads; ORM attributes are written on the
    calling thread, since a Session is not thread-safe. Failures are counted, never raised.
    """
    done = 0
    # Paths are read on the calling thread: tag_path reads ORM attributes, and a lazy load from a pool
    # thread would use the Session concurrently. The tagged copy, as `enrich` reads: under a dry run the
    # library copy still holds the old bytes.
    paths = [f.tag_path for f in files]
    with ThreadPoolExecutor(max_workers=workers) as pool:
        for file, fp in zip(files, pool.map(_compute_or_none, paths), strict=True):
            if fp is None:
                continue
            file.fingerprint = fp.raw
            file.fp_duration = fp.duration
            done += 1
    s.flush()
    return done


def _refresh(file: TrackFile, force: bool) -> bool | None:
    """Re-read tags/ids/md5 of `file`; True if refreshed, False if skipped, None if missing/unreadable."""
    path = file.tag_path
    if not path.is_file():
        return None
    old_hash = file.content_hash
    try:
        # The md5 is the change detector, so it is read on every run — but only when there is a
        # stored hash and fingerprint to compare against; otherwise enrich() computes it anyway.
        if (
            not force
            and file.content_hash
            and file.fingerprint is not None
            and file_md5(path) == file.content_hash
        ):
            return False
        file.enrich()
    except OSError, ValueError, MutagenError:
        return None
    if file.content_hash != old_hash:
        # New bytes make the stored fingerprint stale. Unchanged bytes (--force) keep it, so a
        # transient fpcalc failure cannot destroy a good one.
        file.fingerprint = None
        file.fp_duration = None
    return True


def _refresh_library_copy(file: TrackFile, dry_run: bool) -> bool:
    """Copy a re-tagged source over its library copy (not under `dry_run`); False when there is none.

    The library copy is airdrome's own output, rebuilt from the source (docs/model.md *File*), so it is
    overwritten. Written beside it and renamed into place, so Navidrome never reads half a file. `copy2`
    keeps the source's mtime, as `organize` does: it is date-added evidence.
    """
    if file.library_path is None or file.tag_path != file.source_path:
        return False  # never organized, or moved into the library: the library copy is the tagged one
    dst = settings.library_dir / file.library_path
    if not dst.is_file():
        return False  # nothing placed there: `organize` places it
    if dry_run:
        return True
    part = dst.with_name(f".{dst.name}.airdrome-part")
    shutil.copy2(file.source_path, part)
    os.replace(part, dst)
    return True


def reenrich(
    s: Session,
    *,
    force: bool = False,
    workers: int = 4,
    dry_run: bool = False,
    file_ids: Collection[int] | None = None,
    vouched: Mapping[str, str] | None = None,
) -> EnrichStats:
    """Refresh evidence for every `TrackFile` (or only `file_ids`) from its `tag_path`; never rebinds.

    A file whose bytes changed has its library copy refreshed from the source (skipped under `dry_run`:
    a rollback cannot undo a file write) and, when its audio is the same, the owner's decisions on its
    old content hash moved to the new one. `vouched` maps old to new hashes whose decisions move even
    though the audio changed: the tagging workspace's re-cuts (#66), where the caller knows the lineage.
    """
    stats = EnrichStats()
    query = select(TrackFile).order_by(TrackFile.id)
    if file_ids is not None:
        # A removed one too: `tag adopt` has just replaced its source, and only this call knows the pair.
        query = query.where(TrackFile.id.in_(file_ids))
    else:
        # A removed file is out of the library; an undone one is read again by the next run.
        query = query.where(~TrackFile.removed)
    files: Iterable[TrackFile] = s.scalars(query).all()
    to_fingerprint: list[TrackFile] = []
    alive: list[TrackFile] = []
    retagged: list[tuple[TrackFile, _Before]] = []
    for file in files:
        stats.seen += 1
        stats.source_gone += file.tag_path != file.source_path
        before = _Before.of(file)
        outcome = _refresh(file, force)
        if outcome is None:
            stats.missing += 1
            continue
        alive.append(file)
        if outcome:
            stats.updated += 1
            to_fingerprint.append(file)
            if before.content_hash and file.content_hash != before.content_hash:
                retagged.append((file, before))
                if _refresh_library_copy(file, dry_run):
                    stats.copies_refreshed += 1
            if before.content_hash is not None:  # a first read is not a change
                stats.tags_changed += tuple(getattr(file, n) for n in _TAG_FIELDS) != before.tags
                stats.ids_gained += before.recording_mbid is None and file.recording_mbid is not None
        stats.with_mbid += file.recording_mbid is not None
    s.flush()
    ok = fingerprint_files(s, to_fingerprint, workers)
    stats.fp_failed = len(to_fingerprint) - ok
    # Counted after fingerprinting so a refreshed file is neither missed nor counted twice.
    stats.with_fp = sum(f.fingerprint is not None for f in alive)
    moves: dict[str, str] = {}
    vouched = vouched or {}
    for file, before in retagged:
        assert before.content_hash  # retagged: the old hash is set
        if vouched.get(before.content_hash) == file.content_hash or same_audio(before, file):
            assert before.content_hash and file.content_hash  # retagged: both hashes are set
            moves[before.content_hash] = file.content_hash
        else:
            stats.audio_changed += 1
    stats.decisions_moved = carry_file_decisions(s, moves)
    return stats
