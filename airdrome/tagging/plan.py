"""Tagging proposals for one artist: which edition and track each of the artist's files belongs to (#66).

docs/model.md *Tagging workspace*. Read-only, offline once `tag fetch` has kept the editions on disk.

The artist's files are picked by their tags (artist or album artist naming the artist, or the album
artist ids carrying its MusicBrainz id), wherever they sit. One greedy matcher then repeatedly takes the
edition that explains most of the files still left, by title and track length, until no edition explains
any. Edition choice, orphans (a later round lands a bonus track on the expanded edition), duplicates (two
files on one track) and strays in other folders all fall out of that loop. A run of neighbouring files in
one folder whose length differences against the edition sum back to zero is a wrong cut: it is explained
too, flagged for a lossless re-cut at the edition's lengths (`recut.py`).

Among equally matching editions the original wins (owner, 2026-12-15): official first, then the medium
the files came from (a CD for a rip, digital media for an iTunes purchase), then the earliest date. The
editions that lost only on that tie-break are listed as alternatives, and a tie that survives it is
marked ambiguous: the owner picks.
"""

import math
import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from difflib import SequenceMatcher
from functools import lru_cache
from pathlib import Path

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from airdrome.cloud.musicbrainz.api import MusicBrainz, NotCachedError, Release, ReleaseGroup, ReleaseTrack
from airdrome.models import TrackFile
from airdrome.normalize.norm import normalize_name
from airdrome.wanted.gaps import resolve_artist


LEN_TOL = 3.0  # seconds: a file explains a track when their lengths are this close
EQUAL_SPREAD = 1.0  # seconds: editions whose worst length gap is within this match equally well
RECUT_CLOSE = 1.0  # seconds: a wrong-cut run closes when its running length difference is back within this
TITLE_MIN = 0.8  # title similarity (difflib ratio of the title keys) for a file to be tried on a track
# The release group kinds a plan reads by default: what an artist's own files come from. Groups the files'
# tags name are read whatever their kind. Live, compilation, remix... are asked for with `types`.
DEFAULT_TYPES = frozenset({"album", "ep", "single"})
_UNOFFICIAL = frozenset({"Bootleg", "Pseudo-Release"})  # never proposed: not an edition anyone owns
_DIGITAL = "Digital Media"
_CD = "CD"


def title_key(title: str | None) -> str:
    """A title for comparison: lowercased, bracketed parts and featured artists dropped, letters only."""
    t = (title or "").casefold()
    t = re.sub(r"\(.*?\)|\[.*?\]|\s(feat|ft)\.?\s.*$", "", t)
    key = re.sub(r"[\W_]+", "", t)
    return key or re.sub(r"[\W_]+", "", (title or "").casefold())


@lru_cache(maxsize=200_000)
def _similar(a: str, b: str) -> bool:
    """Whether two title keys name the same song (exact, or close enough in spelling)."""
    return a == b or (bool(a) and bool(b) and SequenceMatcher(None, a, b).ratio() >= TITLE_MIN)


@dataclass(frozen=True)
class ArtistFile:
    """One of the artist's files as the plan reads it: the source path and the evidence to match on."""

    id: int
    path: Path
    title: str
    duration: float | None
    recording_mbid: str | None
    release_mbid: str | None
    release_group_mbid: str | None
    codec: str | None

    @property
    def key(self) -> str:
        """The file's title key: its title tag, else its file name without a leading track number."""
        return title_key(self.title or re.sub(r"^[\d\s.\-_]+", "", self.path.stem))


def _names(field_norm: str, artist_norm: str) -> bool:
    """Whether a normalized credit names the artist in whole words ("x & coldplay", not "coldplayers")."""
    words, want = re.findall(r"\w+", field_norm), re.findall(r"\w+", artist_norm)
    n = len(want)
    return n > 0 and any(words[i : i + n] == want for i in range(len(words) - n + 1))


