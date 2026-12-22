from __future__ import annotations

from collections.abc import Iterable

from sqlalchemy import func, select, update
from sqlalchemy.orm import Session, aliased

from airdrome.models import Track, TrackFile, TrackGroup
from airdrome.normalize.dedup.store import main_choices, removed_tracks


def flatten_canon_chains(session: Session) -> int:
    """Repoint any canon_id whose target is itself a twin to the root.

    Enforces the flat invariant documented on Track.canon_id so every reader
    can resolve canonicality with a single hop. Idempotent; asserts no chain
    remains.
    """
    pairs = session.execute(select(Track.id, Track.canon_id)).all()
    canon_of = dict(pairs)

    changed = 0
    for tid, cid in pairs:
        if cid is None:
            continue
        seen = {tid}
        root = cid
        while True:
            nxt = canon_of.get(root)
            if nxt is None or root in seen:
                break
            seen.add(root)
            root = nxt
        if root != cid:
            session.execute(update(Track).where(Track.id == tid).values(canon_id=root))
            changed += 1
    if changed:
        session.flush()

    canon = aliased(Track)
    remaining = session.scalar(
        select(func.count())
        .select_from(Track)
        .join(canon, Track.canon_id == canon.id)
        .where(canon.canon_id.is_not(None))
    )
    assert remaining == 0, f"canon chains remain after flatten: {remaining}"
    return changed


def flag_removed(session: Session) -> set[int]:
    """Set `TrackFile.removed` from the owner's removals; return the canon ids of the groups that changed.

    A file is removed when its track is, or when it sits in a removed track's group and that group has
    nothing placed in the library: a copy imported before the mark and bound after it must not bring the
    recording back. "Placed", not "bound": such a copy would otherwise count itself. So a copy that only
    `dedup` joins to the removed group, after `organize` has placed it as a track of its own, stays: a file
    in the library is taken out by the owner's mark alone. Flushes only.
    """
    session.flush()
    gone: set[int] = set()
    roots: set[int] = set()
    for track_id, root_id in session.execute(removed_tracks()):
        gone.add(track_id)
        roots.add(root_id)
    root = func.coalesce(Track.canon_id, Track.id)
    files = session.execute(
        select(TrackFile, root)
        .join(Track, Track.id == TrackFile.track_id)
        .where(root.in_(roots) | TrackFile.removed)
    ).all()
    placed = {r for f, r in files if f.track_id not in gone and f.library_path and not f.quarantined}
    changed: set[int] = set()
    for f, root_id in files:
        removed = f.track_id in gone or (root_id in roots and root_id not in placed)
        if f.removed != removed:
            f.removed = removed
            changed.add(root_id)
    session.flush()
    return changed


def recompute_main_files(session: Session, root_ids: Iterable[int] | None = None) -> int:
    """Re-pick the single `is_main` file for every dedup group (or only the groups rooted at `root_ids`).

    A group's main file is the owner's chosen file in it, else the best copy among the canon's core (the
    whole group when the core has no file, see `TrackGroup.pick_main`); when the canon graph changes (a
    `dedup` run or an MCP point edit) a merge can
    leave two already-organized files marked main, or the best copy can land on
    a member that no longer owns the flag. Walk every canon root (canon_id IS
    NULL — true canons and singletons alike) and let `TrackGroup.recompute_main`
    re-mark exactly one file per group. Returns the number of groups whose main
    file changed; caller commits. (This only updates the flag — files already on
    disk are not relocated; physical re-placement is the reconcile roadmap.)

    Removed files are flagged first (`flag_removed`), since they are never main.

    `root_ids` scopes the walk to the groups a point edit touched; an id that is no longer a root is
    skipped (its files now belong to its new root's group, which the caller passes too).
    """
    reflagged = flag_removed(session)  # flushes: pending canon_id writes are visible to the root query
    choices = main_choices(session)  # the owner's chosen files outrank file_rank (model, *Main file choice*)
    changed = 0
    roots = select(Track).where(Track.canon_id.is_(None))
    if root_ids is not None:
        roots = roots.where(Track.id.in_({*root_ids, *reflagged}))
    for root in session.scalars(roots):
        group = TrackGroup.of(root)
        # Compare the full set so a cleared stale second main also counts.
        before = {f.id for m in group.members for f in m.files if f.is_main}
        chosen = group.recompute_main(choices)
        if chosen is not None and before != {chosen.id}:
            changed += 1
    session.flush()
    return changed
