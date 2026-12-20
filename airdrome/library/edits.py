"""Point edits on the canon graph: "same track" / "different tracks", and manual alias binds and rejects.

A same/different edit stores one pair decision (`origin=mcp`), then replans the library with the CLI
defaults and applies the plan to the tracks the edit can reach (`edit_scope`), so its outcome is exactly
what the next full `dedup` run produces for them: the resolver is the single source of truth. A reject is
an `AliasReject` on the alias's key, a bind an `AliasBind` on it; each withdraws the other. Every decision
write stashes the mirror snapshot. Domain functions
only flush; the caller commits.
"""

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from airdrome.enums import Advisory, BindMethod, DecisionKind, DecisionOrigin
from airdrome.library.dates import refresh_date_added
from airdrome.library.ladder import is_unsure, same_file_pairs
from airdrome.models import (
    ADVISORY_TIER,
    AliasBind,
    AliasReject,
    CanonChoice,
    FilePairDecision,
    MainFileChoice,
    PairDecision,
    Track,
    TrackAlias,
    TrackAliasScrobble,
    TrackFile,
    TrackGroup,
    TrackPlay,
    VersionLabel,
)
from airdrome.normalize.dedup.auto import apply_plan, edit_scope, plan_dedup
from airdrome.normalize.dedup.decisions import (
    Bind,
    Canon,
    Reject,
    alias_key,
    file_pair,
    key_text,
    label,
    main_choice,
    pair,
    track_key,
)
from airdrome.normalize.dedup.grouping import RECOMMENDED_SETS, CanonStrategy, canon_order
from airdrome.normalize.dedup.persistence import recompute_main_files
from airdrome.normalize.dedup.store import (
    edit_time,
    stash_mirror_snapshot,
    upsert_bind,
    upsert_canon,
    upsert_file_pair,
    upsert_label,
    upsert_main,
    upsert_pair,
    upsert_reject,
)
from airdrome.scrobbles.copy_plays import copy_alias_plays


class EditError(ValueError):
    """An edit that cannot be applied: an unknown id or a self-pair."""


def _get(s: Session, track_id: int) -> Track:
    """Load one track or raise `EditError`."""
    t = s.get(Track, track_id)
    if t is None:
        raise EditError(f"unknown track id {track_id}")
    return t


def group_of(s: Session, track_id: int) -> list[Track]:
    """The canon and all its twins, canon first (twins in canon order)."""
    t = _get(s, track_id)
    canon = t.canon or t  # canon_id is terminal: one hop reaches the root
    twins = s.scalars(select(Track).where(Track.canon_id == canon.id).order_by(*canon_order()))
    return [canon, *twins]


def check_pair(s: Session, a_id: int, b_id: int) -> tuple[Track, Track]:
    """Validate an edit's two ids and load their tracks."""
    if a_id == b_id:
        raise EditError(
            f"track {a_id} paired with itself: two files of one track are settled with "
            "set_version_label (different) or mark_same_files (same)"
        )
    return _get(s, a_id), _get(s, b_id)


def _decide(s: Session, a: Track, b: Track, kind: DecisionKind, original: Track | None = None) -> None:
    """Store the owner's decision on (a, b), replan, apply it to the reachable tracks and stash the mirror.

    `original` (with "same") is stored as a canon choice in the same edit, before the replan, so the plan
    already makes it the group's canon.
    """
    x, y = sorted((key_text(track_key(a)), key_text(track_key(b))))
    stored = s.scalar(select(PairDecision.decided_at).filter_by(key_a=x, key_b=y))
    upsert_pair(s, pair(x, y, kind, edit_time(stored), DecisionOrigin.MCP))
    if original is not None:
        _store_canon(s, original)
    _replan(s, {a.id, b.id})


def _store_canon(s: Session, t: Track) -> None:
    """Store a canon choice on `t`'s key, as the newest one."""
    key = key_text(track_key(t))
    stored = s.scalar(select(CanonChoice.decided_at).filter_by(key=key))
    upsert_canon(s, Canon(key, edit_time(stored), DecisionOrigin.MCP))


def _replan(s: Session, seeds: set[int]) -> None:
    """Replan the library, apply the plan to what `seeds` reach, re-pick those mains and stash the mirror."""
    plan = plan_dedup(s, RECOMMENDED_SETS, CanonStrategy.ADDED)
    touched = apply_plan(s, plan, edit_scope(s, plan, seeds))
    # Only the touched groups: a library-wide walk would re-flag unrelated groups.
    recompute_main_files(s, touched)
    stash_mirror_snapshot(s)


