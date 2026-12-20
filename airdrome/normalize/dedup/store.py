"""Session-level access to the decision tables: load, newest-wins upsert, import, export and resolve.

Also the mirror hand-off (`stash_mirror_snapshot`): the snapshot is taken here, inside the writing
transaction, and `mirror.py` writes it after the commit. Kept free of module-level mirror and legacy
imports so `persistence` and `mirror` can build on it without a cycle.
"""

from collections.abc import Iterable
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import TYPE_CHECKING

import sqlalchemy as sa
from sqlalchemy import ColumnElement, select
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import InstrumentedAttribute, Session

from airdrome.enums import DecisionKind, DecisionOrigin
from airdrome.models import (
    AliasBind,
    AliasReject,
    CanonChoice,
    FilePairDecision,
    FollowedPlaylist,
    MainFileChoice,
    PairDecision,
    PlaylistSeen,
    Track,
    TrackAlias,
    TrackFile,
    VersionLabel,
    WantedVerdict,
)
from airdrome.normalize.dedup.decisions import (
    ALIAS_KEY_FIELDS,
    TRACK_KEY_FIELDS,
    Bind,
    Canon,
    Decisions,
    FilePair,
    Follow,
    Label,
    MainChoice,
    Outcome,
    Pair,
    Reject,
    Resolution,
    Seen,
    VerdictDecision,
    dump_v3,
    file_pair,
    key_text,
    require_aware,
    resolve,
)


if TYPE_CHECKING:
    from airdrome.normalize.dedup.legacy import Converted


# Every table holding owner decisions about tracks, aliases and files: the mirror exports them with the rest
# and restores them only when all of them are empty.
DECISION_TABLES = (
    PairDecision,
    CanonChoice,
    WantedVerdict,
    AliasReject,
    AliasBind,
    FilePairDecision,
    VersionLabel,
    MainFileChoice,
)
# The playlist tables the mirror carries too; each is restored whenever it alone is empty (`mirror`).
PLAYLIST_TABLES = (FollowedPlaylist, PlaylistSeen)


# --- keys in SQL -------------------------------------------------------------
# A stored key is compact JSON text (`decisions.key_text`). Compared as `jsonb` against an array built from
# the raw columns it is exact (a NULL column is JSON null, never ""), independent of the text's spacing, and
# hashable, so a key join over the whole library is one hash join.


def key_json(col: InstrumentedAttribute[str] | ColumnElement[str]) -> ColumnElement:
    """A stored key text column as `jsonb`."""
    return sa.cast(col, JSONB)


def track_key_json(t: type[Track] = Track) -> ColumnElement:
    """The natural key of track rows `t` as a `jsonb` array, comparable with `key_json`.

    The same shape as `key_text`: four items when the version is empty, five otherwise — or a verdict on an
    unversioned track would stop matching its key.
    """
    cols = [getattr(t, f) for f in TRACK_KEY_FIELDS]
    return sa.case(
        (t.version == "", sa.func.jsonb_build_array(*cols[:-1])),
        else_=sa.func.jsonb_build_array(*cols),
    )


def alias_key_json(a: type[TrackAlias] = TrackAlias) -> ColumnElement:
    """The key of alias rows `a` as a `jsonb` array, comparable with `key_json`."""
    return sa.func.jsonb_build_array(*(getattr(a, f) for f in ALIAS_KEY_FIELDS))


def is_rejected(a: type[TrackAlias] = TrackAlias) -> ColumnElement[bool]:
    """True for alias rows `a` the owner rejected (an `AliasReject` names their key)."""
    return select(AliasReject.id).where(key_json(AliasReject.key) == alias_key_json(a)).exists()


