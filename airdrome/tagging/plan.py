"""Tagging proposals for one artist: which edition and track each of the artist's files belongs to (#66).

docs/model.md *Tagging workspace*. Read-only, offline once `tag fetch` has kept the editions on disk.

The artist's files are picked by their tags (artist or album artist naming the artist, or the album
artist ids carrying its MusicBrainz id), wherever they sit. One greedy matcher then repeatedly takes the
edition that explains most of the files still left, by title and track length, until no edition explains
any. Edition choice, orphans (a later round lands a bonus track on the expanded edition), duplicates (two
files on one track) and strays in other folders all fall out of that loop. A run of neighbouring files in
one folder whose length differences against the edition sum back to zero is a wrong cut: it is explained
too, flagged for a lossless re-cut at the edition's lengths (`recut.py`).

A file marked explicit is never put on a clean track, nor a clean one on an explicit track (#110): the two
share titles and lengths, and adopt would write the other recording's id into the file.

An edition MusicBrainz lists without track lengths has only titles and recording ids to go by, so it gets
the files no known length explains (#112, `_explain_untimed`), and the plan shows their lengths as unknown.

That matcher is for files with no edition in their tags. An edition the files are already tagged from is
judged first (`judge`, #69): compared, over its files, with the other editions of its release group, and
kept unless one of them clearly fits better; then both are shown and the owner picks.

Among equally matching editions the original wins (owner, 2026-12-15): official first, then the medium
the files came from (a CD for a rip, digital media for an iTunes purchase), then the earliest date. The
editions that lost only on that tie-break are listed as alternatives, and a tie that survives it is
marked ambiguous: the owner picks.
"""

import math
import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field, replace
from difflib import SequenceMatcher
from enum import StrEnum
from functools import lru_cache
from pathlib import Path

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from airdrome.cloud.musicbrainz.api import (
    MusicBrainz,
    NotCachedError,
    NotFoundError,
    Release,
    ReleaseGroup,
    ReleaseTrack,
)
from airdrome.enums import Advisory
from airdrome.models import TrackFile
from airdrome.normalize.norm import normalize_name
from airdrome.wanted.gaps import resolve_artist


LEN_TOL = 3.0  # seconds: a file explains a track when their lengths are this close
EQUAL_SPREAD = 1.0  # seconds: editions whose mean length gap is within this match equally well
RECUT_CLOSE = 1.0  # seconds: a wrong-cut run closes when its running length difference is back within this
# Another edition fits clearly closer than the tagged one when the tagged one is further off than OWN_GAP on
# average and the other is closer by at least CLOSER_BY (owner, 2026-12-16; calibrated on the library, #69).
OWN_GAP = 1.0  # seconds
CLOSER_BY = 0.5  # seconds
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
    advisory: Advisory | None = None
    album: str | None = None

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
    for tf in s.scalars(select(TrackFile).where(or_(*conds), ~TrackFile.removed).order_by(TrackFile.id)):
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
                tf.advisory,
                tf.album,
            )
        )
    return files, gone


def _fetch_type(g: ReleaseGroup) -> str:
    """A `--type` that reads the group (see `_selected`)."""
    return (g.secondary_types[0] if g.secondary_types else g.primary_type or "other").casefold()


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


@dataclass(frozen=True)
class Tagged:
    """One edition files are already tagged from, with the official editions of its release group."""

    own: Release
    rivals: list[Release]
    files: list[ArtistFile]


@dataclass
class Editions:
    """The editions a plan matches against, and what MusicBrainz data is not kept yet."""

    releases: list[Release] = field(default_factory=list)
    uncached: list[str] = field(default_factory=list)
    groups: int = 0
    tagged: list[Tagged] = field(default_factory=list)
    # Files tagged from an edition that cannot be read (not fetched yet, or gone from MusicBrainz), by its id.
    uncompared: dict[str, list[ArtistFile]] = field(default_factory=dict)
    artist_groups: list[ReleaseGroup] = field(default_factory=list)  # all of the artist's, read or not
    read: set[str] = field(default_factory=set)  # the release groups whose editions were read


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
    kinds = {g.mbid: g for g in groups}
    wanted = [g.mbid for g in groups if _selected(g, frozenset(t.casefold() for t in types))]
    wanted += sorted({f.release_group_mbid for f in files if f.release_group_mbid} - set(wanted))
    out = Editions()
    kept: dict[str, list[Release]] = {}

    def read(gid: str) -> list[Release]:
        """Every edition of a release group, whatever its status (none when the group is not kept)."""
        if gid not in kept:
            if progress:
                progress(gid)
            try:
                g = kinds.get(gid)
                kept[gid] = [
                    # A browse item names no kind: the artist's list of groups does (none for a group only
                    # the files' tags name).
                    replace(r, primary_type=g.primary_type, secondary_types=g.secondary_types) if g else r
                    for r in mb.release_group_releases(gid)
                ]
            except NotCachedError:
                out.uncached.append(gid)
                kept[gid] = []
        return kept[gid]

    for gid in wanted:
        read(gid)
    out.tagged, out.uncompared = tagged_editions(mb, files, read)
    out.groups = len(kept)
    out.artist_groups = groups
    out.read = set(kept) - set(out.uncached)
    out.releases = [r for rs in kept.values() for r in rs if r.status not in _UNOFFICIAL]
    return out


