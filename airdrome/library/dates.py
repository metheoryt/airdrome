"""A track's date added: the earliest evidence of it (docs/model.md, *Importing a folder*).

Evidence is a source's date added (`SourceTrack.date_added`), the dates of the track's files on disk
(with `TrackFile.copies_date`, the copies folder import skipped beside a file) and its first play.
Anything dated before `EARLIEST` or in the future is ignored: an iTunes XML can carry a Mac-epoch 1904
date, a scrobble a 1970 one, a file a clock-skewed future mtime.

The stored date only ever moves earlier (`min(stored, evidence)`), never back up. A copy skipped at
folder import is evidence that lives nowhere in the DB, so a fresh recompute would raise its date
again. The cost: a date lowered by an alias that is later rejected stays until the DB is recreated.
"""

from collections import defaultdict
from collections.abc import Iterable
from datetime import UTC, datetime
from pathlib import Path

from sqlalchemy import func, select
from sqlalchemy.orm import Session, object_session

from airdrome.cloud.sources import SourceTrack
from airdrome.conf import settings
from airdrome.models import Track, TrackFile, TrackPlay


EARLIEST = datetime(1990, 1, 1, tzinfo=UTC)
"""Evidence dated before this is ignored (export epochs, zeroed clocks)."""


def _in_window(dt: datetime, now: datetime) -> bool:
    """Whether `dt` is plausible evidence: not before `EARLIEST`, not after `now`."""
    return EARLIEST <= dt <= now


def file_dates(path: Path) -> datetime | None:
    """The file's earliest plausible timestamp (mtime, ctime, birth time), or None if none / unreadable.

    st_ctime is creation time on Windows but inode-change time on Linux, where a `utime` or `copy2`
    sets it to now while mtime keeps the old date; the min is right either way. Each stamp is
    windowed on its own, so a future mtime drops out and leaves the ctime.
    """
    try:
        st = path.stat()
    except OSError:
        return None
    now = datetime.now(UTC)
    stamps = (st.st_mtime, st.st_ctime, getattr(st, "st_birthtime", None))
    dates = []
    for stamp in stamps:
        if stamp is None:
            continue
        try:
            dates.append(datetime.fromtimestamp(stamp, tz=UTC))
        except OverflowError, OSError, ValueError:
            continue  # a stamp outside the platform's range is no evidence
    return min((d for d in dates if _in_window(d, now)), default=None)


def earliest_files(paths: Iterable[Path]) -> datetime | None:
    """The earliest `file_dates` over `paths`, or None when none of them has one."""
    return min(filter(None, map(file_dates, paths)), default=None)


def _evidence(s: Session, track_ids: list[int] | None) -> dict[int, datetime]:
    """Earliest evidence per track id, for `track_ids` or (None) every track that has any.

    Sources and plays are one grouped SQL `min()` each; only files need Python (`stat`).
    """
    now = datetime.now(UTC)
    found: dict[int, list[datetime]] = defaultdict(list)

    grouped = ((SourceTrack.date_added, SourceTrack.track_id), (TrackPlay.played_at, TrackPlay.track_id))
    for col, key in grouped:
        stmt = select(key, func.min(col)).where(key.is_not(None), col.between(EARLIEST, now)).group_by(key)
        if track_ids is not None:
            stmt = stmt.where(key.in_(track_ids))
        for track_id, earliest in s.execute(stmt):
            found[track_id].append(earliest)

    stmt = select(
        TrackFile.track_id, TrackFile.source_path, TrackFile.library_path, TrackFile.copies_date
    ).where(TrackFile.track_id.is_not(None))
    if track_ids is not None:
        stmt = stmt.where(TrackFile.track_id.in_(track_ids))
    for track_id, source_path, library_path, copies_date in s.execute(stmt):
        # The organized copy counts too: once the source folder is gone it is the only file left.
        paths = [source_path] + ([settings.library_dir / library_path] if library_path else [])
        if (d := earliest_files(paths)) is not None:
            found[track_id].append(d)
        # The copies import skipped beside this file; windowed when they were read (`earliest_files`).
        if copies_date is not None and _in_window(copies_date, now):
            found[track_id].append(copies_date)

    return {track_id: min(dates) for track_id, dates in found.items()}


def earliest_evidence(track: Track) -> datetime | None:
    """The earliest evidence of a persisted `track` (sources, files, first play), or None."""
    s = object_session(track)
    assert s is not None, "earliest_evidence needs a track attached to a session"
    s.flush()
    return _evidence(s, [track.id]).get(track.id)


def lower_date_added(track: Track, evidence: datetime | None) -> bool:
    """Move `track.date_added` down to `evidence` when it is earlier; return whether it moved."""
    if evidence is None or evidence >= track.date_added:
        return False
    track.date_added = evidence
    return True


def refresh_date_added(s: Session, track_ids: Iterable[int] | None = None) -> int:
    """Lower each track's `date_added` to its earliest evidence; return how many rows changed.

    `track_ids` limits it to those tracks; None covers the whole library. Only flushes.
    """
    ids = None if track_ids is None else list(set(track_ids))
    if ids == []:
        return 0
    s.flush()  # evidence is read with SQL: pending sources, files and plays must be visible to it
    evidence = _evidence(s, ids)
    if not evidence:
        return 0
    # The whole library loads every track rather than binding tens of thousands of ids as parameters.
    stmt = select(Track) if ids is None else select(Track).where(Track.id.in_(ids))
    tracks = [t for t in s.scalars(stmt) if t.id in evidence]
    changed = sum(lower_date_added(t, evidence[t.id]) for t in tracks)
    s.flush()
    return changed
