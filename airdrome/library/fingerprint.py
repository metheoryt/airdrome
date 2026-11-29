"""Chromaprint fingerprints: an `fpcalc` wrapper, a similarity score and an inverted index."""

import json
import struct
import subprocess
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path


# "Same recording" threshold, calibrated on the live library 2026-10-17 (identity-ladder.md,
# *Calibration*): vocal vs instrumental versions matched at up to 0.884, while no same-recording
# pair scored between 0.685 and 0.890. Above ~0.9 versions sharing their first two minutes
# (clean/explicit, demos, some instrumentals) overlap true matches; only the id veto and the
# duration gate separate those.
FP_MATCH: float = 0.89
_MASK = 0xFFFFFFFF
_MIN_OVERLAP = 20
# fpcalc decodes 120 s of audio in well under a second; a hang (a stuck network mount, a pathological
# file) must cost one counted failure, not the whole run.
FPCALC_TIMEOUT = 60.0
# fpcalc 1.6 exits 3 on an audio decode error *after* printing the fingerprint of what it did decode
# (31 files of the live library); such output is kept when it is usable.
_FPCALC_DECODE_ERROR = 3


class FingerprintError(RuntimeError):
    """Raised when `fpcalc` is missing, fails, or prints something unparseable."""


@dataclass(frozen=True)
class Fingerprint:
    """A raw chromaprint (signed int32 items) and the audio duration in seconds."""

    raw: list[int]
    duration: float


def _usable(data: dict, *, raw: bool) -> bool:
    """Whether a decode-error run's fingerprint is worth keeping: enough raw items, or a non-empty string."""
    fp = data.get("fingerprint")
    if raw:
        return isinstance(fp, list) and len(fp) >= _MIN_OVERLAP
    return isinstance(fp, str) and bool(fp)


def run_fpcalc(path: Path, *, raw: bool) -> dict:
    """Run `fpcalc -json` over the first 120 s of `path` (`-raw` items or the compressed string).

    Every failure is a `FingerprintError`: a missing binary, a timeout, a non-zero exit or output that
    is not a JSON object. Exit 3 (a decode error) is accepted when the printed fingerprint is usable.
    Output is decoded with `errors="replace"`, so a stray non-UTF-8 byte cannot raise mid-run.
    """
    args = ["fpcalc", *(["-raw"] if raw else []), "-json", "-length", "120", str(path)]
    try:
        proc = subprocess.run(
            args,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
            timeout=FPCALC_TIMEOUT,
        )
    except subprocess.TimeoutExpired as exc:
        raise FingerprintError(f"fpcalc timed out on {path}") from exc
    except OSError as exc:
        raise FingerprintError(f"cannot run fpcalc: {exc}") from exc
    if proc.returncode not in (0, _FPCALC_DECODE_ERROR):
        raise FingerprintError(f"fpcalc failed on {path}: {proc.stderr.strip()}")
    try:
        data = json.loads(proc.stdout)
    except ValueError as exc:
        raise FingerprintError(f"unparseable fpcalc output for {path}") from exc
    if not isinstance(data, dict):
        raise FingerprintError(f"unparseable fpcalc output for {path}")
    if proc.returncode != 0 and not _usable(data, raw=raw):
        raise FingerprintError(f"fpcalc failed on {path}: {proc.stderr.strip()}")
    return data


def compute(path: Path) -> Fingerprint:
    """Fingerprint the first 120 s of `path` with `fpcalc`; items are stored as signed int32."""
    data = run_fpcalc(path, raw=True)
    try:
        # fpcalc prints unsigned 32-bit values; Postgres ARRAY(Integer) is signed, so convert here.
        raw = [v - 2**32 if v >= 2**31 else v for v in data["fingerprint"]]
        return Fingerprint(raw=raw, duration=float(data["duration"]))
    except (ValueError, KeyError, TypeError) as exc:
        raise FingerprintError(f"unparseable fpcalc output for {path}") from exc


@dataclass(frozen=True, slots=True)
class _Packed:
    """A fingerprint as one integer: item i's unsigned 32-bit pattern in bits [32i, 32i + 32)."""

    bits: int
    n: int


def _pack(fp: list[int]) -> _Packed:
    """Pack `fp`; signed and unsigned forms of an item pack alike (masked)."""
    return _Packed(int.from_bytes(struct.pack(f"<{len(fp)}I", *(v & _MASK for v in fp)), "little"), len(fp))


