"""The tagging workspace of one artist: stage copies for Picard, adopt the saves, clean up with proof (#66).

docs/model.md *Tagging workspace*. `LIBRARY_DIR/.airdrome/tagging/<artist>/` holds `work/` (the copies
Picard edits), `replaced/` (the originals moved aside at adopt) and `manifest.json`, the only state: each
entry ties a staged copy to its source path and the source's md5 at checkout. Nothing is in the database,
so a rebuilt DB loses nothing. No stored status either: an entry is open until it records the hash it
was adopted as, and `clean` proves its step from hashes on disk and in the DB.

Safety rules, each one load-bearing:
- the sources are only read until adopt, and adopt replaces one only when its md5 still equals the
  checkout hash (nobody changed it meanwhile);
- the original is copied into `replaced/` and verified before the source is replaced (`.part` beside
  it, then `os.replace`), and the copy in `work/` is removed only once the source holds its bytes;
- `clean` deletes a replaced original only when the source, its database row and its library copy all
  hold the adopted bytes. It is the tool's only path that deletes audio.
"""

import json
import os
import re
import shutil
import subprocess
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session

from airdrome.cloud.musicbrainz.api import MusicBrainz
from airdrome.conf import settings
from airdrome.enums import Advisory
from airdrome.library import fingerprint
from airdrome.library.enrich import EnrichStats, reenrich
from airdrome.library.sameness import same_audio
from airdrome.library.tags import AUDIO_EXTENSIONS, file_md5, read_tags
from airdrome.models import TrackFile
from airdrome.tagging import picard
from airdrome.tagging.hints import write_hints
from airdrome.tagging.plan import EditionOutcome, Plan, PlanEntry, PlanRelease, artist_folder
from airdrome.tagging.recut import RecutError, recut
from airdrome.wanted.gaps import resolve_artist


MANIFEST_VERSION = 1

type Fingerprinter = Callable[[Path], fingerprint.Fingerprint]


class WorkspaceError(RuntimeError):
    """The workspace cannot do what was asked (a copy did not verify, a manifest it cannot read)."""


def _now() -> str:
    """The current UTC time as ISO text."""
    return datetime.now(UTC).isoformat(timespec="seconds")


@dataclass
class Entry:
    """One staged copy: where it came from, what it was at checkout, and where it went at adopt."""

    id: int
    source_path: str
    origin_hash: str  # the source's md5 at checkout: adopt replaces only this exact file
    work: str  # the copy's path under work/
    staged_hash: str  # the copy's md5 as staged: an unchanged copy was never saved in Picard
    staged_fingerprint: list[int] | None  # finds the copy again if Picard renamed it
    staged_duration: float | None
    release_mbid: str
    track_mbid: str
    recording_mbid: str
    disc: int
    position: int
    recut: bool
    staged_at: str
    new_hash: str | None = None  # set at adopt: the bytes now at the source
    replaced: str | None = None  # the original's path under replaced/
    adopted_at: str | None = None
    cleaned_at: str | None = None  # the replaced original was deleted, with proof

    @property
    def open(self) -> bool:
        """Staged and not adopted yet."""
        return self.new_hash is None

    def staged_copy(self) -> _Staged:
        """The copy as staged, for `same_audio`."""
        return _Staged(self.staged_hash, self.staged_fingerprint, self.staged_duration)


@dataclass
class _Staged:
    """A `sameness.Copy` of a file in work/: bytes and audio only, no ids."""

    content_hash: str | None
    fingerprint: list[int] | None
    fp_duration: float | None
    recording_mbid: str | None = None
    advisory: Advisory | None = None


@dataclass
class Manifest:
    """The workspace's only state: its artist and every entry staged in it."""

    artist: str
    artist_mbid: str
    entries: list[Entry] = field(default_factory=list)
    version: int = MANIFEST_VERSION

    def next_id(self) -> int:
        """A fresh entry id."""
        return max((e.id for e in self.entries), default=0) + 1


