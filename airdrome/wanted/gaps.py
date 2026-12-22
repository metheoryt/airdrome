"""Gaps (#56): what the library lacks of a release's tracklist, and of an artist's release groups.

docs/model.md *Gap* is the spec. Both read the library once (`holdings`: the MusicBrainz ids of every
bound file) and MusicBrainz through a `MusicBrainz` client — online from the CLI, offline (the disk cache
only) from the AI tools, where a release or artist not fetched yet is reported as `uncached` instead.

- A recording is **had** when a bound file carries its recording id: the file's group has it, whatever
  release the file was tagged from. Titles never count.
- A recording the owner removed (docs/model.md *Removal*) is neither had nor missing.
- **Release gaps**: each tracklist entry is `here` (a file tagged from this release has the recording),
  `by_group` (had, through another release) or `missing`. Nothing missing is `complete`, or
  `complete_by_group` when an entry is had only elsewhere; both are quiet unless asked for.
- **Artist gaps**: the artist's release groups no bound file was tagged from, shown by type: the
  discography (Album or EP, no secondary type or Remix only) always, other types on request. A missing
  single whose recordings are all on one skipped release group is hidden with it.

Verdicts (`wanted/verdicts.py`, gap kinds) are read by MusicBrainz id: a skipped release, its release group
or a skipped recording leave the default view; `verdict` lists only rows (or entries) with that verdict.
"""

import re
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field, replace

import sqlalchemy as sa
from sqlalchemy import select
from sqlalchemy.orm import Session

from airdrome.cloud.musicbrainz.api import (
    MusicBrainz,
    MusicBrainzError,
    NotCachedError,
    Release,
    ReleaseGroup,
)
from airdrome.enums import Verdict, VerdictTarget
from airdrome.models import Track, TrackFile
from airdrome.normalize.dedup.decisions import parse_mbid
from airdrome.normalize.norm import normalize_name

from .verdicts import gap_verdicts


DISCOGRAPHY_PRIMARY = frozenset({"album", "ep"})
DISCOGRAPHY_SECONDARY = frozenset({"remix"})  # Album + Remix (Reanimation) still counts (owner, 2026-12-01)
ALL_TYPES = "all"
VARIOUS_ARTISTS_MBID = "89ad4ac3-39f7-470e-963a-56509c546377"  # the same on every MusicBrainz server


def mbid_ids(text: str | None) -> set[str]:
    """The ids of a multi-valued id tag (several album artists), lower-cased.

    `extract_tags` joins several values with "; ", from a list or from an ID3 frame alike. Some files hold
    them already joined with "/" in one value (ID3v2.3 has no multi-valued frames); an id contains neither.
    """
    return {p.strip().lower() for p in re.split("[;/]", text or "") if p.strip()}


@dataclass
class OwnedRelease:
    """What the library holds of one release: the recordings its files carry and how they are named."""

    mbid: str
    album: str = ""
    album_artist: str = ""
    recordings: set[str] = field(default_factory=set)
    artist_norms: set[str] = field(default_factory=set)
    artist_mbids: set[str] = field(default_factory=set)
    release_group_mbid: str | None = None


@dataclass
class Holdings:
    """The MusicBrainz ids of every bound file, read once per call."""

    had: dict[str, int]
    """Recording id to the canon id of a group with a file of it in the library."""
    releases: dict[str, OwnedRelease]
    release_groups: set[str]
    by_title: dict[str, list[tuple[str, int | None, str | None]]] = field(default_factory=dict)
    """Normalized file title to its files' (recording id, canon id, release id): whom to ask about a merge.
    The canon id is None for a removed file."""
    removed: set[str] = field(default_factory=set)
    """Recording ids of the files the owner removed: neither had nor missing."""
    album_artist_ids: dict[str, Counter[str]] = field(default_factory=dict)
    """Normalized album artist to the files per id, of the files that carry one id and not Various Artists'.

    Read per file; the track artist stands in only where the file names no album artist. Beside one it never
    counts: on a compilation the id is not the track artist's (#68).
    """

    def artist_mbids_named(self, name: str) -> Counter[str]:
        """How many files credited to `name` (normalized) carry each album artist id."""
        return self.album_artist_ids.get(normalize_name(name), Counter())