def _similarity_packed(a: _Packed, b: _Packed, max_offset: int = 80) -> float:
    """`similarity` on packed fingerprints.

    Why packed: comparing two slices item by item in Python (`(x ^ y).bit_count()` per item, ~900 items,
    161 offsets) made one pair cost tens of milliseconds, and the recording scan compares thousands of
    pairs on every dedup replan (an MCP edit took minutes on the live library). On one big integer a
    slice is a shift and a mask, and XOR + `bit_count` run in C over the whole slice at once. The bit
    count is the same integer as the per-item sum, so the score is identical.
    """
    best = 0.0
    for off in range(-max_offset, max_offset + 1):
        # off > 0 shifts b left relative to a: compare a[off:] with b[:].
        if off >= 0:
            n, x, y = min(a.n - off, b.n), a.bits >> (32 * off), b.bits
        else:
            n, x, y = min(a.n, b.n + off), a.bits, b.bits >> (32 * -off)
        if n < _MIN_OVERLAP:
            continue
        diff = ((x ^ y) & ((1 << (32 * n)) - 1)).bit_count()
        best = max(best, 1 - diff / (32 * n))
    return best


def similarity(a: list[int], b: list[int], max_offset: int = 80) -> float:
    """Best bit-agreement over relative offsets in [-max_offset, max_offset]; 0.0 if overlap < 20."""
    return _similarity_packed(_pack(a), _pack(b), max_offset)


class FingerprintIndex:
    """Inverted index on coarse fingerprint items, so lookups avoid pairwise comparison."""

    def __init__(self) -> None:
        """Start empty."""
        # A bucket's first key, and the keys after it. Nearly every coarse item of the live library is in
        # one fingerprint only (5.9M items, ~6.4k fingerprints): a collection per bucket cost seconds and
        # gigabytes per scan, a flat int per bucket does not. A key is added once and `_coarse` is
        # distinct, so no bucket holds a key twice.
        self._first: dict[int, int] = {}
        self._more: dict[int, list[int]] = defaultdict(list)
        self._fps: dict[int, _Packed] = {}  # packed once here, not once per candidate pair

    @staticmethod
    def _coarse(fp: list[int]) -> set[int]:
        """Drop the low 4 bits (the noisiest) of each item; mask so signed items bucket as unsigned."""
        return {(v & _MASK) >> 4 for v in fp}

    def add(self, key: int, fp: list[int]) -> None:
        """Index `fp` under `key`, a key not in the index yet."""
        if key in self._fps:
            raise ValueError(f"fingerprint key {key} is already indexed")
        self._fps[key] = _pack(fp)
        first, more = self._first, self._more
        for b in self._coarse(fp):
            if first.setdefault(b, key) != key:
                more[b].append(key)

    def matches_itself(
        self, fp: list[int], threshold: float = FP_MATCH, min_shared: int = 10
    ) -> float | None:
        """What `matches` would score an indexed `fp` against its own key, or None when it would not list it.

        Without scoring it: a fingerprint is its own candidate when it has `min_shared` distinct coarse
        items, and at offset 0 nothing differs, so it scores 1.0 (the most any offset can) once it is long
        enough to be compared at all. Two tracks carrying the same fingerprint match exactly this way.
        """
        if len(self._coarse(fp)) < min_shared or len(fp) < _MIN_OVERLAP:
            return None
        return 1.0 if threshold <= 1.0 else None

    def candidates(self, fp: list[int], min_shared: int = 10) -> list[int]:
        """Keys sharing at least `min_shared` distinct coarse items with `fp`."""
        counts: dict[int, int] = defaultdict(int)
        first, more = self._first, self._more
        for b in self._coarse(fp):
            key = first.get(b)
            if key is None:
                continue
            counts[key] += 1
            for other in more.get(b, ()):
                counts[other] += 1
        return [k for k, c in counts.items() if c >= min_shared]

    def matches(
        self, fp: list[int], threshold: float = FP_MATCH, above: int | None = None, key: int | None = None
    ) -> list[tuple[int, float]]:
        """Candidates scored by `similarity`, those at or above `threshold`, best first.

        `above` scores only keys greater than it: a caller pairing every indexed key with every other once
        skips the pairs it already has, and the key itself (nearly every candidate list's only member).
        `key` is `fp`'s own key when it is indexed: its packed form is reused instead of packing it again.
        """
        packed = self._fps[key] if key is not None else _pack(fp)
        keys = [k for k in self.candidates(fp) if above is None or k > above]
        scored = [(k, _similarity_packed(packed, self._fps[k])) for k in keys]
        return sorted((m for m in scored if m[1] >= threshold), key=lambda m: m[1], reverse=True)