def tagged_editions(
    mb: MusicBrainz, files: Iterable[ArtistFile], read: Callable[[str], list[Release]]
) -> tuple[list[Tagged], dict[str, list[ArtistFile]]]:
    """The editions `files` are tagged from, each with its files; and the files whose edition is unreadable.

    `read` gives every edition of a release group. A release id its group does not list (MusicBrainz merged
    it into another, or the tags carry no group id) is looked up by itself: the answer carries the id it now
    has and its group.
    """
    by_id: dict[str, list[ArtistFile]] = {}
    for f in files:
        if f.release_mbid:
            by_id.setdefault(f.release_mbid.lower(), []).append(f)
    found: dict[str, Tagged] = {}
    unreadable: dict[str, list[ArtistFile]] = {}
    for rid, tagged_files in by_id.items():
        gid = next((f.release_group_mbid for f in tagged_files if f.release_group_mbid), None)
        group = read(gid) if gid else []
        own = next((r for r in group if r.mbid == rid), None)
        if own is None:
            try:
                looked_up = mb.release(rid)
            except NotCachedError, NotFoundError:
                unreadable[rid] = tagged_files
                continue
            group = read(looked_up.release_group_mbid) if looked_up.release_group_mbid else []
            if not group:  # nothing to compare with yet
                unreadable[rid] = tagged_files
                continue
            own = next((r for r in group if r.mbid == looked_up.mbid), looked_up)
        if own.mbid in found:  # two ids of one edition, one merged into the other
            found[own.mbid].files.extend(tagged_files)
            continue
        rivals = [r for r in group if r.mbid != own.mbid and r.status not in _UNOFFICIAL]
        found[own.mbid] = Tagged(own, rivals, list(tagged_files))
    return list(found.values()), unreadable


# -- matching ----------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class _Hit:
    """One file explained by one track of an edition; `recut` numbers the wrong-cut run it is in."""

    file: ArtistFile
    index: int
    track: ReleaseTrack
    diff: float | None  # edition length minus file length, seconds
    recut: int | None = None
    own: bool = False  # the file is already tagged from this edition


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


def _title_keys(indexed: Iterable[_Indexed], files: Iterable[ArtistFile]) -> dict[int, set[str]]:
    """Per file id, the editions' title keys that name its song (computed once: editions share titles)."""
    all_keys = {k for ed in indexed for k in ed.by_key}
    return {f.id: {k for k in all_keys if _similar(f.key, k)} for f in files}


def _contradicts(f: ArtistFile, t: ReleaseTrack) -> bool:
    """Whether one of the two is marked explicit and the other clean (no mark contradicts nothing)."""
    return f.advisory is not None and t.advisory is not None and f.advisory != t.advisory


def _best_track(ed: _Indexed, f: ArtistFile, keys: set[str]) -> tuple[int, float | None] | None:
    """The track of `ed` that `f` most likely is: its recording, else a similar title; closest length.

    Never a track whose advisory contradicts the file's, not even on its recording id.
    """
    rec = (f.recording_mbid or "").lower()
    by_rec = ed.by_rec.get(rec, []) if rec else []
    candidates = [(False, i) for i in by_rec] + [
        (True, i) for k in keys if k in ed.by_key for i in ed.by_key[k] if i not in by_rec
    ]
    best: tuple[tuple[bool, float], int, float | None] | None = None
    for title_only, i in candidates:
        if _contradicts(f, ed.release.tracks[i]):
            continue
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