class Workspace:
    """One artist's folder under the tagging directory."""

    def __init__(self, root: Path) -> None:
        """Address the workspace at `root` (nothing is created until something is staged)."""
        self.root = root
        self.work = root / "work"
        self.replaced = root / "replaced"
        self.manifest_path = root / "manifest.json"

    @classmethod
    def for_artist(cls, name: str) -> Workspace:
        """The workspace of the artist named `name` under `settings.tagging_dir`."""
        return cls(settings.tagging_dir / name)

    @classmethod
    def find(cls, s: Session, mb: MusicBrainz, artist: str) -> Workspace:
        """The workspace `artist` names: a folder of that name, else the folder of the resolved artist.

        Resolving reads the tags or the kept MusicBrainz answers only when no such folder exists.
        """
        direct = cls(settings.tagging_dir / artist_folder(artist))
        if direct.manifest_path.is_file():
            return direct
        mbid, known = resolve_artist(s, mb, artist)
        return cls(settings.tagging_dir / artist_folder(known or mb.artist_name(mbid)))

    def load(self) -> Manifest | None:
        """The manifest, or None when nothing was ever staged here."""
        if not self.manifest_path.is_file():
            return None
        try:
            data = json.loads(self.manifest_path.read_text())
            if data.get("version") != MANIFEST_VERSION:
                raise WorkspaceError(f"{self.manifest_path} has version {data.get('version')!r}")
            return Manifest(
                artist=data["artist"],
                artist_mbid=data["artist_mbid"],
                entries=[Entry(**e) for e in data["entries"]],
            )
        except (ValueError, KeyError, TypeError) as exc:
            raise WorkspaceError(f"cannot read {self.manifest_path}: {exc}") from None

    def save(self, m: Manifest) -> None:
        """Write the manifest whole or not at all."""
        self.root.mkdir(parents=True, exist_ok=True)
        part = self.manifest_path.with_suffix(".part")
        part.write_text(json.dumps(asdict(m), ensure_ascii=False, indent=1))
        os.replace(part, self.manifest_path)


# -- stage ----------------------------------------------------------------------------------------------


def _safe(name: str) -> str:
    """A file name part with no path separators or characters some file systems refuse."""
    return re.sub(r'[/\\:*?"<>|\0]', "_", name).strip().strip(".") or "_"


def _free(path: Path, taken: set[Path]) -> Path:
    """`path`, or `path` with ` (2)`, ` (3)`... before the suffix when taken or on disk."""
    candidate, n = path, 1
    while candidate in taken or candidate.exists():
        n += 1
        candidate = path.with_name(f"{path.stem} ({n}){path.suffix}")
    taken.add(candidate)
    return candidate


def _copy_verified(src: Path, dst: Path, want: str) -> None:
    """Copy `src` to `dst` (via a `.part` beside it) and check the copy's md5 is `want`."""
    part = dst.with_name(f".{dst.name}.airdrome-part")
    shutil.copy2(src, part)
    if file_md5(part) != want:
        part.unlink()
        raise WorkspaceError(f"the copy of {src} did not verify")
    os.replace(part, dst)


@dataclass
class StageReport:
    """What `stage` did (or, dry run, would do)."""

    workspace: Path
    releases: list[str] = field(default_factory=list)  # release ids staged
    staged: int = 0
    recut: int = 0
    already_open: int = 0  # files with a staged copy not adopted yet: left as they are
    tagged: int = 0  # releases skipped because every file is already tagged from them
    review: int = 0  # releases skipped because another edition fits better: the owner names one of the two
    either: int = 0  # releases skipped because explicit and clean fit alike: the owner names one of the two
    failed: list[str] = field(default_factory=list)  # re-cuts that did not verify, staged uncut instead
    picard: list[str] = field(default_factory=list)  # the argv sent to Picard (empty when not sent)


