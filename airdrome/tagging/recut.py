"""Lossless re-cut of files cut at the wrong track boundaries (#66, docs/model.md *Tagging workspace*).

The run's files are joined in track order and split again at the edition's track lengths, both by stream
copy (`ffmpeg -c copy`): no sample is re-encoded, so nothing is lost but the cut points move (to a frame
boundary, ~26 ms for MP3). Each new file keeps the whole tag block of the file it replaces (copied with
mutagen: ffmpeg's own metadata mapping drops cover art, UFID and the explicit marking); the last one
takes the rest of the joined audio. The result is checked against the lengths before anyone sees it.

MP3 only, where the method was calibrated (Limp Bizkit, 2026-12-15): a stream-copy join of AAC files
keeps every later file's encoder priming at the seams. Other containers are staged uncut.
"""

import subprocess
import tempfile
from collections.abc import Callable
from pathlib import Path

from mutagen import File
from mutagen.id3 import ID3, ID3NoHeaderError

from airdrome.tagging.plan import RECUT_CLOSE


type Run = Callable[..., subprocess.CompletedProcess]


class RecutError(RuntimeError):
    """ffmpeg failed, or the new files do not have the edition's lengths."""


def duration(path: Path) -> float:
    """The audio length of `path` in seconds, as mutagen reads it."""
    audio = File(path)
    if audio is None:
        raise RecutError(f"cannot read the re-cut file {path.name}")
    return float(audio.info.length)


def _ffmpeg(args: list[str], run: Run) -> None:
    """Run ffmpeg quietly; a failure is a `RecutError` carrying its message."""
    res = run(["ffmpeg", "-v", "error", "-y", *args], capture_output=True, text=True)
    if res.returncode != 0:
        raise RecutError(f"ffmpeg failed: {res.stderr.strip()[-300:]}")


def _copy_id3(src: Path, out: Path) -> None:
    """Write `src`'s whole ID3 tag (cover art, ids, advisory included) onto `out`; none is none."""
    try:
        tags = ID3(src)
    except ID3NoHeaderError:
        return
    tags.save(out)


def recut(sources: list[Path], lengths: list[float], outputs: list[Path], run: Run = subprocess.run) -> None:
    """Join `sources` and split the audio into `outputs` at `lengths` (seconds); the last takes the rest.

    The sources are only read. Each output gets the tag block of the source at its place. Raises
    `RecutError` for anything but MP3, when ffmpeg fails, or when an output is more than `RECUT_CLOSE` off
    its length (the last one: off the rest).
    """
    if not (len(sources) == len(lengths) == len(outputs) >= 2):
        raise RecutError("a re-cut needs two or more files, one length and one output each")
    if any(p.suffix.casefold() != ".mp3" for p in [*sources, *outputs]):
        raise RecutError("re-cuts are built for MP3 only")
    with tempfile.TemporaryDirectory(prefix="airdrome-recut-") as tmp:
        listing = Path(tmp) / "list.txt"
        # The concat demuxer's list: one quoted path per line, a single quote written as '\''.
        listing.write_text("".join("file '{}'\n".format(str(p).replace("'", "'\\''")) for p in sources))
        joined = Path(tmp) / f"joined{sources[0].suffix}"
        _ffmpeg(
            ["-f", "concat", "-safe", "0", "-i", str(listing), "-map", "0:a", "-c", "copy", str(joined)], run
        )
        total = duration(joined)
        pos = 0.0
        for i, (src, out) in enumerate(zip(sources, outputs, strict=True)):
            last = i == len(sources) - 1
            span = [] if last else ["-t", f"{lengths[i]:.3f}"]
            _ffmpeg(
                [
                    *("-ss", f"{pos:.3f}", *span, "-i", str(joined)),
                    *("-map", "0:a", "-map_metadata", "-1", "-c", "copy", str(out)),
                ],
                run,
            )
            _copy_id3(src, out)
            want = total - pos if last else lengths[i]
            got = duration(out)
            if abs(got - want) > RECUT_CLOSE:
                raise RecutError(f"{out.name} came out {got:.1f} s, expected {want:.1f} s")
            pos += lengths[i]