def edit_time(stored_at: datetime | None) -> datetime:
    """The time of an owner's edit over a stored row: now, or 1 µs after the stored row if that is later.

    The edit is the newest decision by definition. A stored row at or after now (a file from a box whose
    clock ran fast, or two edits within one clock tick) would otherwise win the strictly-newer upsert and
    silently drop the edit.
    """
    now = datetime.now(UTC)
    if stored_at is not None and stored_at >= now:
        return stored_at + timedelta(microseconds=1)
    return now


class Upsert(StrEnum):
    """What an upsert did with the incoming decision."""

    CREATED = "created"
    REPLACED = "replaced"
    KEPT = "kept"


def live_keys(s: Session) -> dict[str, int]:
    """Map key text -> track id for every track, from the key columns (no entity load)."""
    rows = s.execute(select(Track.id, *(getattr(Track, f) for f in TRACK_KEY_FIELDS)))
    return {key_text(tuple(key)): tid for tid, *key in rows}


def load_pairs(s: Session) -> list[Pair]:
    """Every stored pair decision, sorted in Python by (a, b) (SQL collation order differs)."""
    rows = s.scalars(select(PairDecision))
    pairs = [Pair(r.key_a, r.key_b, r.kind, r.decided_at, r.origin) for r in rows]
    return sorted(pairs, key=lambda p: (p.a, p.b))


def load_canons(s: Session) -> list[Canon]:
    """Every stored canon choice, sorted in Python by track key text."""
    return sorted(
        (Canon(r.key, r.decided_at, r.origin) for r in s.scalars(select(CanonChoice))), key=lambda c: c.track
    )


def upsert_pair(s: Session, p: Pair) -> Upsert:
    """Store `p`, replacing an existing row for the same ends only if `p` is strictly newer."""
    require_aware(p.decided_at)
    if not p.a < p.b:  # build pairs with `pair()`; a backwards one would add a second row for the same ends
        raise ValueError("a pair must have a < b")
    row = s.scalars(select(PairDecision).filter_by(key_a=p.a, key_b=p.b)).one_or_none()
    if row is None:
        s.add(PairDecision(key_a=p.a, key_b=p.b, kind=p.kind, decided_at=p.decided_at, origin=p.origin))
        s.flush()
        return Upsert.CREATED
    if p.decided_at <= row.decided_at:
        return Upsert.KEPT
    row.kind, row.decided_at, row.origin = p.kind, p.decided_at, p.origin
    s.flush()
    return Upsert.REPLACED


def upsert_canon(s: Session, c: Canon) -> Upsert:
    """Store `c`, replacing an existing row for the same track only if `c` is strictly newer."""
    require_aware(c.decided_at)
    row = s.scalars(select(CanonChoice).filter_by(key=c.track)).one_or_none()
    if row is None:
        s.add(CanonChoice(key=c.track, decided_at=c.decided_at, origin=c.origin))
        s.flush()
        return Upsert.CREATED
    if c.decided_at <= row.decided_at:
        return Upsert.KEPT
    row.decided_at, row.origin = c.decided_at, c.origin
    s.flush()
    return Upsert.REPLACED


def load_verdicts(s: Session) -> list[VerdictDecision]:
    """Every stored wanted verdict, sorted in Python by (kind, key)."""
    rows = s.scalars(select(WantedVerdict))
    verdicts = [VerdictDecision(r.kind, r.key, r.verdict, r.note, r.decided_at, r.origin) for r in rows]
    return sorted(verdicts, key=lambda v: (v.kind.value, v.key))


def load_rejects(s: Session) -> list[Reject]:
    """Every stored alias reject, sorted in Python by alias key text."""
    return sorted(
        (Reject(r.key, r.decided_at, r.origin) for r in s.scalars(select(AliasReject))), key=lambda r: r.alias
    )