def artist_files(s: Session, name: str, artist_mbid: str | None) -> tuple[list[ArtistFile], list[Path]]:
    """The artist's files with a source on disk, and the sources gone (read from the library copy only).

    A file whose source is gone is not tagged here: adopt replaces a source, and there is none.
    """
    norm = normalize_name(name)
    conds = [TrackFile.artist_norm.contains(norm), TrackFile.album_artist_norm.contains(norm)]
    if artist_mbid:
        conds.append(TrackFile.album_artist_mbids.contains(artist_mbid))
    files: list[ArtistFile] = []
    gone: list[Path] = []
    for tf in s.scalars(select(TrackFile).where(or_(*conds)).order_by(TrackFile.id)):
        by_id = bool(artist_mbid and tf.album_artist_mbids and artist_mbid in tf.album_artist_mbids)
        if not (by_id or _names(tf.artist_norm, norm) or _names(tf.album_artist_norm, norm)):
            continue
        if not tf.source_path.is_file():
            gone.append(tf.source_path)
            continue
        files.append(
            ArtistFile(
                tf.id,
                tf.source_path,
                tf.title or "",
                tf.duration,
                tf.recording_mbid,
                tf.release_mbid,
                tf.release_group_mbid,
                tf.codec,
            )
        )
    return files, gone


def _selected(g: ReleaseGroup, types: frozenset[str]) -> bool:
    """Whether a release group of the artist is read: its primary type is asked for and it is plain.

    "all" reads every group; a type named in `types` that is a secondary type (live, compilation...) reads
    the groups carrying it.
    """
    if "all" in types:
        return True
    kinds = {k.casefold() for k in g.secondary_types}
    primary = (g.primary_type or "other").casefold()
    return bool(kinds & types) if kinds else primary in types


@dataclass
class Editions:
    """The editions a plan matches against, and the release groups whose editions are not kept yet."""

    releases: list[Release] = field(default_factory=list)
    uncached: list[str] = field(default_factory=list)
    groups: int = 0


def editions(
    mb: MusicBrainz,
    artist_mbid: str,
    files: Iterable[ArtistFile],
    types: frozenset[str] = DEFAULT_TYPES,
    progress: Callable[[str], None] | None = None,
) -> Editions:
    """Every edition of the artist's release groups of `types`, plus the groups the files are tagged from.

    Online this is `tag fetch` (it fills the cache); offline a group not kept yet is listed as uncached.
    Raises `NotCachedError` offline when the artist's list of release groups itself was never fetched.
    """
    groups = mb.release_groups(artist_mbid)
    wanted = [g.mbid for g in groups if _selected(g, frozenset(t.casefold() for t in types))]
    wanted += sorted({f.release_group_mbid for f in files if f.release_group_mbid} - set(wanted))
    out = Editions(groups=len(wanted))
    for gid in wanted:
        if progress:
            progress(gid)
        try:
            out.releases.extend(r for r in mb.release_group_releases(gid) if r.status not in _UNOFFICIAL)
        except NotCachedError:
            out.uncached.append(gid)
    return out


# -- matching ----------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class _Hit:
    """One file explained by one track of an edition; `recut` numbers the wrong-cut run it is in."""

    file: ArtistFile
    index: int
    track: ReleaseTrack
    diff: float | None  # edition length minus file length, seconds
    recut: int | None = None


class _Indexed:
    """An edition with its tracks indexed by title key and recording id, for quick candidate lookups."""

    def __init__(self, release: Release) -> None:
        """Index `release`'s tracklist."""
        self.release = release
        self.by_key: dict[str, list[int]] = {}
        self.by_rec: dict[str, list[int]] = {}
        for i, t in enumerate(release.tracks):
            self.by_key.setdefault(title_key(t.title), []).append(i)
            self.by_rec.setdefault(t.recording_mbid.lower(), []).append(i)


def _best_track(ed: _Indexed, f: ArtistFile, keys: set[str]) -> tuple[int, float | None] | None:
    """The track of `ed` that `f` most likely is: its recording, else a similar title; closest length."""
    rec = (f.recording_mbid or "").lower()
    by_rec = ed.by_rec.get(rec, []) if rec else []
    candidates = [(False, i) for i in by_rec] + [
        (True, i) for k in keys if k in ed.by_key for i in ed.by_key[k] if i not in by_rec
    ]
    best: tuple[tuple[bool, float], int, float | None] | None = None
    for title_only, i in candidates:
        length = ed.release.tracks[i].length
        diff = length - f.duration if length is not None and f.duration is not None else None
        rank = (title_only, abs(diff) if diff is not None else math.inf)
        if best is None or rank < best[0]:
            best = (rank, i, diff)
    return None if best is None else (best[1], best[2])


