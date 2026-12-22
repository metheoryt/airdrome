"""Removing a track from the library, undoing it, and deleting its files for good.

docs/model.md *Removal* and *Quarantine*. A removal is one row per track of the group (`Removal`), and it says
where the group's files belong; `settle` makes the disk agree, whichever way they disagree. A removed file's
library copy waits at `.airdrome/quarantine/<its old library path>`: the target is fixed, so after a crash the
file is at one end or the other and the next `settle` finds it.

The file rows stay bound to their tracks, after a purge too: import, the ladder and the gaps still know the
recording by them. `TrackFile.removed` tells every reader that places, plays or shows files to leave them out.
Source folders are never touched.

`remove`, `undo` and `purge` commit, unlike the other domain functions: a decision has to be durable before
the disk follows it, since a rollback cannot move a file back. None is called under a dry run.
"""

import os
from collections.abc import Collection
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

from rich.markup import escape
from sqlalchemy import delete, func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session

from airdrome.conf import settings
from airdrome.enums import DecisionOrigin
from airdrome.library import MAIN_SUBDIR, QUARANTINE_SUBDIR
from airdrome.models import Removal, Track, TrackFile, TrackGroup
from airdrome.normalize.dedup.decisions import key_text, track_key
from airdrome.normalize.dedup.persistence import recompute_main_files
from airdrome.normalize.dedup.store import key_json, removed_tracks, track_key_json


_LOCK = 126  # any constant of our own: the advisory lock's key


class RemovalError(ValueError):
    """An undo or a purge refused before anything was changed; its message says why."""


@dataclass
class Settled:
    """What one `settle` did on disk."""

    quarantined: list[TrackFile] = field(default_factory=list)
    restored: list[TrackFile] = field(default_factory=list)
    missing: list[Path] = field(default_factory=list)
    """Library paths with no file at either end: nothing was left to move."""
    blocked: list[Path] = field(default_factory=list)
    """Files left where they are, since another file holds the path they belong at."""

    def lines(self) -> list[str]:
        """What the owner has to look at, as console markup; empty when every file moved."""
        return [
            *(
                f"  [yellow]not moved, another file is in its place:[/yellow] {escape(str(p))}"
                for p in self.blocked
            ),
            *(f"  [yellow]no such file any more:[/yellow] {escape(str(p))}" for p in self.missing),
        ]


@dataclass(frozen=True)
class Removed:
    """One removed group: its canon, when it was removed, and its removed files."""

    canon: Track
    decided_at: datetime
    files: list[TrackFile]

    @property
    def quarantined(self) -> list[TrackFile]:
        """The files a purge deletes."""
        return [f for f in self.files if f.library_path is not None]


def lock(s: Session) -> None:
    """Wait for any other removal step or `organize`, until this transaction ends, then read everything anew.

    The server's schedule and a command are two processes: two of them clearing the inbox by position at once
    would take out an entry neither has read, and one moving a file by a row read before the other moved it
    would lose its path. So nothing read before the wait is trusted after it.
    """
    s.flush()
    s.execute(select(func.pg_advisory_xact_lock(_LOCK)))
    s.expire_all()


def remove(s: Session, tracks: Collection[Track], origin: DecisionOrigin) -> None:
    """Record the owner's removal of these tracks' groups, durably; the files move on the next `settle`."""
    now = datetime.now(UTC)
    members = {m.id: m for t in tracks for m in TrackGroup.of(t).members}
    for m in members.values():
        row = pg_insert(Removal).values(key=key_text(track_key(m)), decided_at=now, origin=origin)
        s.execute(row.on_conflict_do_nothing())
    recompute_main_files(s, {m.canon_id or m.id for m in members.values()})
    s.commit()


def unsettled(s: Session) -> list[TrackFile]:
    """The files that are not where the removals say they belong: a pass was cut short before moving them."""
    placed = select(TrackFile).where(TrackFile.library_path.is_not(None)).order_by(TrackFile.id)
    held = TrackFile.library_path.startswith(f"{QUARANTINE_SUBDIR}/")
    return list(s.scalars(placed.where(TrackFile.removed != held)))


def settle(s: Session) -> Settled:
    """Move every file to where the removals say it belongs, and commit. Safe to run at any time.

    A file moved whose new path was not saved (a crash) is found at the other end and only recorded.
    """
    lock(s)
    recompute_main_files(s, ())
    done = Settled()
    files = unsettled(s)
    if files:
        _require_library()
    for f in files:
        assert f.library_path is not None and f.place is not None  # selected with a path
        old = f.library_path
        new = QUARANTINE_SUBDIR / f.place if f.removed else f.place
        src, dst = settings.library_dir / old, settings.library_dir / new
        if src.exists() and dst.exists():
            done.blocked.append(old)
            continue
        if src.exists():
            dst.parent.mkdir(parents=True, exist_ok=True)
            os.rename(src, dst)
            _prune(src.parent)
        elif not dst.exists():
            f.library_path = None
            done.missing.append(old)
            continue
        f.library_path = new
        (done.quarantined if f.removed else done.restored).append(f)
    s.commit()
    return done