def holdings(s: Session) -> Holdings:
    """Read the MusicBrainz ids of every bound file and the canon of its group."""
    root = sa.func.coalesce(Track.canon_id, Track.id)
    rows = s.execute(
        select(
            TrackFile.recording_mbid,
            TrackFile.release_mbid,
            TrackFile.release_group_mbid,
            TrackFile.album_artist_mbids,
            TrackFile.album,
            TrackFile.album_artist,
            TrackFile.album_artist_norm,
            TrackFile.artist_norm,
            TrackFile.title_norm,
            TrackFile.removed,
            root,
        )
        .join(Track, Track.id == TrackFile.track_id)
        .order_by(TrackFile.id)
    ).all()
    had: dict[str, int] = {}
    releases: dict[str, OwnedRelease] = {}
    groups: set[str] = set()
    by_title: dict[str, list[tuple[str, int | None, str | None]]] = {}
    removed: set[str] = set()
    album_artist_ids: dict[str, Counter[str]] = {}
    for rec, rel, rg, aa_ids, album, album_artist, aa_norm, artist_norm, title_norm, gone, root_id in rows:
        if rec:
            if gone:
                removed.add(rec.lower())
            else:
                had.setdefault(rec.lower(), root_id)
            if title_norm:
                by_title.setdefault(title_norm, []).append(
                    (rec.lower(), None if gone else root_id, rel.lower() if rel else None)
                )
        if rg:
            groups.add(rg.lower())  # a removed file's too: its release is not one the owner lacks
        artist_ids = mbid_ids(aa_ids)
        credited = aa_norm or artist_norm  # no album artist: the track's own artist is the release's
        if credited and len(artist_ids) == 1 and VARIOUS_ARTISTS_MBID not in artist_ids:
            album_artist_ids.setdefault(credited, Counter()).update(artist_ids)
        if not rel or gone:
            continue
        r = releases.setdefault(rel.lower(), OwnedRelease(rel.lower()))
        r.album = r.album or album or ""
        r.album_artist = r.album_artist or album_artist or ""
        r.release_group_mbid = r.release_group_mbid or (rg.lower() if rg else None)
        if rec:
            r.recordings.add(rec.lower())
        r.artist_norms.update(n for n in (aa_norm, artist_norm) if n)
        r.artist_mbids |= artist_ids
    return Holdings(had, releases, groups, by_title, removed - had.keys(), album_artist_ids)


@dataclass(frozen=True)
class ReleaseView:
    """What the library has of one release's recordings, merged ids followed (docs/model.md *Gap*)."""

    had: dict[str, int]
    """Recording id (the tracklist's) to the canon id of a group with a file of it."""
    here: set[str]
    """Recording ids a file tagged from this release has."""
    removed: set[str] = field(default_factory=set)
    """Recording ids the owner removed."""


def release_view(h: Holdings, mb: MusicBrainz, release: Release) -> ReleaseView:
    """The holdings as this release's tracklist reads them, a merged recording id followed to its new one.

    Only an entry nothing has is looked into: the files of its title whose id the tracklist does not list
    are asked where MusicBrainz leads their id (one cached lookup each). Offline, an id not looked up yet
    stays as it is (the CLI run that fetched the release looked it up).
    """
    had = dict(h.had)
    here = set(h.releases.get(release.mbid, OwnedRelease(release.mbid)).recordings)
    removed = set(h.removed)
    listed = {t.recording_mbid.lower() for t in release.tracks}
    for t in release.tracks:
        rec = t.recording_mbid.lower()
        if rec in had or rec in removed:
            continue
        for old, root_id, file_release in h.by_title.get(normalize_name(t.title), ()):
            if old in listed:
                continue
            try:
                new = mb.recording_id(old)
            except MusicBrainzError:  # not cached offline, gone (404), or unreachable: no evidence
                continue
            if new == rec:
                if root_id is None:
                    removed.add(rec)
                    continue  # a file of it still in the library counts more
                removed.discard(rec)
                had[rec] = root_id
                if file_release == release.mbid:
                    here.add(rec)
                break
    return ReleaseView(had, here, removed)


# -- release gaps ------------------------------------------------------------------------------------


