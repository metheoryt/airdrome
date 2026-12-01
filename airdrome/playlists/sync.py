"""Remote-agnostic playlist sync engine.

Drives one reconcile pass between Airdrome and a single read-write remote (a player), both
directions. Sources are not merged here (`take.py`). The 3-way merge operates on canonical `Track.id`s;
remote-specific translation is delegated to the `PlaylistAdapter`. Tracks unresolvable
on either side stay put on whichever side holds them — see the `PlaylistLink` docstring
for the rule on what makes it into the snapshot/base.
"""

from collections import Counter
from collections.abc import Callable
from datetime import UTC, datetime

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from airdrome.enums import Source
from airdrome.models import Playlist, PlaylistLink, PlaylistTrack, Track

from .adapter import ExternalPlaylist, ExternalTrackRef, PlaylistAdapter


def _resolve_canonical(s: Session, track_id: int) -> int:
    """Resolve to the canonical track ID with a single hop.

    canon_id is terminal by invariant (see Track.canon_id; enforced by
    flatten_canon_chains), so no chain walking is needed.
    """
    track = s.get(Track, track_id)
    if track is None or track.canon_id is None or track.canon_id == track_id:
        return track_id
    return track.canon_id


def _three_way_merge(base: list[int], ours: list[int], theirs: list[int]) -> list[int]:
    """Multiset 3-way merge that preserves duplicate entries.

    A playlist may list the same canonical track more than once, so this works
    on *counts*, not sets. With a known `base` the merged count of a track is
    ``ours + theirs - base`` clamped at zero, so additions and removals from
    either side both apply. With no base (the first sync of a pair) we cannot
    tell a genuine add from shared history, so we union by the larger
    multiplicity instead. `ours` order leads; each extra copy `theirs` contributes is
    inserted after the track it follows in `theirs` (past what only `ours` added there),
    so a track added mid-list on one side keeps its place (#63).
    """
    base_c, ours_c, theirs_c = Counter(base), Counter(ours), Counter(theirs)
    has_base = bool(base)
    target: dict[int, int] = {}
    for cid in set(base_c) | set(ours_c) | set(theirs_c):
        if has_base:
            target[cid] = max(0, ours_c[cid] + theirs_c[cid] - base_c[cid])
        else:
            target[cid] = max(ours_c[cid], theirs_c[cid])

    merged: list[int] = []
    emitted: Counter[int] = Counter()
    for cid in ours:  # our order and multiplicity first
        if emitted[cid] < target[cid]:
            merged.append(cid)
            emitted[cid] += 1
    # Then whatever extra copies `theirs` contributes, each after its predecessor there. `after` is the
    # index in `merged` of the last copy placed for the previous `theirs` entry, -1 before any.
    after = -1
    placed: Counter[int] = Counter()  # copies of each track in `theirs` walked so far
    for cid in theirs:
        placed[cid] += 1
        if emitted[cid] < target[cid]:
            # Past the entries `ours` added there that `theirs` lacks: two sides adding after the same
            # track keep `ours` first, and with no shared track at all `theirs`' adds go after `ours`.
            at = after + 1
            while at < len(merged) and merged[at] not in theirs_c:
                at += 1
            merged.insert(at, cid)
            emitted[cid] += 1
            after = at
        else:
            # The n-th copy in `theirs` anchors on the n-th in `merged`; its last copy on the last one, so
            # a track `ours` lists more often than `theirs` keeps what followed it after all its copies.
            n = emitted[cid] if placed[cid] == theirs_c[cid] else min(placed[cid], emitted[cid])
            after = _nth_index(merged, cid, n, fallback=after)
    return merged


def _nth_index(seq: list[int], value: int, n: int, *, fallback: int) -> int:
    """Index of the `n`-th (1-based) occurrence of `value` in `seq`, else `fallback`."""
    seen = 0
    for i, v in enumerate(seq):
        if v == value:
            seen += 1
            if seen == n:
                return i
    return fallback