def choose_canon(s: Session, track_id: int) -> Track:
    """Make `track_id` the canon (main version) of its group; returns the group's canon after the replan.

    Stored as a `CanonChoice` on the track's key, the newest one, so it beats every older choice in its
    group (model, *Canon choice*) and survives `dedup` and a rebuilt DB. The group's main file is
    re-picked from the new canon's core. A track in no group is stored the same way: the choice applies
    once one forms.
    """
    t = _get(s, track_id)
    _store_canon(s, t)
    _replan(s, {t.id})
    return t.canon or t


def track_advisory(t: Track) -> Advisory | None:
    """A track's explicit/clean marking: its best file's (`file_rank`); None when unmarked or file-less."""
    return TrackGroup.select_main_file(t.files).advisory if t.files else None


def suggest_original(a: Track, b: Track) -> Track | None:
    """The track to suggest as the original of a "same" pair: the higher advisory tier, when the two differ.

    Only between two tracks that both have files (a file-less track has no marking to compare). The
    explicit one wins over unmarked and clean, unmarked over clean (model, *Main file*).
    """
    if not (a.files and b.files):
        return None
    tier_a, tier_b = (ADVISORY_TIER[track_advisory(t)] for t in (a, b))
    if tier_a == tier_b:
        return None
    return a if tier_a > tier_b else b


def mark_same(s: Session, a_id: int, b_id: int, original_id: int | None = None) -> Track:
    """Record that `a_id` and `b_id` are the same track, with `original_id` (one of them) as the original.

    The original is stored as a canon choice with the pair. Without one the group's canon is whatever the
    plan gives; the caller shows `suggest_original` to the owner rather than picking it silently. Returns
    the canon of the group `a_id` ends in.
    """
    a, b = check_pair(s, a_id, b_id)
    if original_id is not None and original_id not in (a_id, b_id):
        raise EditError(f"the original must be track {a_id} or {b_id}, got {original_id}")
    original = None if original_id is None else (a if original_id == a_id else b)
    _decide(s, a, b, DecisionKind.SAME, original)
    return a.canon or a


def mark_different(s: Session, a_id: int, b_id: int) -> None:
    """Record that `a_id` and `b_id` are different tracks; the resolution decides who leaves which group."""
    a, b = check_pair(s, a_id, b_id)
    _decide(s, a, b, DecisionKind.DIFFERENT)


def mark_same_files(s: Session, a_id: int, b_id: int) -> list[TrackFile]:
    """Record that files `a_id` and `b_id` of one group are the same recording; returns both files.

    Stored as a `FilePairDecision` "same" on their content hashes, so it outlives a rebuilt DB. An unsure
    file's flag is re-read from the evidence with the new decision in it (`is_unsure`), and the
    group's main file is re-picked: the better of the two may now become main.
    """
    if a_id == b_id:
        raise EditError(f"file {a_id} paired with itself")
    files = [s.get(TrackFile, i) for i in (a_id, b_id)]
    for i, f in zip((a_id, b_id), files, strict=True):
        if f is None:
            raise EditError(f"unknown file id {i}")
        if not f.content_hash:
            raise EditError(f"file {i} has no content hash: run `maint enrich` first")
        if f.track is None:
            raise EditError(f"file {i} is bound to no track: run `land` first")
    fa, fb = files[0], files[1]
    assert fa is not None and fb is not None and fa.track is not None and fb.track is not None
    root = fa.track.canon or fa.track
    if (fb.track.canon or fb.track) is not root:
        raise EditError(f"files {a_id} and {b_id} are in different groups: use mark_same_track")
    x, y = sorted((fa.content_hash or "", fb.content_hash or ""))
    if x == y:
        raise EditError(f"files {a_id} and {b_id} have identical bytes: they are already the same")
    stored = s.scalar(select(FilePairDecision.decided_at).filter_by(hash_a=x, hash_b=y))
    upsert_file_pair(s, file_pair(x, y, DecisionKind.SAME, edit_time(stored), DecisionOrigin.MCP))
    same = same_file_pairs(s)
    for f in (fa, fb):
        # Only ever cleared here: re-reading a sure file (the original) against the group's other sure
        # files could flag it — when one of them was never comparable (no fingerprint) — and hand the
        # main to that file on the owner's "same".
        f.unsure = f.unsure and is_unsure(f, same)
    s.flush()
    recompute_main_files(s, [root.id])
    stash_mirror_snapshot(s)
    return [fa, fb]