def _explain(ed: _Indexed, files: Iterable[ArtistFile], keys: dict[int, set[str]]) -> list[_Hit]:
    """The files `ed` explains: a track of close length, or a place in a wrong-cut run of one folder."""
    matched: dict[ArtistFile, tuple[int, float | None]] = {}
    for f in files:
        best = _best_track(ed, f, keys[f.id])
        if best is not None:
            matched[f] = best
    hits = {
        f: _Hit(f, i, ed.release.tracks[i], d)
        for f, (i, d) in matched.items()
        if d is not None and abs(d) <= LEN_TOL
    }
    # Wrong cuts: walk each folder in file-name order (the rip's track order); a run opens on a file whose
    # length is off, goes on while the files sit on consecutive tracks in the same container, and closes
    # when the running difference is back near zero — the run as a whole is the edition's tracks, cut at
    # the wrong places. A run that never closes explains nothing.
    run_no = 0
    by_folder: dict[Path, list[ArtistFile]] = {}
    for f in sorted(matched, key=lambda f: f.path):
        by_folder.setdefault(f.path.parent, []).append(f)
    for folder_files in by_folder.values():
        run: list[ArtistFile] = []
        cum = 0.0
        prev: tuple[int, str] | None = None
        for f in folder_files:
            i, d = matched[f]
            here = (i, f.path.suffix.casefold())
            follows = prev is not None and here == (prev[0] + 1, prev[1])
            prev = here if d is not None else None
            if d is None:
                run, cum = [], 0.0
                continue
            if run and not follows:
                run, cum = [], 0.0
            if not run and abs(d) <= RECUT_CLOSE:
                continue  # a well-cut file opens no run
            run.append(f)
            cum += d
            if len(run) >= 2 and abs(cum) <= RECUT_CLOSE:
                run_no += 1
                for g in run:
                    gi, gd = matched[g]
                    hits[g] = _Hit(g, gi, ed.release.tracks[gi], gd, run_no)
                run, cum = [], 0.0
    return list(hits.values())


def _preferred_format(hits: list[_Hit]) -> str:
    """The medium the files came from: digital media when most are AAC (an iTunes purchase), else a CD."""
    aac = sum(h.file.codec == "aac" for h in hits)
    return _DIGITAL if aac * 2 > len(hits) else _CD


def _rank(ed: Release, hits: list[_Hit]) -> tuple:
    """Sort key, best first: most files explained, then length fit, then the original (owner, 2026-12-15).

    The fit counts only beyond `EQUAL_SPREAD`: editions whose worst gap is within it match equally well,
    and the tie goes to the official edition on the files' medium with the earliest date.
    """
    spread = max((abs(h.diff) for h in hits if h.recut is None and h.diff is not None), default=0.0)
    fit = 0 if spread <= EQUAL_SPREAD else math.ceil(spread)
    official = ed.status in (None, "Official")
    medium = _preferred_format(hits) in ed.formats
    return (-len(hits), fit, not official, not medium, ed.date or "9999", ed.mbid)


@dataclass(frozen=True)
class PlanEntry:
    """One file proposed onto one track of an edition."""

    file_id: int
    path: str
    title: str
    duration: float | None
    disc: int
    position: int
    track_title: str
    length: float | None
    track_mbid: str
    recording_mbid: str
    diff: float | None  # edition length minus file length, seconds
    recut: int | None  # the wrong-cut run (numbered within the edition) this file is re-cut in
    tagged: bool  # the file is already tagged from this edition with this track's recording


@dataclass(frozen=True)
class PlanRelease:
    """One proposed edition with the files it explains, in tracklist order."""

    release_mbid: str
    release_group_mbid: str | None
    title: str
    date: str
    country: str
    formats: list[str]
    status: str | None
    disambiguation: str
    tracks: int
    entries: list[PlanEntry]
    alternatives: list[str]  # editions that matched as well and lost only on the original tie-break
    ambiguous: bool  # an alternative is equal on the tie-break too: the owner picks

    @property
    def tagged(self) -> bool:
        """Every file is already tagged as proposed: nothing to stage."""
        return all(e.tagged for e in self.entries)

    @property
    def recuts(self) -> int:
        """How many files are re-cut."""
        return sum(e.recut is not None for e in self.entries)