@dataclass(frozen=True)
class GapEntry:
    """One tracklist entry of a release, with where the library has it."""

    disc: int
    position: int
    title: str
    artist: str
    recording_mbid: str
    length: float | None
    state: str  # "here" | "by_group" | "missing" | "removed" (by the owner: not a gap)
    track_id: int | None  # the canon of the group that has it; None when missing or removed
    verdict: Verdict | None


@dataclass(frozen=True)
class ReleaseGaps:
    """One release against the library: counts, status, and the entries the view shows."""

    release_mbid: str
    title: str
    artist: str
    release_group_mbid: str | None
    total: int
    here: int
    by_group: int
    missing: int
    status: str  # "complete" | "complete_by_group" | "gaps"
    verdict: Verdict | None  # the release's own verdict, else its release group's
    entries: list[GapEntry]
    """The missing entries the view shows (all entries for a release named outright)."""


@dataclass(frozen=True)
class ReleaseReport:
    """Release gaps of several releases, with the ones MusicBrainz could not give (yet)."""

    releases: list[ReleaseGaps]
    uncached: list[str]
    """Release ids not fetched yet (offline): run `airdrome gaps release` to fetch them."""
    failed: dict[str, str]
    """Release id to the MusicBrainz error that stopped it."""
    hidden_one_track: int = 0
    """Releases in the view left out because only one of their tracks is owned (`one_track` shows them)."""


def _verdict_shown(v: Verdict | None, wanted: Verdict | None) -> bool:
    """Whether a row with verdict `v` is in the view: no filter hides `skip`, a filter keeps its own."""
    return v != Verdict.SKIP if wanted is None else v == wanted


def release_against(
    release: Release,
    view: ReleaseView,
    recording_verdicts: dict[str, Verdict],
    verdict: Verdict | None,
    release_verdict: Verdict | None,
    *,
    every_entry: bool = False,
) -> ReleaseGaps:
    """Compare one release's tracklist with what the library has of it; shown entries follow `verdict`."""
    entries: list[GapEntry] = []
    for t in release.tracks:
        rec = t.recording_mbid.lower()
        state = "here" if rec in view.here else "by_group" if rec in view.had else "missing"
        if state == "missing" and rec in view.removed:
            state = "removed"
        entries.append(
            GapEntry(
                t.disc,
                t.position,
                t.title,
                t.artist,
                rec,
                t.length,
                state,
                view.had.get(rec),
                recording_verdicts.get(rec) if state == "missing" else None,
            )
        )
    counts = Counter(e.state for e in entries)
    missing = [e for e in entries if e.state == "missing"]
    if missing:
        status = "gaps"
    elif counts["by_group"]:
        status = "complete_by_group"
    else:
        status = "complete"
    if every_entry:
        shown = entries
    elif verdict is not None and release_verdict == verdict:
        shown = missing  # the whole release carries the asked verdict
    else:
        shown = [e for e in missing if _verdict_shown(e.verdict, verdict)]
    return ReleaseGaps(
        release_mbid=release.mbid,
        title=release.title,
        artist=release.artist,
        release_group_mbid=release.release_group_mbid,
        total=len(entries),
        here=counts["here"],
        by_group=counts["by_group"],
        missing=len(missing),
        status=status,
        verdict=release_verdict,
        entries=shown,
    )


def owned_releases(h: Holdings, artist: str | None = None) -> list[str]:
    """Release ids the library holds a file of, optionally only those of `artist` (a name or an id)."""
    if artist is None:
        return sorted(h.releases)
    try:
        mbid = parse_mbid(artist)
    except ValueError:
        norm = normalize_name(artist)
        return sorted(r.mbid for r in h.releases.values() if norm in r.artist_norms)
    return sorted(r.mbid for r in h.releases.values() if mbid in r.artist_mbids)