def _common_order(base: list[int], seq: list[int]) -> list[int]:
    """`seq` restricted to the copies it shares with `base` (the first ones of each track), in its order."""
    keep = Counter(base) & Counter(seq)
    taken: Counter[int] = Counter()
    out: list[int] = []
    for cid in seq:
        if taken[cid] < keep[cid]:
            taken[cid] += 1
            out.append(cid)
    return out


def _reordered(base: list[int], seq: list[int]) -> bool:
    """Whether `seq` moved tracks relative to `base` — additions and removals alone are not a reorder."""
    return _common_order(base, seq) != _common_order(seq, base)


def _place_foreign(current: list[str], desired: list[str], foreign: set[str]) -> list[str]:
    """`desired` with each foreign ref (#29) put back after the ref it followed in `current`.

    A foreign ref (one no airdrome track resolves to) never enters the merge, so it has no place in
    `desired`; anchoring it to its predecessor keeps where the owner put it. One whose predecessor is
    gone goes to the end.
    """
    anchored: dict[str | None, list[str]] = {}
    prev: str | None = None
    for rid in current:
        if rid in foreign:
            anchored.setdefault(prev, []).append(rid)
        else:
            prev = rid
    out = list(anchored.pop(None, []))
    for rid in desired:
        out.append(rid)
        out.extend(anchored.pop(rid, []))
    for rest in anchored.values():
        out.extend(rest)
    return out


def remote_membership(adapter: PlaylistAdapter, ext: ExternalPlaylist | None) -> list[int]:
    """Canonical ids a remote currently reports for a playlist, in order, with duplicates.

    Refs the remote holds that don't resolve to a canonical track are dropped — they
    stay remote-only rather than reading as members. Used by the orchestrator's
    pre-pass to gather each remote's `theirs` for conflict detection.
    """
    if ext is None:
        return []
    refs = adapter.get_track_refs(ext.id)
    return [c for r in refs if (c := adapter.to_canonical_track(r)) is not None]


def _airdrome_canonical_ids(s: Session, playlist_id: int) -> list[int]:
    """Resolved canonical IDs of an Airdrome playlist, in order, *with* duplicates.

    Multiplicity is meaningful — the playlist may hold a track more than once —
    so the duplicates are kept; the merge mirrors them faithfully.
    """
    rows = s.scalars(
        select(PlaylistTrack).where(PlaylistTrack.playlist_id == playlist_id).order_by(PlaylistTrack.position)
    ).all()
    return [_resolve_canonical(s, pt.track_id) for pt in rows]


def _apply_to_airdrome(s: Session, playlist_id: int, merged_canon: list[int]) -> None:
    s.execute(delete(PlaylistTrack).where(PlaylistTrack.playlist_id == playlist_id))
    s.flush()
    for pos, track_id in enumerate(merged_canon, start=1):
        s.add(PlaylistTrack(playlist_id=playlist_id, track_id=track_id, position=pos))
    s.flush()


def _upsert_link(
    s: Session,
    playlist: Playlist,
    link: PlaylistLink | None,
    remote: Source,
    external_id: str,
    snapshot: list[int],
) -> None:
    """Record the post-reconcile base for this (playlist, remote) pair."""
    now = datetime.now(UTC)
    if link is None:
        s.add(
            PlaylistLink(
                playlist_id=playlist.id,
                remote=remote,
                external_id=external_id,
                synced_track_ids=snapshot,
                synced_at=now,
            )
        )
    else:
        link.synced_track_ids = snapshot
        link.external_id = external_id  # heal in case the remote rotated the id (rare)
        link.synced_at = now
    s.flush()