def _picked(
    plan: Plan, releases: set[str] | None, include_tagged: bool, report: StageReport
) -> list[tuple[PlanRelease, list[PlanEntry]]]:
    """The editions to stage with their files: the ones named, else whatever needs work.

    By default an edition under review is skipped, as is one that explicit and clean fit alike (it has a
    rival too), and of a kept one only the files that need something are taken (a new file that joined it,
    a wrong cut). A named edition is taken whole, either side of such a pair included.
    """
    out = []
    for r in plan.releases:
        if releases is not None:
            named = [x for x in (r, r.rival) if x is not None and x.release_mbid in releases]
            if len(named) > 1:
                raise WorkspaceError(
                    f"{r.title}: {named[0].release_mbid} and {named[1].release_mbid} are two editions "
                    "for the same files: name one"
                )
            out += [(x, x.entries) for x in named]
        elif r.outcome == EditionOutcome.REVIEW:
            report.review += 1
        elif r.rival is not None:
            report.either += 1
        elif r.tagged and not include_tagged:
            report.tagged += 1
        else:
            out.append((r, [e for e in r.entries if include_tagged or not e.tagged]))
    return out


def stage(
    plan: Plan,
    *,
    releases: set[str] | None = None,
    include_tagged: bool = False,
    open_picard: bool = True,
    dry_run: bool = False,
    workspace: Workspace | None = None,
    fp: Fingerprinter = fingerprint.compute,
    spawn: picard.Spawn = subprocess.Popen,
) -> StageReport:
    """Copy the plan's files into work/, re-cut the wrong cuts, write the hints, and load them in Picard.

    Only workspace files are written (none under `dry_run`); the sources are only read.
    """
    ws = workspace or Workspace.for_artist(artist_folder(plan.artist))
    report = StageReport(ws.root)
    m = ws.load() or Manifest(plan.artist, plan.artist_mbid)
    open_sources = {e.source_path for e in m.entries if e.open}
    staged_paths: list[Path] = []
    taken: set[Path] = set()
    for rel, entries in _picked(plan, releases, include_tagged, report):
        todo = [e for e in entries if e.path not in open_sources]
        report.already_open += len(entries) - len(todo)
        if not todo:
            continue
        if rel.release_mbid not in report.releases:  # one edition may be picked in two reviews
            report.releases.append(rel.release_mbid)
        folder = ws.work / _safe(f"{rel.title} [{rel.release_mbid[:8]}]")
        runs: dict[int, list[PlanEntry]] = {}
        singles: list[PlanEntry] = []
        for e in todo:
            (runs.setdefault(e.recut, []) if e.recut is not None else singles).append(e)
        if dry_run:
            report.staged += len(todo)
            report.recut += sum(len(r) for r in runs.values())
            continue
        folder.mkdir(parents=True, exist_ok=True)
        targets = {
            id(e): _free(folder / _safe(f"{e.disc}-{e.position:02d} {Path(e.path).name}"), taken)
            for e in todo
        }
        origin = {id(e): file_md5(Path(e.path)) for e in todo}
        for run in runs.values():
            run.sort(key=lambda e: (e.disc, e.position))
            outs = [targets[id(e)] for e in run]
            try:
                recut([Path(e.path) for e in run], [e.length or 0.0 for e in run], outs)
            except RecutError as exc:
                for o in outs:
                    o.unlink(missing_ok=True)
                report.failed.append(f"{rel.title}: {exc}")
                singles.extend(run)  # staged uncut: Picard still places them, the cut stays the owner's call
                continue
            report.recut += len(run)
        for e in singles:
            _copy_verified(Path(e.path), targets[id(e)], origin[id(e)])
        recut_ids = {id(e) for run in runs.values() for e in run} - {id(e) for e in singles}
        for e in todo:
            target = targets[id(e)]
            write_hints(target, rel.release_mbid, e.track_mbid)
            try:
                f = fp(target)
                raw, dur = f.raw, f.duration
            except fingerprint.FingerprintError:
                raw, dur = None, None
            m.entries.append(
                Entry(
                    id=m.next_id(),
                    source_path=e.path,
                    origin_hash=origin[id(e)],
                    work=str(target.relative_to(ws.work)),
                    staged_hash=file_md5(target),
                    staged_fingerprint=raw,
                    staged_duration=dur,
                    release_mbid=rel.release_mbid,
                    track_mbid=e.track_mbid,
                    recording_mbid=e.recording_mbid,
                    disc=e.disc,
                    position=e.position,
                    recut=id(e) in recut_ids,
                    staged_at=_now(),
                )
            )
            staged_paths.append(target)
            report.staged += 1
        ws.save(m)  # per release: a failure later keeps what is already staged on record
    if open_picard and staged_paths and not dry_run:
        report.picard = picard.load_command(report.releases, staged_paths)
        picard.send(report.picard, spawn)
    return report