def upsert_verdict(s: Session, v: VerdictDecision) -> Upsert:
    """Store `v`, replacing an existing row for the same target only if `v` is strictly newer."""
    require_aware(v.decided_at)
    row = s.scalars(select(WantedVerdict).filter_by(kind=v.kind, key=v.key)).one_or_none()
    if row is None:
        s.add(
            WantedVerdict(
                kind=v.kind,
                key=v.key,
                verdict=v.verdict,
                note=v.note,
                decided_at=v.decided_at,
                origin=v.origin,
            )
        )
        s.flush()
        return Upsert.CREATED
    if v.decided_at <= row.decided_at:
        return Upsert.KEPT
    row.verdict, row.note, row.decided_at, row.origin = v.verdict, v.note, v.decided_at, v.origin
    s.flush()
    return Upsert.REPLACED


def upsert_reject(s: Session, r: Reject) -> Upsert:
    """Store `r`, replacing an existing row for the same alias key only if `r` is strictly newer."""
    require_aware(r.decided_at)
    row = s.scalars(select(AliasReject).filter_by(key=r.alias)).one_or_none()
    if row is None:
        s.add(AliasReject(key=r.alias, decided_at=r.decided_at, origin=r.origin))
        s.flush()
        return Upsert.CREATED
    if r.decided_at <= row.decided_at:
        return Upsert.KEPT
    row.decided_at, row.origin = r.decided_at, r.origin
    s.flush()
    return Upsert.REPLACED


def load_binds(s: Session) -> list[Bind]:
    """Every stored alias bind, sorted in Python by alias key text."""
    rows = s.scalars(select(AliasBind))
    return sorted((Bind(r.key, r.track_key, r.decided_at, r.origin) for r in rows), key=lambda b: b.alias)


def binds_by_alias(s: Session) -> dict[str, str]:
    """alias key text -> track key text, for every stored bind (`do_match_aliases`)."""
    # `.all()`: a Result has `keys()`, so a bare dict(result) would read it as a mapping.
    return dict(s.execute(select(AliasBind.key, AliasBind.track_key)).all())


def upsert_bind(s: Session, b: Bind) -> Upsert:
    """Store `b`, replacing the bind of the same alias key only if `b` is strictly newer."""
    require_aware(b.decided_at)
    row = s.scalars(select(AliasBind).filter_by(key=b.alias)).one_or_none()
    if row is None:
        s.add(AliasBind(key=b.alias, track_key=b.track, decided_at=b.decided_at, origin=b.origin))
        s.flush()
        return Upsert.CREATED
    if b.decided_at <= row.decided_at:
        return Upsert.KEPT
    row.track_key, row.decided_at, row.origin = b.track, b.decided_at, b.origin
    s.flush()
    return Upsert.REPLACED


def _settle_bind_or_reject(s: Session) -> None:
    """Keep the newer of a bind and a reject on one alias key (the reject on a tie); delete the other.

    The edits never leave both (each withdraws the other), but an imported file may carry both.
    """
    both = s.execute(select(AliasBind, AliasReject).join(AliasReject, AliasReject.key == AliasBind.key)).all()
    for bind, reject in both:
        s.delete(bind if bind.decided_at <= reject.decided_at else reject)
    if both:
        s.flush()


def load_file_pairs(s: Session) -> list[FilePair]:
    """Every stored file-pair decision, sorted in Python by (a, b)."""
    rows = s.scalars(select(FilePairDecision))
    return sorted(
        (FilePair(r.hash_a, r.hash_b, r.kind, r.decided_at, r.origin) for r in rows), key=lambda f: (f.a, f.b)
    )


def upsert_file_pair(s: Session, f: FilePair) -> Upsert:
    """Store `f`, replacing an existing row for the same two files only if `f` is strictly newer."""
    require_aware(f.decided_at)
    if not f.a < f.b:  # build with `file_pair()`, as for track pairs
        raise ValueError("a file pair must have a < b")
    row = s.scalars(select(FilePairDecision).filter_by(hash_a=f.a, hash_b=f.b)).one_or_none()
    if row is None:
        s.add(FilePairDecision(hash_a=f.a, hash_b=f.b, kind=f.kind, decided_at=f.decided_at, origin=f.origin))
        s.flush()
        return Upsert.CREATED
    if f.decided_at <= row.decided_at:
        return Upsert.KEPT
    row.kind, row.decided_at, row.origin = f.kind, f.decided_at, f.origin
    s.flush()
    return Upsert.REPLACED