def _same_recording(h: _Hit) -> bool:
    """Whether the file carries its track's recording id."""
    mine = h.file.recording_mbid
    return bool(mine) and mine.lower() == h.track.recording_mbid.lower()


def _explain_untimed(ed: _Indexed, files: Iterable[ArtistFile], keys: dict[int, set[str]]) -> list[_Hit]:
    """The files of one folder that `ed` explains on tracks MusicBrainz lists without a length (#112).

    With no length to compare, a file needs its track's recording id, or company: at least two tracks of the
    edition named by the folder's files. A title alone names songs of many albums ("Intro"). File order is
    not asked for: folders are named and numbered too loosely (measured: 2 of 5 whole albums out of order).
    A track whose length is known never counts here, however far off it is.
    """
    hits = []
    for f in files:
        best = _best_track(ed, f, keys[f.id])
        if best is not None and ed.release.tracks[best[0]].length is None:
            hits.append(_Hit(f, best[0], ed.release.tracks[best[0]], None))
    if len({h.index for h in hits}) >= 2:
        return hits
    return [h for h in hits if _same_recording(h)]


def _preferred_format(hits: list[_Hit]) -> str:
    """The medium the files came from: digital media when most are AAC (an iTunes purchase), else a CD."""
    aac = sum(h.file.codec == "aac" for h in hits)
    return _DIGITAL if aac * 2 > len(hits) else _CD


def _date_key(date: str) -> str:
    """A release date for sorting: a partial date ("2000", "2000-07") after every full date it covers.

    Plain text order would put "2000" before "2000-07-10", so a re-issue known only by its year would beat
    the original release dated to the day (measured: a Mexican *Parachutes* over the UK one).
    """
    if not date:
        return "9999-99-99"
    parts = date.split("-")
    return "-".join(parts + ["99"] * (3 - len(parts)))


# How many leading fields of `_rank` two editions must share to "match as well" (count, fit) and to be
# a tie the original rule cannot break (up to the date).
_FIT_FIELDS, _TIE_FIELDS = 2, 9
_HOME, _UNSAID = 2, 3  # where `_rank` puts the distance and the marks a track leaves unsaid
_KIND_ORDER = {"album": 0, "ep": 1, "single": 2}  # any other kind (or unknown) after these


def _rank(ed: Release, hits: list[_Hit], distance: int = 0) -> tuple:
    """Sort key, best first: most files explained, then length fit, then the original (owner, 2026-12-15).

    The fit is the mean length gap of the well-cut files, counted only beyond `EQUAL_SPREAD`: editions
    within it match equally well. The mean, not the worst gap: one track listed a few seconds off (a
    hidden track, a typo) made a re-issue beat the original on the worst gap (measured on *Parachutes*:
    worst 1.9 s vs 2.6 s, mean 1.32 s vs 0.26 s). Then the nearest edition by `distance`: 0 the folder's
    other files are tagged from it, 1 another folder already has it (a stray copy goes with its album),
    2 neither; then the edition whose tracks carry the marked files' own mark over one that carries none (a
    clean file against an unmarked edition and a "clean" one); then an album over an EP over a single (the
    owner keeps whole releases, so a lone album track is proposed on its album: measured on *Adventure of a
    Lifetime*, alone in its album's folder, which the single took on fewest tracks); then the original: the
    fewest tracks
    beyond the files (the standard edition, not a deluxe or a re-issue with bonus tracks), official, on
    the files' medium, the earliest date.

    A track with no length has no gap: there a file that has only the title, not the recording id, counts
    against the fit instead. The two kinds of hit are never ranked together (see `match`).
    """
    gaps = [abs(h.diff) for h in hits if h.recut is None and h.diff is not None]
    mean = sum(gaps) / len(gaps) if gaps else 0.0
    fit = 0 if mean <= EQUAL_SPREAD else math.ceil(mean)
    fit += sum(h.track.length is None and not _same_recording(h) for h in hits)
    extra = len(ed.tracks) - len({h.index for h in hits})
    unsaid = sum(h.file.advisory is not None and h.track.advisory != h.file.advisory for h in hits)
    official = ed.status in (None, "Official")
    medium = _preferred_format(hits) in ed.formats
    kind = _KIND_ORDER.get((ed.primary_type or "").casefold(), len(_KIND_ORDER))
    original = (kind, extra, not official, not medium, _date_key(ed.date), ed.mbid)
    return (-len(hits), fit, distance, unsaid, *original)


