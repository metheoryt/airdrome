"""Wanted / skip verdicts on tracks and aliases, resolved onto canon groups.

A verdict names its target by key, never by row id, so it outlives a rebuilt DB (`decisions.json`): a track
verdict is stored on the key of the group's canon, an alias verdict on the alias's key. Reading joins the
keys back to live rows and folds every verdict in a group (member tracks, plus aliases bound to any member)
into one, where `SKIP` beats `WANTED`; a key naming no live row is dead and simply matches nothing. A track
verdict keyed on a canon that later became a twin still counts, through the fold over members.

Every write stashes the mirror snapshot. Domain functions only flush; the caller commits.
"""

import json

import sqlalchemy as sa
from sqlalchemy import ColumnElement, delete, select
from sqlalchemy.orm import Session

from airdrome.enums import DecisionOrigin, Verdict, VerdictTarget
from airdrome.library.edits import get_aliases, group_of
from airdrome.models import Track, TrackAlias, WantedVerdict
from airdrome.normalize.dedup.decisions import (
    VerdictDecision,
    alias_key,
    key_text,
    mbid_key,
    parse_mbid,
    track_key,
)
from airdrome.normalize.dedup.store import (
    alias_key_json,
    edit_time,
    key_json,
    stash_mirror_snapshot,
    track_key_json,
    upsert_verdict,
)


def _on_tracks(track_ids: list[int]) -> ColumnElement[bool]:
    """Verdict rows naming one of `track_ids` by key."""
    keys = select(track_key_json()).where(Track.id.in_(track_ids))
    return (WantedVerdict.kind == VerdictTarget.TRACK) & key_json(WantedVerdict.key).in_(keys)


def _on_aliases(where: ColumnElement[bool]) -> ColumnElement[bool]:
    """Verdict rows naming by key an alias that matches `where`."""
    keys = select(alias_key_json()).where(where)
    return (WantedVerdict.kind == VerdictTarget.ALIAS) & key_json(WantedVerdict.key).in_(keys)


def _delete_group_verdicts(s: Session, member_ids: list[int], keep_track_id: int | None = None) -> int:
    """Delete verdicts on member tracks and on aliases bound to them, sparing one track; returns count."""
    on_tracks = _on_tracks([i for i in member_ids if i != keep_track_id])
    on_aliases = _on_aliases(TrackAlias.track_id.in_(member_ids))
    return s.execute(delete(WantedVerdict).where(on_tracks | on_aliases)).rowcount


def _set(s: Session, kind: VerdictTarget, key: str, verdict: Verdict, note: str | None) -> None:
    """Upsert the owner's verdict on one key, as the newest decision on it."""
    stored = s.scalar(select(WantedVerdict.decided_at).filter_by(kind=kind, key=key))
    upsert_verdict(s, VerdictDecision(kind, key, verdict, note, edit_time(stored), DecisionOrigin.MCP))


def set_track_verdict(s: Session, track_id: int, verdict: Verdict, note: str | None = None) -> Track:
    """Record a verdict for the whole group of `track_id`, on its canon's key; returns the canon.

    An explicit decision about the group supersedes older verdicts on its members and bound aliases.
    """
    group = group_of(s, track_id)
    canon = group[0]
    _delete_group_verdicts(s, [t.id for t in group], keep_track_id=canon.id)
    _set(s, VerdictTarget.TRACK, key_text(track_key(canon)), verdict, note)
    stash_mirror_snapshot(s)
    return canon


def set_alias_verdict(
    s: Session, alias_ids: list[int], verdict: Verdict, note: str | None = None
) -> list[TrackAlias]:
    """Record a verdict on each alias's key; returns the aliases.

    Two aliases can share a key (the alias constraint lets NULLs repeat); they share one verdict row.
    """
    aliases = get_aliases(s, alias_ids)
    for key in dict.fromkeys(key_text(alias_key(a)) for a in aliases):
        _set(s, VerdictTarget.ALIAS, key, verdict, note)
    stash_mirror_snapshot(s)
    return aliases


