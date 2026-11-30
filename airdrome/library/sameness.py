"""One answer to "are these two copies surely the same recording?" (docs/model.md, *Importing a folder*).

Used by every place that decides whether a copy may be skipped or may replace a file: import's collapse
of repeats and its verdict, `land`'s bind step, and the owner's review list. Two copies are **surely the
same** when their bytes are identical, or when their fingerprints match (`FP_MATCH`) with durations at
most `FP_MAX_DURATION_GAP` apart and nothing says otherwise: two different recording ids, or a different
explicit/clean marking (unmarked is a marking of its own). Anything short of that is *unsure*, and the
reason says why. Matching tags alone never make two copies the same.
"""

from dataclasses import dataclass
from enum import StrEnum
from typing import Protocol

from airdrome.enums import Advisory
from airdrome.library.fingerprint import FP_MATCH, similarity


# A fingerprint match is "the same" only within this duration gap (calibration: identity-ladder.md);
# a wider gap is a cut, radio or extended version.
FP_MAX_DURATION_GAP = 2.0


class Copy(Protocol):
    """What sameness reads from a copy: a `TrackFile`, or a scan's transient draft of one."""

    content_hash: str | None
    fingerprint: list[int] | None
    fp_duration: float | None
    recording_mbid: str | None
    advisory: Advisory | None


class Reason(StrEnum):
    """Why two copies are not surely the same (the review list shows it)."""

    NO_FINGERPRINT = "no_fingerprint"  # one side has no fingerprint: only tags or an id tie them
    TAGS_ONLY = "tags_only"  # both are fingerprinted, and the audio does not match
    DURATION_GAP = "duration_gap"  # the audio matches, the lengths do not
    RECORDING_ID = "recording_id"  # the audio matches, the recording ids differ
    ADVISORY = "advisory"  # the audio matches, the explicit/clean marking differs


@dataclass(frozen=True)
class Sameness:
    """The verdict on two copies: surely the same, or why not; `score` is the fingerprint similarity."""

    same: bool
    reason: Reason | None = None
    score: float | None = None

    def __bool__(self) -> bool:
        """Truthy exactly when the copies are surely the same."""
        return self.same


def compare(a: Copy, b: Copy) -> Sameness:
    """Whether `a` and `b` are surely the same recording, and if not, the first reason why not.

    Identical bytes win outright. Otherwise the audio decides: fingerprint score, then the duration gap,
    then the counter-evidence (recording ids, advisory), in that order of report.
    """
    if a.content_hash and a.content_hash == b.content_hash:
        return Sameness(True)
    if not (a.fingerprint and b.fingerprint and a.fp_duration is not None and b.fp_duration is not None):
        return Sameness(False, Reason.NO_FINGERPRINT)
    score = similarity(a.fingerprint, b.fingerprint)
    if score < FP_MATCH:
        return Sameness(False, Reason.TAGS_ONLY, score)
    if abs(a.fp_duration - b.fp_duration) > FP_MAX_DURATION_GAP:
        return Sameness(False, Reason.DURATION_GAP, score)
    if a.recording_mbid and b.recording_mbid and a.recording_mbid != b.recording_mbid:
        return Sameness(False, Reason.RECORDING_ID, score)
    if a.advisory != b.advisory:
        return Sameness(False, Reason.ADVISORY, score)
    return Sameness(True, None, score)


def same_audio(a: Copy, b: Copy) -> bool:
    """Whether `a` and `b` hold the same audio: identical bytes, or matching fingerprints within the gap.

    Tags and ids do not count: it compares one file before and after a re-tag, which changes them.
    """
    verdict = compare(a, b)
    return verdict.same or verdict.reason in (Reason.RECORDING_ID, Reason.ADVISORY)


def surely_same(a: Copy, b: Copy) -> bool:
    """Whether `a` and `b` are surely the same recording (`compare`, as a bool)."""
    return compare(a, b).same