def _tracklist(ed: Release) -> tuple[str, ...]:
    """The edition's titles in order: two tied editions with the same tracklist are one choice to Picard."""
    return tuple(title_key(t.title) for t in ed.tracks)


class EditionOutcome(StrEnum):
    """What a plan says about one edition."""

    PROPOSED = "proposed"  # for files with no edition in their tags
    KEPT = "kept"  # the files are tagged from it and no other edition clearly fits better
    REVIEW = "review"  # the files are tagged from it, and `rival` fits clearly better: the owner picks


@dataclass(frozen=True)
class Fit:
    """How well an edition explains the files tagged from one edition of its group."""

    explained: int  # files within `LEN_TOL` of their track
    gap: float | None  # their mean length gap in seconds; None when no length could be compared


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
    tagged: bool  # the file is already tagged from this edition and needs nothing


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
    outcome: EditionOutcome = EditionOutcome.PROPOSED
    fit: Fit | None = None  # both sides of a review, or of an explicit-or-clean tie, carry it
    misfits: list[str] = field(default_factory=list)  # of the tagged files, the ones it does not explain
    # The other side, with the same files: the edition that fits better (review), or the clean / not clean
    # one that fits as well (proposed and ambiguous). The owner names one.
    rival: PlanRelease | None = None

    @property
    def tagged(self) -> bool:
        """The edition is kept and every file on it needs nothing: nothing to stage."""
        return self.outcome == EditionOutcome.KEPT and all(e.tagged for e in self.entries)

    @property
    def recuts(self) -> int:
        """How many files are re-cut."""
        return sum(e.recut is not None for e in self.entries)

    @property
    def untimed(self) -> int:
        """How many files still to tag sit on a track MusicBrainz lists without a length."""
        return sum(e.length is None and not e.tagged for e in self.entries)


class WhyUnmatched(StrEnum):
    """Why no edition explains a file, by what its album tag names."""

    NO_ALBUM = "no_album"  # none of the artist's release groups
    NO_ALBUM_TAG = "no_album_tag"  # nothing: the file has no album tag to look up
    LENGTHS_UNKNOWN = "lengths_unknown"  # an edition with its title but no length: not enough alone
    NOT_FETCHED = "not_fetched"  # a release group this plan did not read
    NO_FIT = "no_fit"  # a release group that was read, and none of its tracks fits


@dataclass(frozen=True)
class Why:
    """The reason one file has no edition, with the album it was found on."""

    reason: WhyUnmatched
    title: str | None = None  # the release group's title; the edition's when its lengths are unknown
    mbid: str | None = None  # the id of the same
    fetch_type: str | None = None  # not fetched for its kind: the `--type` to add to the default ones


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
    # Files tagged from an edition not fetched yet or gone from MusicBrainz, by its id: left alone.
    uncompared: dict[str, list[str]] = field(default_factory=dict)
    why: dict[str, Why] = field(default_factory=dict)  # per path in `unmatched`

    @property
    def unfit(self) -> int:
        """How many files fit their kept edition badly, with no better edition for them."""
        return sum(len(r.misfits) for r in self.releases if r.outcome == EditionOutcome.KEPT)


def _entry(h: _Hit) -> PlanEntry:
    """A hit as a plan entry."""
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
        tagged=h.own and h.recut is None,
    )


@dataclass
class _Pick:
    """An edition a plan shows, as it is built: its hits so far and what was decided about it."""

    release: Release
    hits: list[_Hit]
    alternatives: list[str] = field(default_factory=list)
    ambiguous: bool = False
    outcome: EditionOutcome = EditionOutcome.PROPOSED
    fit: Fit | None = None
    misfits: list[str] = field(default_factory=list)
    rival: _Pick | None = None

    def planned(self) -> PlanRelease:
        """The finished edition, its files in tracklist order."""
        r = self.release
        return PlanRelease(
            release_mbid=r.mbid,
            release_group_mbid=r.release_group_mbid,
            title=r.title,
            date=r.date,
            country=r.country,
            formats=list(r.formats),
            status=r.status,
            disambiguation=r.disambiguation,
            tracks=len(r.tracks),
            entries=[_entry(h) for h in sorted(self.hits, key=lambda h: (h.index, str(h.file.path)))],
            alternatives=self.alternatives,
            ambiguous=self.ambiguous,
            outcome=self.outcome,
            fit=self.fit,
            misfits=self.misfits,
            rival=self.rival.planned() if self.rival else None,
        )