def _bound_file(s: Session, file_id: int) -> TrackFile:
    """Load a file that has a content hash and a track, or raise `EditError` saying what to run first."""
    tf = s.get(TrackFile, file_id)
    if tf is None:
        raise EditError(f"unknown file id {file_id}")
    if not tf.content_hash:
        raise EditError(f"file {file_id} has no content hash: run `maint enrich` first")
    if tf.track is None:
        raise EditError(f"file {file_id} is bound to no track: run `land` first")
    return tf


def _group_root(tf: TrackFile) -> Track:
    """The canon of the group `tf` (a bound file) is in."""
    assert tf.track is not None
    return tf.track.canon or tf.track


def _drop_main_choices(s: Session, root: Track, keep: str | None = None) -> None:
    """Delete the main file choices on every file of `root`'s group, except on the hash `keep`."""
    hashes = {f.content_hash for m in TrackGroup.of(root).members for f in m.files if f.content_hash}
    hashes.discard(keep)
    if hashes:
        s.execute(delete(MainFileChoice).where(MainFileChoice.content_hash.in_(hashes)))


def choose_main_file(s: Session, file_id: int) -> TrackFile:
    """Make file `file_id` the one its group plays (model, *Main file choice*); returns the file.

    Stored as a `MainFileChoice` on its content hash, the newest one, so it outlives a rebuilt DB and beats
    `file_rank`, the core and the unsure flag while the file is in the group. The choices on the group's
    other files are dropped (one choice per group). The group's main is re-picked at once; `organize` then
    puts the file in Library/ and the old main in Copies/.
    """
    tf = _bound_file(s, file_id)
    root = _group_root(tf)
    assert tf.content_hash is not None
    _drop_main_choices(s, root, keep=tf.content_hash)
    stored = s.scalar(select(MainFileChoice.decided_at).filter_by(content_hash=tf.content_hash))
    upsert_main(s, main_choice(tf.content_hash, edit_time(stored), DecisionOrigin.MCP))
    s.flush()
    recompute_main_files(s, [root.id])
    stash_mirror_snapshot(s)
    return tf


def clear_main_choice(s: Session, file_id: int) -> TrackFile:
    """Drop every main file choice in the group of file `file_id`: its best copy plays again. Returns it."""
    tf = _bound_file(s, file_id)
    root = _group_root(tf)
    _drop_main_choices(s, root)
    s.flush()
    recompute_main_files(s, [root.id])
    stash_mirror_snapshot(s)
    return tf


def set_version_label(s: Session, file_id: int, text: str | None) -> TrackFile:
    """Label file `file_id` a different version, moving it to its own track; None moves it back.

    The one narrow re-bind: the label is stored on the file's content hash (`VersionLabel`, mirrored),
    and every bound file with those bytes moves to the track named by the **file's own tags** and that
    version — exactly the track `land` binds a labeled file to (`ladder._tags_key`), so a rebuilt DB lands
    the same split — got or created, carrying the old track's year, duration, numbers and date added.
    "Different" pair decisions keep it apart from the unversioned track of those tags and from the track
    it left, so `dedup` never groups them back. `None` drops the label and moves the files to the
    unversioned track of their tags (where a file bound by path or fingerprint before comes back by its
    tags). The moved files' unsure flag is re-read where they land, the stayers' only ever cleared, and
    both groups re-pick their main file. Refuses a file with no content hash (nothing to name it by), with
    no title (no track comes from its tags) or bound to no track.
    """
    tf = s.get(TrackFile, file_id)
    if tf is None:
        raise EditError(f"unknown file id {file_id}")
    if not tf.content_hash:
        raise EditError(f"file {file_id} has no content hash: run `maint enrich` first")
    if not (tf.title and tf.title.strip()):
        raise EditError(f"file {file_id} has no title tag: tag it, then `maint enrich` + `land`")
    if tf.track is None:
        raise EditError(f"file {file_id} is bound to no track: run `land` first")
    version = (text or "").strip()
    if text is not None and not version:
        raise EditError("a version label is a non-empty text; pass none to remove the label")
    old = tf.track
    stored = s.scalar(select(VersionLabel.decided_at).filter_by(content_hash=tf.content_hash))
    if version:
        upsert_label(s, label(tf.content_hash, version, edit_time(stored), DecisionOrigin.MCP))
    else:
        s.execute(delete(VersionLabel).where(VersionLabel.content_hash == tf.content_hash))

    names = {"title": tf.title, "artist": tf.artist, "album": tf.album, "album_artist": tf.album_artist}
    defaults = {
        f: getattr(old, f) for f in ("year", "duration", "track_n", "disc_n", "compilation", "date_added")
    }
    target, _created = Track.get_or_create(s, defaults=defaults, **names, version=version)
    if target is not old:
        same = same_file_pairs(s)
        movers = [f for f in old.files if f.content_hash == tf.content_hash]
        for f in movers:
            f.track = target
            f.is_main = False
            f.bind_method, f.bind_confidence = BindMethod.TAGS_EXACT, 1.0  # how `land` would bind it now
        s.flush()
        s.expire(old, ["files"])
        for f in movers:
            f.unsure = is_unsure(f, same)
        for f in old.files:
            # A copy left behind next to nothing it was unsure about must not keep a stale flag.
            f.unsure = f.unsure and is_unsure(f, same)
    if version:
        # Apart from the unversioned track of these tags (even before it exists) and from the track left.
        mine = key_text(track_key(target))
        others = {key_text((*names.values(), "")), key_text(track_key(old))} - {mine}
        for other in sorted(others):
            x, y = sorted((mine, other))
            at = s.scalar(select(PairDecision.decided_at).filter_by(key_a=x, key_b=y))
            upsert_pair(s, pair(x, y, DecisionKind.DIFFERENT, edit_time(at), DecisionOrigin.MCP))
    s.flush()
    recompute_main_files(s, list({(t.canon or t).id for t in (old, target)}))
    stash_mirror_snapshot(s)
    return tf