def clear_verdict(s: Session, *, track_id: int | None = None, alias_ids: list[int] | None = None) -> int:
    """Delete a group's verdicts (tracks, bound aliases) and/or given aliases' verdicts; returns count."""
    deleted = 0
    if track_id is not None:
        ids = [t.id for t in group_of(s, track_id)]  # raises EditError for an unknown id
        deleted += _delete_group_verdicts(s, ids)
    if alias_ids:
        found = [a.id for a in get_aliases(s, alias_ids)]  # raises EditError for an unknown id
        deleted += s.execute(delete(WantedVerdict).where(_on_aliases(TrackAlias.id.in_(found)))).rowcount
    s.flush()
    stash_mirror_snapshot(s)
    return deleted


def set_gap_verdict(
    s: Session, kind: VerdictTarget, mbid: str, verdict: Verdict, note: str | None = None
) -> str:
    """Record a verdict on a gap (#56): a missing recording, a release or a release group, by MusicBrainz id.

    Returns the id as stored (lower-cased). ValueError on a non-gap kind or a malformed id.
    """
    if not kind.musicbrainz:
        raise ValueError(f"{kind.value} is not a gap target")
    key = mbid_key(mbid)
    _set(s, kind, key, verdict, note)
    stash_mirror_snapshot(s)
    return parse_mbid(mbid)


def clear_gap_verdict(s: Session, kind: VerdictTarget, mbid: str) -> int:
    """Delete the verdict on one gap target; returns how many rows went (0 or 1)."""
    if not kind.musicbrainz:
        raise ValueError(f"{kind.value} is not a gap target")
    deleted = s.execute(
        delete(WantedVerdict).where(WantedVerdict.kind == kind, WantedVerdict.key == mbid_key(mbid))
    ).rowcount
    s.flush()
    stash_mirror_snapshot(s)
    return deleted


def gap_verdicts(s: Session, kind: VerdictTarget) -> dict[str, Verdict]:
    """MusicBrainz id to the owner's verdict, for every verdict of one gap kind."""
    rows = s.execute(select(WantedVerdict.key, WantedVerdict.verdict).where(WantedVerdict.kind == kind))
    return {json.loads(key): verdict for key, verdict in rows}


def _fold(rows: list[tuple[int, Verdict]]) -> dict[int, Verdict]:
    """Fold `(key, verdict)` pairs into one verdict per key, `SKIP` winning."""
    out: dict[int, Verdict] = {}
    for key, verdict in rows:
        if verdict == Verdict.SKIP or key not in out:
            out[key] = verdict
    return out


def group_verdicts(s: Session) -> dict[int, Verdict]:
    """Canon root id to effective verdict, over track verdicts and verdicts of bound aliases."""
    root = sa.func.coalesce(Track.canon_id, Track.id)
    by_track = (
        select(root, WantedVerdict.verdict)
        .join(Track, track_key_json() == key_json(WantedVerdict.key))
        .where(WantedVerdict.kind == VerdictTarget.TRACK)
    )
    # Join through `Track`, not `alias.track_id` alone: a merge can leave it on a twin.
    by_alias = (
        select(root, WantedVerdict.verdict)
        .join(TrackAlias, alias_key_json() == key_json(WantedVerdict.key))
        .join(Track, Track.id == TrackAlias.track_id)
        .where(WantedVerdict.kind == VerdictTarget.ALIAS)
    )
    rows = s.execute(by_track.union_all(by_alias)).all()
    return _fold([(r[0], r[1]) for r in rows])


def alias_verdicts(s: Session) -> dict[int, Verdict]:
    """Alias id to verdict, for aliases not bound to any track."""
    rows = s.execute(
        select(TrackAlias.id, WantedVerdict.verdict)
        .join(TrackAlias, alias_key_json() == key_json(WantedVerdict.key))
        .where(WantedVerdict.kind == VerdictTarget.ALIAS, TrackAlias.track_id.is_(None))
    ).all()
    return {r[0]: r[1] for r in rows}