def _sync_pair(
    s: Session,
    adapter: PlaylistAdapter,
    playlist: Playlist,
    ext: ExternalPlaylist | None,
    link: PlaylistLink | None,
    make_ext: Callable[[], ExternalPlaylist],
) -> bool:
    """Multiset 3-way merge one playlist with its backend mirror, both directions.

    Duplicate entries are preserved: the merge mirrors multiplicity, and the order
    too (docs/model.md *Remotes*, #63). The backend write-back compares ref-id lists
    (not canon membership) and rewrites the backend list whole when they differ, so it
    stays idempotent even when `to_canonical_track` and `from_canonical_track` are not
    perfect inverses. `ext` is None when no backend
    playlist exists yet; `make_ext` lazily creates one only once there is at least
    one track to push, so empty playlists never reach the backend.

    Writable remotes only: a source's playlists are applied by `take.py`, never merged.

    Returns True if any change reached either side.
    """
    raw_ours = _airdrome_canonical_ids(s, playlist.id)
    base = link.synced_track_ids if link else []
    ours = raw_ours

    refs = adapter.get_track_refs(ext.id) if ext is not None else []
    ref_by_id: dict[str, ExternalTrackRef] = {r.id: r for r in refs}
    current_counts = Counter(r.id for r in refs)
    ref_to_canon: dict[str, int | None] = {rid: adapter.to_canonical_track(r) for rid, r in ref_by_id.items()}
    theirs = [c for r in refs if (c := ref_to_canon[r.id]) is not None]  # ordered, with multiplicity
    canon_to_ref: dict[int, ExternalTrackRef] = {
        c: ref_by_id[rid] for rid, c in ref_to_canon.items() if c is not None
    }

    # Whose order leads (docs/model.md *Remotes*, #63): the backend's when only it was reordered since the
    # base (a hand reorder in Navidrome comes in), else airdrome's — the hub wins when both moved tracks.
    # Counts are symmetric either way. A mirror primes the base to `theirs`, so it is never "reordered".
    if base and _reordered(base, theirs) and not _reordered(base, ours):
        merged = _three_way_merge(base, theirs, ours)
    else:
        merged = _three_way_merge(base, ours, theirs)
    changed_airdrome = merged != raw_ours

    # Resolve each merged copy to a backend ref, preserving multiplicity. Reuse the
    # ref already in the backend when present (stable), else materialise one.
    desired: list[str] = []
    for canon in merged:
        ref = canon_to_ref.get(canon) or adapter.from_canonical_track(canon)
        if ref is None:
            # Airdrome has the track but the backend can't represent it — leave it
            # Airdrome-only; it stays out of the snapshot so it reads as steady state.
            continue
        ref_by_id.setdefault(ref.id, ref)
        desired.append(ref.id)
    # A backend ref no Airdrome track resolves to never enters the merge, so it would read as unwanted
    # and be removed. It stays put instead (#29), after the ref it followed: a Navidrome file Airdrome
    # does not index, or a track a fold moved in, must survive every write to the playlist.
    current = [r.id for r in refs]
    foreign = {rid for rid in current_counts if ref_to_canon.get(rid) is None}
    target = _place_foreign(current, desired, foreign)

    # Lazily create the backend playlist only if there is something to mirror.
    if ext is None and desired:
        ext = make_ext()
        current = []  # brand-new playlist starts empty

    # The backend gets the whole list in order whenever it differs, order included (#63). Adding only
    # the refs whose count changed appended them at the end (`add_track` appends), so a track inserted
    # mid-list landed last and a pure reorder never reached the backend. `remove_track` clears every
    # row of a ref, so the rewrite clears each ref once and re-adds the list from the top. Compared as
    # ref ids, not canons, so an imperfect round trip (`to_canonical_track` ∘ `from_canonical_track`
    # not the identity) reads as steady state.
    added = removed = 0
    if ext is not None and target != current:
        for rid in dict.fromkeys(current):
            adapter.remove_track(ext.id, ref_by_id[rid])
        removed = len(current)
        for rid in target:
            adapter.add_track(ext.id, ref_by_id[rid])
        added = len(target)

    # Snapshot the canon multiset *as the backend now reports it*, so next run's
    # `theirs` matches `base` and an imperfect round-trip can't read as a delete.
    snapshot: list[int] = []
    for rid in desired:
        canon = ref_to_canon[rid] if rid in ref_to_canon else adapter.to_canonical_track(ref_by_id[rid])
        if canon is not None:
            snapshot.append(canon)

    changed_backend = added > 0 or removed > 0

    if changed_backend:
        adapter.commit()
    if changed_airdrome:
        _apply_to_airdrome(s, playlist.id, merged)

    if ext is not None:
        _upsert_link(s, playlist, link, adapter.remote, ext.id, snapshot)

    return changed_backend or changed_airdrome