def get_aliases(s: Session, alias_ids: list[int]) -> list[TrackAlias]:
    """Load every alias in `alias_ids`, or raise `EditError` naming the unknown ids."""
    found = {a.id: a for a in s.scalars(select(TrackAlias).where(TrackAlias.id.in_(alias_ids)))}
    missing = sorted(set(alias_ids) - found.keys())
    if missing:
        raise EditError(f"unknown alias id(s) {missing}")
    return [found[i] for i in dict.fromkeys(alias_ids)]


def _alias_keys(aliases: list[TrackAlias]) -> list[str]:
    """The distinct key texts of `aliases`, in order."""
    return list(dict.fromkeys(key_text(alias_key(a)) for a in aliases))


def bind_aliases(s: Session, alias_ids: list[int], track_id: int) -> Track:
    """Bind aliases to the canon of `track_id` by hand and sync their plays; returns that canon.

    The bind is stored as an `AliasBind` on each alias key, naming the canon by its natural key, so
    matching re-applies it on a rebuilt database; binding a rejected alias withdraws its reject.
    """
    track = _get(s, track_id)
    canon = track.canon or track  # canon_id is terminal: one hop reaches the root
    aliases = get_aliases(s, alias_ids)
    keys = _alias_keys(aliases)
    s.execute(delete(AliasReject).where(AliasReject.key.in_(keys)))
    target = key_text(track_key(canon))
    for key in keys:
        stored = s.scalar(select(AliasBind.decided_at).filter_by(key=key))
        upsert_bind(s, Bind(key, target, edit_time(stored), DecisionOrigin.MCP))
    stash_mirror_snapshot(s)
    for alias in aliases:
        alias.track = canon
        alias.match_method = BindMethod.MANUAL
        alias.match_confidence = 1.0
    s.flush()
    for alias in aliases:
        # Upserts by scrobble id, so plays already on the alias's old track are re-pointed, not duplicated.
        copy_alias_plays(s, alias)
    s.flush()
    refresh_date_added(s, [canon.id])  # a newly bound play may be the earliest evidence of the track
    return canon


def reject_aliases(s: Session, alias_ids: list[int]) -> None:
    """Unbind aliases, drop their plays and store an `AliasReject` on each key, so matching skips them.

    Rejecting a bound alias withdraws its `AliasBind`.
    """
    aliases = get_aliases(s, alias_ids)
    s.execute(delete(AliasBind).where(AliasBind.key.in_(_alias_keys(aliases))))
    for key in _alias_keys(aliases):
        stored = s.scalar(select(AliasReject.decided_at).filter_by(key=key))
        upsert_reject(s, Reject(key, edit_time(stored), DecisionOrigin.MCP))
    for alias in aliases:
        # Not `alias.track = None`: `Track.aliases` is delete-orphan, so detaching would delete the alias.
        alias.track_id = None
        # Unmatched, like any unbound alias: the reject is the `AliasReject` row, not this column.
        alias.match_method = None
        alias.match_confidence = None
    s.flush()
    for alias in aliases:
        s.expire(alias, ["track"])  # the loaded relationship still names the old track
    scrobble_ids = select(TrackAliasScrobble.id).where(
        TrackAliasScrobble.alias_id.in_([a.id for a in aliases])
    )
    s.execute(delete(TrackPlay).where(TrackPlay.source_scrobble_id.in_(scrobble_ids)))
    s.flush()
    stash_mirror_snapshot(s)