def load_labels(s: Session) -> list[Label]:
    """Every stored version label, sorted by content hash."""
    rows = s.scalars(select(VersionLabel))
    return sorted(
        (Label(r.content_hash, r.label, r.decided_at, r.origin) for r in rows), key=lambda lb: lb.content_hash
    )


def labels_by_hash(s: Session) -> dict[str, str]:
    """content hash -> version label, for every stored label."""
    # `.all()`: a Result has `keys()`, so a bare dict(result) would read it as a mapping.
    return dict(s.execute(select(VersionLabel.content_hash, VersionLabel.label)).all())


def upsert_label(s: Session, lb: Label) -> Upsert:
    """Store `lb`, replacing an existing label on the same file only if `lb` is strictly newer."""
    require_aware(lb.decided_at)
    row = s.scalars(select(VersionLabel).filter_by(content_hash=lb.content_hash)).one_or_none()
    if row is None:
        s.add(
            VersionLabel(
                content_hash=lb.content_hash, label=lb.label, decided_at=lb.decided_at, origin=lb.origin
            )
        )
        s.flush()
        return Upsert.CREATED
    if lb.decided_at <= row.decided_at:
        return Upsert.KEPT
    row.label, row.decided_at, row.origin = lb.label, lb.decided_at, lb.origin
    s.flush()
    return Upsert.REPLACED


def load_mains(s: Session) -> list[MainChoice]:
    """Every stored main file choice, sorted by content hash."""
    rows = s.scalars(select(MainFileChoice))
    choices = (MainChoice(r.content_hash, r.decided_at, r.origin) for r in rows)
    return sorted(choices, key=lambda m: m.content_hash)


def main_choices(s: Session) -> dict[str, datetime]:
    """content hash -> when the owner chose it, for every stored main file choice (`TrackGroup.pick_main`)."""
    # `.all()`: a Result has `keys()`, so a bare dict(result) would read it as a mapping.
    return dict(s.execute(select(MainFileChoice.content_hash, MainFileChoice.decided_at)).all())


def upsert_main(s: Session, m: MainChoice) -> Upsert:
    """Store `m`, replacing an existing choice on the same file only if `m` is strictly newer."""
    require_aware(m.decided_at)
    row = s.scalars(select(MainFileChoice).filter_by(content_hash=m.content_hash)).one_or_none()
    if row is None:
        s.add(MainFileChoice(content_hash=m.content_hash, decided_at=m.decided_at, origin=m.origin))
        s.flush()
        return Upsert.CREATED
    if m.decided_at <= row.decided_at:
        return Upsert.KEPT
    row.decided_at, row.origin = m.decided_at, m.origin
    s.flush()
    return Upsert.REPLACED