# -- judging the tagged editions -----------------------------------------------------------------------------


def _off(h: _Hit) -> bool:
    """Whether the file's length is known to differ from its track's by more than `LEN_TOL`."""
    return h.diff is not None and abs(h.diff) > LEN_TOL


def _place(ed: _Indexed, files: list[ArtistFile], keys: dict[int, set[str]], own: bool = False) -> list[_Hit]:
    """Every file on its track of `ed`, whatever its length gap; a file `ed` has no track for is left out.

    A wrong-cut run stays one only when a file in it is more than `LEN_TOL` off: files that all fit as they
    are need no re-cut, even when their small gaps happen to sum to zero.
    """
    hits = {h.file.id: h for h in _explain(ed, files, keys)}
    wrong = {h.recut for h in hits.values() if _off(h)}
    placed = []
    for f in files:
        h = hits.get(f.id)
        if h is None:
            best = _best_track(ed, f, keys[f.id])
            if best is None:
                continue
            h = _Hit(f, best[0], ed.release.tracks[best[0]], best[1])
        placed.append(replace(h, own=own, recut=h.recut if h.recut in wrong else None))
    return placed


def _fit(hits: list[_Hit], *, unknown: bool) -> Fit:
    """How many files an edition explains by length, and their mean gap.

    With `unknown`, a file whose length cannot be compared (MusicBrainz lists its track without one) counts
    as explained. In `judge` only the tagged edition gets that: a missing length is no evidence against it,
    nor for another.
    """
    gaps = [abs(h.diff) for h in hits if h.diff is not None and not _off(h)]
    n = len(gaps) + (sum(h.diff is None for h in hits) if unknown else 0)
    return Fit(n, round(sum(gaps) / len(gaps), 2) if gaps else None)


def _misfits(files: list[ArtistFile], hits: list[_Hit]) -> list[str]:
    """The files an edition has no track for, or whose length is off and no re-cut explains it."""
    fine = {h.file.id for h in hits if h.recut is not None or not _off(h)}
    return [str(f.path) for f in files if f.id not in fine]


def judge(t: Tagged) -> _Pick:
    """Keep the edition the files are tagged from, or put it to review beside the one that fits better (#69).

    Another edition fits better when it explains more of the files by length, or as many and clearly closer
    (`OWN_GAP`, `CLOSER_BY`). Re-cuts count for neither side: an edition the files fit as they are beats one
    that needs them cut again. Among several better ones `_rank` picks the one shown.
    """
    own, rivals = _Indexed(t.own), [_Indexed(r) for r in t.rivals]
    keys = _title_keys([own, *rivals], t.files)
    hits = _place(own, t.files, keys, own=True)
    fit = _fit(hits, unknown=True)
    pick = _Pick(t.own, hits, outcome=EditionOutcome.KEPT, fit=fit, misfits=_misfits(t.files, hits))
    scored = [(r, h, _fit(h, unknown=False)) for r in rivals for h in [_place(r, t.files, keys)]]
    most = max((f.explained for _, _, f in scored), default=0)
    if most > fit.explained:
        better = [x for x in scored if x[2].explained == most]
    elif fit.gap is not None and fit.gap > OWN_GAP:
        better = [
            x
            for x in scored
            if x[2].explained == fit.explained and x[2].gap is not None and x[2].gap <= fit.gap - CLOSER_BY
        ]
    else:
        better = []
    if better:
        rival, rival_hits, rival_fit = min(
            better,
            key=lambda x: _rank(x[0].release, [h for h in x[1] if h.diff is not None and not _off(h)]),
        )
        pick.outcome = EditionOutcome.REVIEW
        pick.rival = _Pick(
            rival.release,
            rival_hits,
            outcome=EditionOutcome.REVIEW,
            fit=rival_fit,
            misfits=_misfits(t.files, rival_hits),
        )
    return pick


# -- proposing editions for the rest -------------------------------------------------------------------------