# -- adopt ----------------------------------------------------------------------------------------------


@dataclass
class AdoptReport:
    """What `adopt` did (or, dry run, would do), file by file."""

    adopted: list[str] = field(default_factory=list)  # source paths replaced
    not_saved: int = 0  # copies Picard never saved (their bytes are as staged)
    no_ids: list[str] = field(default_factory=list)  # saved copies with no recording and release id
    changed: list[str] = field(default_factory=list)  # sources changed since checkout: left alone
    missing: list[str] = field(default_factory=list)  # open entries whose copy is nowhere in work/
    ambiguous: list[str] = field(default_factory=list)  # copies that match more than one entry by audio
    strays: list[str] = field(default_factory=list)  # files in work/ no entry claims
    resumed: int = 0  # files adopted by an earlier run whose re-read had not landed in the database
    enrich: EnrichStats | None = None


def _audio_files(root: Path) -> list[Path]:
    """Every audio file under `root` (Picard's own temp files and our `.part`s are not audio)."""
    if not root.is_dir():
        return []
    return sorted(p for p in root.rglob("*") if p.is_file() and p.suffix.casefold() in AUDIO_EXTENSIONS)


def _pair_saved(
    m: Manifest, ws: Workspace, fp: Fingerprinter, report: AdoptReport
) -> list[tuple[Entry, Path]]:
    """Each open entry with its copy in work/: by path first, by audio for a copy Picard renamed.

    A renamed copy is taken only when its audio matches exactly one open entry and that entry matches
    only it: two duplicates staged onto one track have the same audio, and must not trade sources.
    """
    open_entries = [e for e in m.entries if e.open]
    files = _audio_files(ws.work)
    pairs: list[tuple[Entry, Path]] = []
    claimed: set[Path] = set()
    left: list[Entry] = []
    for e in open_entries:
        p = ws.work / e.work
        if p.is_file():
            pairs.append((e, p))
            claimed.add(p)
        else:
            left.append(e)
    loose = [p for p in files if p not in claimed]
    if left and loose:
        prints: dict[Path, _Staged] = {}
        for p in loose:
            try:
                f = fp(p)
                prints[p] = _Staged(file_md5(p), f.raw, f.duration)
            except fingerprint.FingerprintError:
                continue
        fits = {e.id: [p for p, c in prints.items() if same_audio(e.staged_copy(), c)] for e in left}
        for e in left:
            found = fits[e.id]
            if len(found) == 1 and sum(found[0] in v for v in fits.values()) == 1:
                pairs.append((e, found[0]))
                claimed.add(found[0])
            elif found:
                report.ambiguous.append(e.source_path)
            else:
                report.missing.append(e.source_path)
    else:
        report.missing += [e.source_path for e in left]
    report.strays = [str(p) for p in files if p not in claimed]
    return pairs