@dataclass
class Plan:
    """The proposals for one artist: editions with their files, and what no edition explains."""

    artist: str
    artist_mbid: str
    files: int
    releases: list[PlanRelease]
    unmatched: list[str]
    source_gone: list[str]
    uncached: list[str]  # release groups whose editions `tag fetch` has not kept yet
    groups: int


def _entry(h: _Hit, release_mbid: str) -> PlanEntry:
    """A hit on edition `release_mbid` as a plan entry."""
    f, t = h.file, h.track
    return PlanEntry(
        file_id=f.id,
        path=str(f.path),
        title=f.title,
        duration=f.duration,
        disc=t.disc,
        position=t.position,
        track_title=t.title,
        length=t.length,
        track_mbid=t.track_mbid,
        recording_mbid=t.recording_mbid,
        diff=None if h.diff is None else round(h.diff, 2),
        recut=h.recut,
        tagged=h.recut is None
        and (f.release_mbid or "").lower() == release_mbid.lower()
        and (f.recording_mbid or "").lower() == t.recording_mbid.lower(),
    )


def match(files: list[ArtistFile], releases: list[Release]) -> tuple[list[PlanRelease], list[ArtistFile]]:
    """The greedy matcher: take the best edition for the files left, until none explains any; and the rest."""
    indexed = [_Indexed(r) for r in releases]
    all_keys = {k for ed in indexed for k in ed.by_key}
    # Similar title keys per file, computed once: the editions share a few hundred titles at most.
    keys = {f.id: {k for k in all_keys if _similar(f.key, k)} for f in files}
    remaining = list(files)
    chosen: list[PlanRelease] = []
    while remaining:
        scored = []
        for ed in indexed:
            hits = _explain(ed, remaining, keys)
            if hits:
                scored.append((_rank(ed.release, hits), ed.release, hits))
        if not scored:
            break
        scored.sort(key=lambda x: x[0])
        rank, best, hits = scored[0]
        same_fit = [r for k, r, _ in scored[1:] if k[:2] == rank[:2]]
        same_all = [r for k, r, _ in scored[1:] if k[:5] == rank[:5]]
        hits.sort(key=lambda h: (h.index, str(h.file.path)))
        chosen.append(
            PlanRelease(
                release_mbid=best.mbid,
                release_group_mbid=best.release_group_mbid,
                title=best.title,
                date=best.date,
                country=best.country,
                formats=list(best.formats),
                status=best.status,
                disambiguation=best.disambiguation,
                tracks=len(best.tracks),
                entries=[_entry(h, best.mbid) for h in hits],
                alternatives=[r.mbid for r in same_fit[:5]],
                ambiguous=bool(same_all),
            )
        )
        taken = {h.file.id for h in hits}
        remaining = [f for f in remaining if f.id not in taken]
    return chosen, remaining


def _workspace_name(name: str) -> str:
    """The artist's workspace folder name: the name with path separators and dots at the start removed."""
    return re.sub(r"[/\\\0]", "_", name).strip().lstrip(".") or "artist"


def make_plan(
    s: Session,
    mb: MusicBrainz,
    artist: str,
    types: frozenset[str] = DEFAULT_TYPES,
    progress: Callable[[str], None] | None = None,
) -> Plan:
    """The plan for `artist` (a name or a MusicBrainz id) from the library and the editions `mb` serves.

    With an online client this also fetches (and keeps) every edition it reads: `tag fetch`. Raises
    `ArtistNotFoundError` for an artist it cannot resolve and `NotCachedError` (offline) when the artist's
    release groups were never fetched.
    """
    mbid, known = resolve_artist(s, mb, artist)
    name = known or mb.artist_name(mbid)
    files, gone = artist_files(s, name, mbid)
    eds = editions(mb, mbid, files, types, progress)
    releases, left = match(files, eds.releases)
    return Plan(
        artist=name,
        artist_mbid=mbid,
        files=len(files),
        releases=releases,
        unmatched=[str(f.path) for f in left],
        source_gone=[str(p) for p in gone],
        uncached=eds.uncached,
        groups=eds.groups,
    )


def workspace_name(plan: Plan) -> str:
    """The folder of the plan's artist under the tagging directory."""
    return _workspace_name(plan.artist)