def _require_library() -> None:
    """Refuse to read files as gone when the whole library is (an unmounted disk)."""
    if not (settings.library_dir / MAIN_SUBDIR).is_dir():
        raise RemovalError(f"{settings.library_dir / MAIN_SUBDIR} is not there: is the disk mounted?")


def _prune(folder: Path) -> None:
    """Delete `folder` and its parents while they are empty, below the two trees airdrome keeps."""
    keep = {settings.library_dir, *settings.library_dir.glob("*"), settings.library_dir / QUARANTINE_SUBDIR}
    while folder not in keep and folder.is_relative_to(settings.library_dir):
        try:
            folder.rmdir()
        except OSError:  # not empty
            return
        folder = folder.parent


def removed_groups(s: Session, track_ids: Collection[int] | None = None) -> list[Removed]:
    """The removed groups, latest first; only those of `track_ids` (any member) when given.

    An id naming no removed track is a `RemovalError`.
    """
    when: dict[int, datetime] = {}
    # A copy bound after the mark has no removal of its own: it is known by its group.
    root = func.coalesce(Track.canon_id, Track.id)
    rows = select(root, Removal.decided_at).join(Removal, key_json(Removal.key) == track_key_json())
    for root_id, at in s.execute(rows):
        when[root_id] = max(at, when.get(root_id, at))
    if track_ids is not None:
        named = dict(s.execute(select(Track.id, root).where(Track.id.in_(track_ids))).tuples().all())
        if unknown := sorted(i for i in track_ids if named.get(i) not in when):
            raise RemovalError(f"not removed: track(s) {', '.join(map(str, unknown))}")
        when = {r: at for r, at in when.items() if r in named.values()}
    out = []
    for canon in s.scalars(select(Track).where(Track.id.in_(when))):
        files = [f for m in TrackGroup.of(canon).members for f in m.files if f.removed]
        out.append(Removed(canon, when[canon.id], files))
    return sorted(out, key=lambda r: (r.decided_at, r.canon.id), reverse=True)


def undo(s: Session, groups: list[Removed]) -> Settled:
    """Put removed groups back as they were: their removals go, then their files move back. Commits.

    A file purged meanwhile whose source is still there has no place yet: the next `organize` gives it one.
    One with no source either is gone, and so is its row: the track is then one with no file, which the
    wanted list offers and an import may fill again.
    """
    _require_library()
    lock(s)
    for g in groups:
        ids = TrackGroup.of(g.canon).ids
        keys = select(track_key_json()).where(Track.id.in_(ids))
        s.execute(delete(Removal).where(key_json(Removal.key).in_(keys)))
    recompute_main_files(s, [g.canon.id for g in groups])
    s.commit()
    settled = settle(s)
    # After the moves: a file deleted without a purge (or by one cut before its commit) shows only there.
    for f in [f for g in groups for f in g.files]:
        if f.library_path is None and not f.source_path.exists():
            assert f.track is not None  # a removed file is bound
            f.track.files.remove(f)  # delete-orphan
    recompute_main_files(s, [g.canon.id for g in groups])
    s.commit()
    return settled


def purge(s: Session, groups: list[Removed]) -> int:
    """Delete the quarantined files of `groups` for good; return how many. Commits after each file.

    Only ever a file inside the quarantine: one still waiting to move is settled first, and one that could not
    move is left alone. The rows stay, so the recording is still known and never comes back by an import.
    """
    settle(s)
    lock(s)
    _require_library()
    deleted = 0
    for f in [f for g in groups for f in g.files]:
        # Read under the lock (`lock` expires every row): an undo may have come first.
        if not (f.removed and f.quarantined and f.library_path is not None):
            continue
        path = settings.library_dir / f.library_path
        path.unlink(missing_ok=True)
        _prune(path.parent)
        f.library_path = None
        s.commit()
        lock(s)
        deleted += 1
    s.commit()
    return deleted


def is_removed(s: Session, root_id: int) -> bool:
    """Whether the group of this canon was removed and has nothing in the library since."""
    group = TrackGroup.of(s.get_one(Track, root_id))
    removed = removed_tracks().where(Track.id.in_(group.ids)).exists()
    return not group.live_files and bool(s.scalar(select(removed)))