def _other_version(scored: list[tuple[tuple, Release, list[_Hit]]]) -> tuple[Release, list[_Hit]] | None:
    """The edition that would make an unmarked file the other version, clean or not, than the best one does.

    `scored` is best first. An edition counts when it is of the best one's release group, explains as many
    files as well, leaves as many marks unsaid, and puts an unmarked file on a different recording (a track
    both share is one choice). Only the folder's own tagged edition settles the version: what another
    folder has says nothing about this one's files.
    """
    rank, best, hits = scored[0]
    if rank[_HOME] == 0:
        return None
    mine = {h.file.id: h.track for h in hits if h.file.advisory is None}
    for k, ed, other in scored[1:]:
        if k[:_FIT_FIELDS] != rank[:_FIT_FIELDS]:
            break
        if k[_UNSAID] != rank[_UNSAID] or ed.release_group_mbid != best.release_group_mbid:
            continue
        for h in other:
            t = mine.get(h.file.id)
            if (
                t is not None
                and t.recording_mbid != h.track.recording_mbid
                and (t.advisory == Advisory.CLEAN) != (h.track.advisory == Advisory.CLEAN)
            ):
                return ed, other
    return None


def _either(pick: _Pick, release: Release, hits: list[_Hit]) -> None:
    """Mark `pick` explicit-or-clean, with `release` beside it as the side the owner may name instead.

    A pick under review already has its two sides; a kept one keeps the fit it was judged by.
    """
    if pick.outcome == EditionOutcome.REVIEW:
        return
    pick.ambiguous = True
    if pick.outcome == EditionOutcome.PROPOSED:
        pick.fit = _fit(pick.hits, unknown=True)
    if pick.rival is None:
        pick.rival = _Pick(release, list(hits), ambiguous=True)
    elif pick.rival.release.mbid == release.mbid:
        pick.rival.hits += hits
    pick.rival.fit = _fit(pick.rival.hits, unknown=True)


def match(
    files: list[ArtistFile], releases: list[Release], judged: Iterable[_Pick] = ()
) -> tuple[list[PlanRelease], list[ArtistFile]]:
    """The greedy matcher, folder by folder; the editions proposed, and the files none explains.

    A folder is one rip or purchase, so its files are matched on their own: the edition that explains
    most of them is taken, then the next for the rest of the folder, and so on. Matching across folders
    let an edition with another album's songs as bonus tracks take that album's files (measured: a Thai
    *A Rush of Blood to the Head* with five *Parachutes* songs). Bigger folders go first, so a stray copy
    in a small folder goes to the edition its album already got.

    That runs twice: over every folder by known lengths, then over the files left on the tracks listed
    without one. So a known length that fits always wins, and what it explains never depends on the rest.

    `judged` are the editions other files are tagged from: a file here joins one when it fits, its own
    folder's first. They come back with the proposals.
    """
    picked = {p.release.mbid: p for p in judged}
    homes: dict[Path, list[str]] = {}  # the editions each folder's other files are tagged from
    for p in picked.values():
        for folder in {h.file.path.parent for h in p.hits}:
            homes.setdefault(folder, []).append(p.release.mbid)
    indexed = [_Indexed(r) for r in releases]
    keys = _title_keys(indexed, files)
    by_length = _match_folders(files, indexed, keys, picked, homes, _explain)
    still = {f.id for f in _match_folders(by_length, indexed, keys, picked, homes, _explain_untimed)}
    return [p.planned() for p in picked.values()], [f for f in by_length if f.id in still]