def carry_file_decisions(s: Session, moves: dict[str, str]) -> int:
    """Move the version labels, main choices and file pairs on each old content hash to its new one.

    Returns how many moved.

    `moves` maps a re-tagged file's old hash to its new hash (same audio; docs/model.md *File*). A decision
    keeps its time and origin: it is still the owner's, about the same audio. The new row is written by
    the newest-wins upsert, so a decision already on the new hash is never overwritten by an older one. The
    old row is deleted, unless another file still has the old bytes: then it is still that file's decision.
    """
    if not moves:
        return 0
    held = set(s.scalars(select(TrackFile.content_hash).where(TrackFile.content_hash.in_(moves))))
    moved = 0
    for lb in s.scalars(select(VersionLabel).where(VersionLabel.content_hash.in_(moves))).all():
        upsert_label(s, Label(moves[lb.content_hash], lb.label, lb.decided_at, lb.origin))
        moved += 1
        if lb.content_hash not in held:
            s.delete(lb)
    for mc in s.scalars(select(MainFileChoice).where(MainFileChoice.content_hash.in_(moves))).all():
        upsert_main(s, MainChoice(moves[mc.content_hash], mc.decided_at, mc.origin))
        moved += 1
        if mc.content_hash not in held:
            s.delete(mc)
    pairs = select(FilePairDecision).where(
        FilePairDecision.hash_a.in_(moves) | FilePairDecision.hash_b.in_(moves)
    )
    for fp in s.scalars(pairs).all():
        a, b = moves.get(fp.hash_a, fp.hash_a), moves.get(fp.hash_b, fp.hash_b)
        if a != b:  # two files re-tagged into identical bytes are one file: nothing left to pair
            upsert_file_pair(s, file_pair(a, b, fp.kind, fp.decided_at, fp.origin))
            moved += 1
        if not ({fp.hash_a, fp.hash_b} & moves.keys()) <= held:
            s.delete(fp)
    s.flush()
    return moved


def load_follows(s: Session) -> list[Follow]:
    """Every stored playlist follow, sorted by (service, name key)."""
    rows = s.scalars(select(FollowedPlaylist))
    return sorted(
        (Follow(r.service, r.name_key, r.name, r.mode, r.decided_at, r.origin) for r in rows),
        key=lambda f: (f.service, f.name_key),
    )


def upsert_follow(s: Session, f: Follow) -> Upsert:
    """Store `f`, replacing the follow of the same (service, name key) only if `f` is strictly newer."""
    require_aware(f.decided_at)
    row = s.scalars(select(FollowedPlaylist).filter_by(service=f.service, name_key=f.name_key)).one_or_none()
    if row is None:
        s.add(
            FollowedPlaylist(
                service=f.service,
                name_key=f.name_key,
                name=f.name,
                mode=f.mode,
                decided_at=f.decided_at,
                origin=f.origin,
            )
        )
        s.flush()
        return Upsert.CREATED
    if f.decided_at <= row.decided_at:
        return Upsert.KEPT
    row.name, row.mode, row.decided_at, row.origin = f.name, f.mode, f.decided_at, f.origin
    s.flush()
    return Upsert.REPLACED


def load_seen(s: Session) -> list[Seen]:
    """Every stored seen set, sorted by (service, name key), its ids sorted."""
    rows = s.scalars(select(PlaylistSeen))
    return sorted(
        (Seen(r.service, r.name_key, tuple(sorted((p, i) for p, i in r.track_ids))) for r in rows),
        key=lambda sn: (sn.service, sn.name_key),
    )


def merge_seen(s: Session, sn: Seen) -> Upsert:
    """Union `sn` into the stored seen set of its playlist: a seen set only grows, so there is no newer."""
    row = s.scalars(select(PlaylistSeen).filter_by(service=sn.service, name_key=sn.name_key)).one_or_none()
    if row is None:
        s.add(
            PlaylistSeen(
                service=sn.service, name_key=sn.name_key, track_ids=[list(t) for t in sorted(sn.track_ids)]
            )
        )
        s.flush()
        return Upsert.CREATED
    have = {(p, i) for p, i in row.track_ids}
    union = have | set(sn.track_ids)
    if union == have:
        return Upsert.KEPT
    row.track_ids = [list(t) for t in sorted(union)]  # a new list: the JSON column tracks assignment only
    s.flush()
    return Upsert.REPLACED


def load_decisions(s: Session) -> Decisions:
    """Every stored decision, each section sorted as the mirror lists it."""
    return Decisions(
        load_pairs(s),
        load_canons(s),
        load_verdicts(s),
        load_rejects(s),
        load_file_pairs(s),
        load_labels(s),
        load_follows(s),
        load_seen(s),
        load_mains(s),
        load_binds(s),
    )