def release_gaps(
    s: Session,
    mb: MusicBrainz,
    *,
    release_mbids: list[str] | None = None,
    artist: str | None = None,
    include_complete: bool = False,
    one_track: bool = False,
    verdict: Verdict | None = None,
    progress: Callable[[str], None] | None = None,
) -> ReleaseReport:
    """Release gaps of the named releases, or of every owned release (of `artist`, when given).

    A release named outright is always listed, with every entry; the owned releases list only those with
    a gap in the view (or every one under `include_complete`), and of those not one where a single track
    is owned unless `one_track` (counted in `hidden_one_track`; docs/model.md *Gap*). `progress`, when
    given, is called with each release id before it is read (the CLI's progress line).
    """
    h = holdings(s)
    named = release_mbids is not None
    ids = [parse_mbid(m) for m in release_mbids] if named else owned_releases(h, artist)
    rec_v = gap_verdicts(s, VerdictTarget.RECORDING)
    rel_v = gap_verdicts(s, VerdictTarget.RELEASE)
    rg_v = gap_verdicts(s, VerdictTarget.RELEASE_GROUP)
    out: list[ReleaseGaps] = []
    uncached: list[str] = []
    failed: dict[str, str] = {}
    hidden = 0
    for mbid in ids:
        if progress is not None:
            progress(mbid)
        try:
            release = mb.release(mbid)
        except NotCachedError:
            uncached.append(mbid)
            continue
        except MusicBrainzError as exc:
            failed[mbid] = str(exc)
            continue
        if release.mbid != mbid:
            # A merged id: MusicBrainz answers with the release under its new id, but the files and the
            # verdicts carry the id they were given, so the release is read under that one.
            release = replace(release, mbid=mbid)
        rg = release.release_group_mbid
        own = rel_v.get(release.mbid) or (rg_v.get(rg) if rg else None)
        view = release_view(h, mb, release)
        row = release_against(release, view, rec_v, verdict, own, every_entry=named)
        if named:
            out.append(row)
        elif _listed(row, verdict, include_complete):
            # Counted only once the row would be listed, so the summary's number is what was left out.
            if not one_track and _one_track(row):
                hidden += 1
            else:
                out.append(row)
    out.sort(key=lambda r: (r.artist.casefold(), r.title.casefold(), r.release_mbid))
    return ReleaseReport(out, uncached, failed, hidden)


def _one_track(row: ReleaseGaps) -> bool:
    """A release with gaps where one track is owned and the owner gave no verdict (docs/model.md *Gap*).

    Almost always a song that came in from a playlist. A verdict on the release, its group or any of its
    missing entries is the owner's own call on it, so such a release stays.
    """
    if row.status != "gaps" or row.here + row.by_group != 1:
        return False
    return row.verdict is None and all(e.verdict is None for e in row.entries)


def _listed(row: ReleaseGaps, verdict: Verdict | None, include_complete: bool) -> bool:
    """Whether an owned release is in the view."""
    if verdict is not None:
        return row.verdict == verdict or bool(row.entries)
    if row.verdict == Verdict.SKIP:
        return False
    return bool(row.entries) or include_complete


# -- artist gaps -------------------------------------------------------------------------------------


@dataclass(frozen=True)
class ReleaseGroupGap:
    """One release group of the artist that no bound file was tagged from."""

    release_group_mbid: str
    title: str
    artist: str
    primary_type: str | None
    secondary_types: tuple[str, ...]
    first_release_date: str
    verdict: Verdict | None


@dataclass(frozen=True)
class ArtistGaps:
    """An artist's release groups against the library, in the view `types` asks for."""

    artist_mbid: str
    name: str
    shown: int
    """Release groups of the view (types), owned or not."""
    owned: int
    missing: list[ReleaseGroupGap]
    hidden_singles: int
    """Missing singles hidden because a skipped release group holds all their recordings."""
    uncached: list[str] = field(default_factory=list)


def in_discography(g: ReleaseGroup) -> bool:
    """Album or EP with no secondary type, or with Remix only (docs/model.md *Gap*)."""
    primary = (g.primary_type or "").casefold()
    return (
        primary in DISCOGRAPHY_PRIMARY and {t.casefold() for t in g.secondary_types} <= DISCOGRAPHY_SECONDARY
    )


def in_view(g: ReleaseGroup, types: frozenset[str]) -> bool:
    """The discography always; any other group when its primary or a secondary type was asked for."""
    if in_discography(g) or ALL_TYPES in types:
        return True
    kinds = {(g.primary_type or "other").casefold(), *(t.casefold() for t in g.secondary_types)}
    return bool(kinds & types)