def _match_folders(
    files: list[ArtistFile],
    indexed: list[_Indexed],
    keys: dict[int, set[str]],
    picked: dict[str, _Pick],
    homes: dict[Path, list[str]],
    explain: Callable[[_Indexed, Iterable[ArtistFile], dict[int, set[str]]], list[_Hit]],
) -> list[ArtistFile]:
    """One pass of `match` over the folders of `files`: adds to `picked`, returns the files left."""
    by_mbid = {ed.release.mbid: ed for ed in indexed}
    folders: dict[Path, list[ArtistFile]] = {}
    for f in files:
        folders.setdefault(f.path.parent, []).append(f)
    left: list[ArtistFile] = []
    for folder in sorted(folders, key=lambda d: (-len(folders[d]), str(d))):
        remaining = folders[folder]
        home = homes.get(folder, [])
        here = [m for m in home if m in by_mbid]  # the editions this folder has, then gets, in order
        while remaining:
            scored = []
            for ed in indexed:
                hits = explain(ed, remaining, keys)
                if hits:
                    m = ed.release.mbid
                    distance = 0 if m in home else 1 if m in picked else 2
                    scored.append((_rank(ed.release, hits, distance), ed.release, hits))
            if not scored:
                break
            scored.sort(key=lambda x: x[0])
            rank, best, hits = scored[0]
            same_fit = [r for k, r, _ in scored[1:] if k[:_FIT_FIELDS] == rank[:_FIT_FIELDS]]
            tied = any(
                k[:_TIE_FIELDS] == rank[:_TIE_FIELDS] and _tracklist(r) != _tracklist(best)
                for k, r, _ in scored[1:]
            )
            if (had := picked.get(best.mbid)) is not None:
                # Runs are numbered per `_explain` call: number this folder's after the ones already in.
                offset = max((h.recut for h in had.hits if h.recut is not None), default=0)
                had.hits += [replace(h, recut=h.recut + offset) if h.recut is not None else h for h in hits]
                had.ambiguous = had.ambiguous or tied
            else:
                picked[best.mbid] = _Pick(best, hits, [r.mbid for r in same_fit[:5]], tied)
            if (other := _other_version(scored)) is not None:
                # The other side takes this round's files only, so naming both sides' editions elsewhere
                # in the plan never takes a file twice.
                mine = {h.file.id for h in hits}
                _either(picked[best.mbid], other[0], [h for h in other[1] if h.file.id in mine])
            taken = {h.file.id for h in hits}
            remaining = [f for f in remaining if f.id not in taken]
            here.append(best.mbid)
        # A file left in the folder whose title is on an edition the folder got goes there anyway, its
        # length gap shown: a rip with a hidden track or a long silence (measured: *Death and All His
        # Friends*, 5.8 s over) is still that track, and the owner sees the gap in the plan and in Picard.
        for f in list(remaining):
            for rid in here:
                ed = by_mbid[rid]
                best_track = _best_track(ed, f, keys[f.id])
                if best_track is not None:
                    i, d = best_track
                    picked[rid].hits.append(_Hit(f, i, ed.release.tracks[i], d))
                    remaining.remove(f)
                    break
        left += remaining
    return left


def why_unmatched(files: Iterable[ArtistFile], eds: Editions) -> dict[str, Why]:
    """Per path, why no edition explains the file (docs/model.md *Tagging workspace*).

    Its album tag says which release groups to look at, by their title or an edition's. Of several, one
    with the title on a track without a length comes first, then one not read, which the owner can fetch.
    A file with no album tag has only its title, so any edition without lengths may have it.
    """
    names: dict[str, set[str]] = {g.mbid: {title_key(g.title)} for g in eds.artist_groups}
    for r in eds.releases:
        if r.release_group_mbid:
            names.setdefault(r.release_group_mbid, set()).add(title_key(r.title))
    untimed = [_Indexed(r) for r in eds.releases if any(t.length is None for t in r.tracks)]
    files = list(files)
    keys = _title_keys(untimed, files)

    def why(f: ArtistFile) -> Why:
        """The reason for one file."""
        album = title_key(f.album)
        named = {g for g, titles in names.items() if any(_similar(album, t) for t in titles if album)}
        for ed in untimed:
            if not album or ed.release.release_group_mbid in named:
                best = _best_track(ed, f, keys[f.id])
                if best is not None and ed.release.tracks[best[0]].length is None:
                    return Why(WhyUnmatched.LENGTHS_UNKNOWN, ed.release.title, ed.release.mbid)
        found = [g for g in eds.artist_groups if g.mbid in named]
        for g in found:
            if g.mbid not in eds.read:
                kind = None if g.mbid in eds.uncached else _fetch_type(g)
                return Why(WhyUnmatched.NOT_FETCHED, g.title, g.mbid, kind)
        if found:
            return Why(WhyUnmatched.NO_FIT, found[0].title, found[0].mbid)
        return Why(WhyUnmatched.NO_ALBUM if album else WhyUnmatched.NO_ALBUM_TAG)

    return {str(f.path): why(f) for f in files}


def artist_folder(name: str) -> str:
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
    releases, left = match(
        [f for f in files if not f.release_mbid], eds.releases, [judge(t) for t in eds.tagged]
    )
    return Plan(
        artist=name,
        artist_mbid=mbid,
        files=len(files),
        releases=releases,
        unmatched=[str(f.path) for f in left],
        source_gone=[str(p) for p in gone],
        uncached=eds.uncached,
        groups=eds.groups,
        uncompared={rid: [str(f.path) for f in fs] for rid, fs in eds.uncompared.items()},
        why=why_unmatched(left, eds),
    )