def export_decisions(s: Session) -> dict[str, object]:
    """The v3 mirror document for every decision table."""
    return dump_v3(load_decisions(s))


def resolve_library(s: Session) -> Resolution:
    """Resolve the stored decisions against the library's live tracks."""
    return resolve(load_pairs(s), load_canons(s), live_keys(s))


def decision_counts(s: Session) -> dict[str, int]:
    """Tally the stored decisions against the library: live pairs by kind, resolver outcomes, canons.

    `same`/`different` count every non-dead pair row of that kind (a superseded one included);
    `dead` is pairs plus canons that name a track no longer in the library.
    """
    res = resolve_library(s)
    live = [p for p in load_pairs(s) if res.outcomes[(p.a, p.b)] is not Outcome.DEAD]
    dead_pairs = sum(o is Outcome.DEAD for o in res.outcomes.values())
    return {
        "same": sum(p.kind == DecisionKind.SAME for p in live),
        "different": sum(p.kind == DecisionKind.DIFFERENT for p in live),
        "canons": len(res.canons),
        "superseded": sum(o is Outcome.SUPERSEDED for o in res.outcomes.values()),
        "dead": dead_pairs + res.dead_canons,
    }


# --- durable-mirror hand-off -----------------------------------------------
# `mirror.py` writes the stashed document after the commit; its module docstring explains the split.
MIRROR_SNAPSHOT_KEY = "dedup_mirror"


def stash_mirror_snapshot(s: Session) -> None:
    """Record the post-flush decision tables (a v3 document) for the after-commit mirror write."""
    s.info[MIRROR_SNAPSHOT_KEY] = export_decisions(s)


@dataclass
class ImportCounts:
    """What an import did, over every kind of decision together."""

    created: int = 0
    replaced: int = 0
    kept: int = 0

    def add(self, outcome: Upsert) -> None:
        """Count one upsert outcome."""
        if outcome is Upsert.CREATED:
            self.created += 1
        elif outcome is Upsert.REPLACED:
            self.replaced += 1
        else:
            self.kept += 1


def _once(keys: list, what: str) -> None:
    """Raise ValueError when `keys` repeats one."""
    if len(set(keys)) != len(keys):
        raise ValueError(f"the decisions list {what} more than once")


