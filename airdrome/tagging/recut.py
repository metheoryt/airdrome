"""Lossless re-cut of files cut at the wrong track boundaries (#66, docs/model.md *Tagging workspace*).

The run's files are joined in track order and split again at the edition's track lengths, both by stream
copy (`ffmpeg -c copy`): no sample is re-encoded, so nothing is lost but the cut points move (to a frame
boundary, ~26 ms for MP3). Each new file keeps the tags of the file it replaces; the last one takes the
rest of the joined audio. The result is checked against the lengths before anyone sees it.
"""

import subprocess
import tempfile
from collections.abc import Callable
from pathlib import Path

from mutagen import File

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


def recut(sources: list[Path], lengths: list[float], outputs: list[Path], run: Run = subprocess.run) -> None:
    """Join `sources` and split the audio into `outputs` at `lengths` (seconds); the last takes the rest.

    The sources are only read. Each output gets the tags of the source at its place. Raises `RecutError`
    when ffmpeg fails or an output is more than `RECUT_CLOSE` off its length (the last one: off the rest).
    """
    if not (len(sources) == len(lengths) == len(outputs) >= 2):
        raise RecutError("a re-cut needs two or more files, one length and one output each")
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
                    *("-ss", f"{pos:.3f}", *span, "-i", str(joined), "-i", str(src)),
                    *("-map", "0:a", "-map_metadata", "1", "-c", "copy", str(out)),
                ],
                run,
            )
            want = total - pos if last else lengths[i]
            got = duration(out)
            if abs(got - want) > RECUT_CLOSE:
                raise RecutError(f"{out.name} came out {got:.1f} s, expected {want:.1f} s")
            pos += lengths[i]