def artist_gaps(
    s: Session,
    mb: MusicBrainz,
    artist_mbid: str,
    *,
    types: frozenset[str] = frozenset(),
    verdict: Verdict | None = None,
    name: str | None = None,
) -> ArtistGaps:
    """The artist's release groups in the view that no bound file was tagged from.

    Raises `NotCachedError` (offline) when the artist's release groups were never fetched.
    """
    artist_mbid = parse_mbid(artist_mbid)
    types = frozenset(t.casefold() for t in types)
    h = holdings(s)
    groups = [g for g in mb.release_groups(artist_mbid) if in_view(g, types)]
    rg_v = gap_verdicts(s, VerdictTarget.RELEASE_GROUP)
    missing = [g for g in groups if g.mbid not in h.release_groups]
    hidden, uncached = _singles_under_skips(mb, groups, missing, rg_v, verdict)
    rows = [
        ReleaseGroupGap(
            g.mbid,
            g.title,
            g.artist,
            g.primary_type,
            g.secondary_types,
            g.first_release_date,
            rg_v.get(g.mbid),
        )
        for g in missing
        if g.mbid not in hidden and _verdict_shown(rg_v.get(g.mbid), verdict)
    ]
    rows.sort(key=lambda r: (r.first_release_date or "9999", r.title.casefold(), r.release_group_mbid))
    if name is None:
        try:
            name = mb.artist_name(artist_mbid)
        except MusicBrainzError:
            name = artist_mbid
    return ArtistGaps(
        artist_mbid=artist_mbid,
        name=name,
        shown=len(groups),
        owned=len(groups) - len(missing),
        missing=rows,
        hidden_singles=len(hidden),
        uncached=uncached,
    )


def _singles_under_skips(
    mb: MusicBrainz,
    groups: list[ReleaseGroup],
    missing: list[ReleaseGroup],
    rg_v: dict[str, Verdict],
    verdict: Verdict | None,
) -> tuple[set[str], list[str]]:
    """Missing singles whose recordings all sit on one skipped release group, and groups not fetched yet.

    Asked only when the view shows singles and the artist has a skipped release group: each costs one
    browse of its releases. A skip filter (`verdict=skip`) hides nothing — it is asking for the skips.
    """
    singles = [g for g in missing if (g.primary_type or "").casefold() == "single" and g.mbid not in rg_v]
    skipped = [g for g in groups if rg_v.get(g.mbid) == Verdict.SKIP]
    if not singles or not skipped or verdict == Verdict.SKIP:
        return set(), []
    uncached: list[str] = []

    def recordings(mbid: str) -> frozenset[str] | None:
        """The group's recordings, or None when they cannot be read (offline: noted as uncached)."""
        try:
            return mb.release_group_recordings(mbid)
        except NotCachedError:
            uncached.append(mbid)
        except MusicBrainzError:
            pass
        return None

    skipped_recs = [r for g in skipped if (r := recordings(g.mbid))]
    hidden = set()
    for g in singles:
        recs = recordings(g.mbid)
        if recs and any(recs <= sk for sk in skipped_recs):
            hidden.add(g.mbid)
    return hidden, uncached


# -- artist names ------------------------------------------------------------------------------------


class ArtistNotFoundError(ValueError):
    """No single artist answers to a name; the message lists the candidates."""


def resolve_artist(s: Session, mb: MusicBrainz, artist: str) -> tuple[str, str | None]:
    """An artist id and (when known) name: `artist` as an id, else from the files' tags, else a search.

    The tags win: Picard wrote the id of the album artist the owner's files name. A search (online only)
    is taken only when exactly one result has that very name at full score.
    """
    try:
        return parse_mbid(artist), None
    except ValueError:
        pass
    named = holdings(s).artist_mbids_named(artist)
    if named:
        return named.most_common(1)[0][0], artist
    try:
        found = mb.search_artists(artist)
    except NotCachedError:
        raise ArtistNotFoundError(
            f"no file tags an artist id for {artist!r}; run `airdrome gaps artist` to look it up"
        ) from None
    exact = [a for a in found if a.score == 100 and a.name.casefold() == artist.casefold()]
    if len(exact) == 1:
        return exact[0].mbid, exact[0].name
    listed = "; ".join(f"{a.name} ({a.disambiguation or 'no note'}) {a.mbid}" for a in (exact or found)[:5])
    raise ArtistNotFoundError(f"no single artist named {artist!r}: {listed or 'nothing found'}; pass the id")
