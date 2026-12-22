"""The owner's review list: every pair airdrome is unsure about, computed on each call (no queue table).

Two kinds of row, both answered by the owner's "same" / "different":

- **file** — an `unsure` file (docs/model.md, *Folder import*) beside the file of its group it would
  have to replace (`ladder.peer_files`, best first). Answered by `mark_same_files` (one track, the unsure
  flag clears) or, for two tracks, `mark_same_track` / `mark_different_tracks`.
- **tracks** — two tracks whose audio matches but whose lengths do not (`recording.scan_recordings`'
  review groups: a cut, radio or extended version). Answered by `mark_same_track` / `mark_different_tracks`.

A pair drops out as soon as a decision covers it: a pair decision on the two tracks, a file-pair decision
on the two files, the owner's main file choice on either file. Every side carries its `advisory`
(explicit / clean / unmarked), so the owner can name the canon when he marks two tracks the same.
"""

from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from airdrome.library.fingerprint import similarity
from airdrome.library.ladder import peer_files, same_file_pairs
from airdrome.library.sameness import compare
from airdrome.models import PairDecision, Track, TrackFile, TrackGroup
from airdrome.normalize.dedup.decisions import key_text, track_key
from airdrome.normalize.dedup.recording import representative, scan_recordings
from airdrome.normalize.dedup.store import main_choices
from airdrome.wanted.paging import Key, window


@dataclass(frozen=True)
class _Row:
    """One review row and its unique sort key (kind, then the two ids)."""

    key: Key
    data: dict


def _advisory(tf: TrackFile | None) -> str:
    """A file's explicit/clean marking as the review list names it."""
    return tf.advisory.value if tf is not None and tf.advisory is not None else "unmarked"


def _file(tf: TrackFile) -> dict:
    """One side of a file row."""
    return {
        "file_id": tf.id,
        "track_id": tf.track_id,
        "path": str(tf.library_path or tf.source_path),
        "duration": tf.fp_duration or tf.duration,
        "bitrate": tf.bitrate,
        "codec": tf.codec,
        "advisory": _advisory(tf),
        "unsure": tf.unsure,
        "is_main": tf.is_main,
    }


def _track(t: Track) -> dict:
    """One side of a tracks row: the track and its best file."""
    best = TrackGroup.select_main_file(t.files) if t.files else None
    return {
        "track_id": t.id,
        "title": t.title,
        "artist": t.artist,
        "album": t.album,
        "duration": t.duration,
        "advisory": _advisory(best),
        "file": _file(best) if best is not None else None,
    }


def _file_rows(s: Session) -> list[_Row]:
    """Each unsure file paired with the best file of its group it is not yet decided about."""
    same = same_file_pairs(s)
    chosen = main_choices(s)
    rows = []
    stmt = (
        select(TrackFile)
        .where(TrackFile.unsure, TrackFile.track_id.is_not(None), ~TrackFile.removed)
        .options(selectinload(TrackFile.track))
        .order_by(TrackFile.id)
    )
    for tf in s.scalars(stmt):
        peers = [
            f
            for f in peer_files(tf)
            if not f.removed
            and not (
                tf.content_hash and f.content_hash and frozenset((tf.content_hash, f.content_hash)) in same
            )
        ]
        if not peers:
            continue
        other = TrackGroup.select_main_file(peers)
        if tf.content_hash in chosen or other.content_hash in chosen:
            # The owner said which file plays (model, *Main file choice*): nothing left to ask.
            continue
        result = compare(tf, other)
        rows.append(
            _Row(
                (0, tf.id, other.id),
                {
                    "kind": "file",
                    "reason": result.reason.value if result.reason else None,
                    "score": round(result.score, 3) if result.score is not None else None,
                    "unsure": _file(tf),
                    "other": _file(other),
                },
            )
        )
    return rows


def _track_rows(s: Session) -> list[_Row]:
    """The length-gap track pairs of the recording scan, each group as its first track against the rest."""
    decided = {(p.key_a, p.key_b) for p in s.scalars(select(PairDecision))}
    rows = []
    for group in scan_recordings(s).review:
        first, *rest = group
        for other in rest:
            ends = tuple(sorted((key_text(track_key(first)), key_text(track_key(other)))))
            if ends in decided or any(t.files and all(f.removed for f in t.files) for t in (first, other)):
                continue
            a, b = sorted((first, other), key=lambda t: t.id)
            fa, fb = representative(a), representative(b)
            score = similarity(fa.fingerprint or [], fb.fingerprint or []) if fa and fb else None
            rows.append(
                _Row(
                    (1, a.id, b.id),
                    {
                        "kind": "tracks",
                        "reason": "duration_gap",
                        "score": round(score, 3) if score is not None else None,
                        "a": _track(a),
                        "b": _track(b),
                    },
                )
            )
    return rows


def review_pairs(s: Session, cursor: str | None = None, limit: int = 50) -> dict:
    """The review list, paged: file rows first, then track rows, each by ids."""
    rows = sorted(_file_rows(s) + _track_rows(s), key=lambda r: r.key)
    w = window("review_pairs", rows, lambda r: r.key, cursor, limit)
    return {"rows": [r.data for r in w.items], "total": w.total, "next_cursor": w.next_cursor}