def adopt(
    s: Session,
    workspace: Workspace,
    *,
    dry_run: bool = False,
    fp: Fingerprinter = fingerprint.compute,
    workers: int = 4,
) -> AdoptReport:
    """Put every copy saved in Picard over its source, then re-read those files and carry the decisions.

    A copy is adopted when its bytes changed since staging and it carries a recording id (Picard's; the
    release id it carries may be only airdrome's own hint), and its source still has the checkout bytes.
    The original goes to replaced/ (verified) before the source is replaced. Then `reenrich` runs on just
    those files, with each original's hash vouched to its new one so the owner's decisions follow a re-cut
    too (its audio changed, so `same_audio` alone would leave them behind). Under `dry_run` nothing is
    written, on disk or in the database.

    An entry adopted on disk whose database row still has the original's hash (the re-read of an earlier
    run rolled back) is re-read again here: only this step knows its vouched pair.
    """
    report = AdoptReport()
    m = workspace.load()
    if m is None:
        return report
    vouched = _unfinished(s, m)
    report.resumed = len(vouched)
    for e, p in _pair_saved(m, workspace, fp, report):
        saved_hash = file_md5(p)
        if saved_hash == e.staged_hash:
            report.not_saved += 1
            continue
        tags = read_tags(p)
        if not tags.recording_mbid:
            report.no_ids.append(e.source_path)
            continue
        src = Path(e.source_path)
        if not src.is_file() or file_md5(src) != e.origin_hash:
            report.changed.append(e.source_path)
            continue
        report.adopted.append(e.source_path)
        if dry_run:
            continue
        workspace.replaced.mkdir(parents=True, exist_ok=True)
        kept = workspace.replaced / f"{e.id}-{src.name}"
        _copy_verified(src, kept, e.origin_hash)  # the original is safe before the source changes
        _copy_verified(p, src, saved_hash)  # `.part` beside the source, then os.replace onto it
        e.new_hash = saved_hash
        e.replaced = kept.name
        e.adopted_at = _now()
        vouched[e.origin_hash] = saved_hash
        workspace.save(m)  # per file, before the copy goes: a crash later never forgets a replaced source
        p.unlink()  # the source now holds these exact bytes
    if vouched and not dry_run:
        sources = [Path(e.source_path) for e in m.entries if e.new_hash and vouched.get(e.origin_hash)]
        rows = select(TrackFile.id).where(TrackFile.source_path.in_(sources))
        report.enrich = reenrich(s, file_ids=list(s.scalars(rows)), vouched=vouched, workers=workers)
    return report


def _unfinished(s: Session, m: Manifest) -> dict[str, str]:
    """The vouched pairs of entries adopted on disk whose database row still has the original's hash."""
    done = [e for e in m.entries if e.new_hash is not None and e.cleaned_at is None]
    if not done:
        return {}
    rows = select(TrackFile.source_path, TrackFile.content_hash).where(
        TrackFile.source_path.in_([Path(e.source_path) for e in done])
    )
    stale = {(str(p), h) for p, h in s.execute(rows)}
    return {e.origin_hash: e.new_hash for e in done if (e.source_path, e.origin_hash) in stale and e.new_hash}


# -- clean ----------------------------------------------------------------------------------------------


@dataclass
class CleanReport:
    """What `clean` deleted (or, dry run, would delete), and what it could not prove yet."""

    deleted: list[str] = field(default_factory=list)  # replaced originals
    unproven: list[tuple[str, str]] = field(default_factory=list)  # (source path, why not)


def _unproven(s: Session, e: Entry) -> str | None:
    """Why the adopted file of `e` is not proven picked up, or None: the source, its row, its library copy."""
    src = Path(e.source_path)
    if not src.is_file() or file_md5(src) != e.new_hash:
        return "the source no longer holds the adopted bytes"
    row = s.scalars(select(TrackFile).where(TrackFile.source_path == src)).first()
    if row is None:
        return "no file row for the source: run `airdrome import` on its folder"
    if row.content_hash != e.new_hash:
        return "airdrome has not re-read it: run `airdrome maint enrich`"
    if row.library_path is not None:
        copy = settings.library_dir / row.library_path
        if not copy.is_file() or file_md5(copy) != e.new_hash:
            return "the library copy is not refreshed: run `airdrome maint enrich`"
    return None


def clean(s: Session, workspace: Workspace, *, dry_run: bool = False) -> CleanReport:
    """Delete each replaced original once its adopted file is proven picked up; the tool's only delete.

    Proof: the source holds the adopted bytes, airdrome's row for it has their hash (enrich ran) and its
    library copy, if any, has them too (refreshed). Copies still open in work/ are left alone.
    """
    report = CleanReport()
    m = workspace.load()
    if m is None:
        return report
    for e in m.entries:
        if e.replaced is None or e.cleaned_at is not None:
            continue
        why = _unproven(s, e)
        if why is not None:
            report.unproven.append((e.source_path, why))
            continue
        report.deleted.append(e.source_path)
        if not dry_run:
            (workspace.replaced / e.replaced).unlink(missing_ok=True)
            e.cleaned_at = _now()
            workspace.save(m)
    return report