def import_decisions(
    s: Session,
    pairs: Iterable[Pair],
    canons: Iterable[Canon],
    verdicts: Iterable[VerdictDecision] = (),
    rejects: Iterable[Reject] = (),
    file_pairs: Iterable[FilePair] = (),
    labels: Iterable[Label] = (),
    follows: Iterable[Follow] = (),
    seen: Iterable[Seen] = (),
    mains: Iterable[MainChoice] = (),
    binds: Iterable[Bind] = (),
) -> ImportCounts:
    """Upsert decisions newest-wins row by row, then stash the mirror snapshot if any row changed.

    A pair (by its ends), a canon (by its track), a verdict (by its target), a reject (by its alias) or a
    file pair (by its hashes) listed twice is a ValueError before anything is written: with equal timestamps
    the upsert would keep whichever came first, so the result would depend on the input's order. A
    `decided_at` later than now (a file from a box whose clock ran fast) is clamped to now, so it can never
    outrank the owner's next edit.
    """
    limit = datetime.now(UTC)
    pairs = [p if p.decided_at <= limit else replace(p, decided_at=limit) for p in pairs]
    canons = [c if c.decided_at <= limit else replace(c, decided_at=limit) for c in canons]
    verdicts = [v if v.decided_at <= limit else replace(v, decided_at=limit) for v in verdicts]
    rejects = [r if r.decided_at <= limit else replace(r, decided_at=limit) for r in rejects]
    file_pairs = [f if f.decided_at <= limit else replace(f, decided_at=limit) for f in file_pairs]
    labels = [lb if lb.decided_at <= limit else replace(lb, decided_at=limit) for lb in labels]
    follows = [f if f.decided_at <= limit else replace(f, decided_at=limit) for f in follows]
    mains = [m if m.decided_at <= limit else replace(m, decided_at=limit) for m in mains]
    binds = [b if b.decided_at <= limit else replace(b, decided_at=limit) for b in binds]
    seen = list(seen)
    _once([b.alias for b in binds], "a bind of one alias")
    _once([m.content_hash for m in mains], "a main file choice for one file")
    _once([(p.a, p.b) for p in pairs], "a pair")
    _once([c.track for c in canons], "a canon choice for one track")
    _once([(v.kind, v.key) for v in verdicts], "a verdict on one track or alias")
    _once([r.alias for r in rejects], "a reject of one alias")
    _once([(f.a, f.b) for f in file_pairs], "a pair of files")
    _once([lb.content_hash for lb in labels], "a version label for one file")
    _once([(f.service, f.name_key) for f in follows], "a follow of one playlist")
    _once([(sn.service, sn.name_key) for sn in seen], "a seen set of one playlist")
    counts = ImportCounts()
    for p in pairs:
        counts.add(upsert_pair(s, p))
    for c in canons:
        counts.add(upsert_canon(s, c))
    for v in verdicts:
        counts.add(upsert_verdict(s, v))
    for r in rejects:
        counts.add(upsert_reject(s, r))
    for b in binds:
        counts.add(upsert_bind(s, b))
    _settle_bind_or_reject(s)
    for f in file_pairs:
        counts.add(upsert_file_pair(s, f))
    for lb in labels:
        counts.add(upsert_label(s, lb))
    for m in mains:
        counts.add(upsert_main(s, m))
    for f in follows:
        counts.add(upsert_follow(s, f))
    for sn in seen:
        counts.add(merge_seen(s, sn))
    if counts.created or counts.replaced:
        # An import that changed no row leaves the mirror alone: rewriting it would at best be a no-op,
        # and at worst (a stray or mistaken import into empty tables) replace the file with an empty one.
        stash_mirror_snapshot(s)
    return counts


def import_legacy(s: Session, data: dict, now: datetime) -> tuple[ImportCounts, Converted]:
    """Import an old version-less group file: of `n` groups, group `i` is decided at `now - (n-1-i)` µs.

    Later file entries are later decisions, and the last is decided at `now`, never after it. Origin IMPORT.

    Each group converts as the migration does (same canon-choice rule), against the live tracks. A pair
    or canon repeated across groups keeps the later group's row (it is the newer decision). Returns the
    import counts and the summed conversion counters, with the collapsed decisions.
    """
    from airdrome.normalize.dedup.legacy import (
        Converted,
        canon_pick,
        convert_group,
        legacy_groups,
        live_tracks,
    )

    require_aware(now)
    groups = legacy_groups(data)
    live = live_tracks(s.connection())
    pick = canon_pick(s.connection(), live)
    total = Converted()
    pairs: dict[tuple[str, str], Pair] = {}
    canons: dict[str, Canon] = {}
    for i, g in enumerate(groups):
        conv = convert_group(
            g,
            live.keys_of_hash,
            pick,
            now - timedelta(microseconds=len(groups) - 1 - i),
            DecisionOrigin.IMPORT,
        )
        pairs.update({(p.a, p.b): p for p in conv.pairs})  # file order: the later group overwrites
        canons.update({c.track: c for c in conv.canons})
        total.dropped += conv.dropped
        total.ambiguous += conv.ambiguous
        total.dangling_canon += conv.dangling_canon
        total.conflicting_canons += conv.conflicting_canons
    total.pairs = sorted(pairs.values(), key=lambda p: (p.a, p.b))
    total.canons = sorted(canons.values(), key=lambda c: c.track)
    return import_decisions(s, total.pairs, total.canons), total
