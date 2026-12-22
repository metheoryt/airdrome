import csv
import io
import plistlib
import zipfile
from collections.abc import Iterable
from functools import cached_property
from pathlib import Path
from typing import ClassVar

from rich.markup import escape
from sqlalchemy.orm import Session

from airdrome.cloud.apple.media_services import import_ms_playlist, import_ms_track
from airdrome.cloud.apple.package import AppleMediaServicesPackage
from airdrome.cloud.apple.scrobbles import AppleScrobbleParser
from airdrome.cloud.apple.xml_library import do_import_playlists, do_import_tracks, export_date
from airdrome.cloud.lastfm import LastFMScrobbleParser
from airdrome.cloud.listenbrainz import ListenBrainzScrobbleParser
from airdrome.cloud.sources import PlaylistImport
from airdrome.cloud.spotify import library as spotify
from airdrome.console import console, make_import_progress, make_progress
from airdrome.library.dates import earliest_files, lower_date_added
from airdrome.library.scan import (
    SKIPPED,
    Candidate,
    ImportOutcome,
    classify,
    library_context,
    lower_copies_date,
)
from airdrome.library.tags import AUDIO_EXTENSIONS
from airdrome.scrobbles.parser import ScrobbleParser

from .base import DataKind, Importer


_MS_SIGNATURES = ("Apple Music Library Tracks", "Apple Music Play Activity")


def _done(kind: str, detail: str) -> None:
    """Persistent one-line summary printed after a phase's (transient) progress bar."""
    console.print(f"  [bold green]{kind:<9}[/bold green] {detail}")


def _member_names(path: Path, limit: int = 10_000) -> list[str]:
    """Inner entry names for a zip, or shallow file names for a directory tree."""
    if path.is_file() and zipfile.is_zipfile(path):
        with zipfile.ZipFile(path) as z:
            return z.namelist()
    if path.is_dir():
        names = []
        for i, p in enumerate(path.rglob("*")):
            if i >= limit:
                break
            names.append(p.name)
        return names
    return []


def _zip_contains_signature(zf: zipfile.ZipFile, signatures: Iterable[str], depth: int) -> bool:
    """Whether any entry name contains a signature, descending into nested zips.

    Apple's Media Services export buries the activity files inside a nested
    `Apple_Media_Services.zip` (the layout/depth varies between exports), so a
    shallow namelist check misses them. Matches short-circuit before leaf zips
    are read.
    """
    if any(sig in name for name in zf.namelist() for sig in signatures):
        return True
    if depth <= 0:
        return False
    for name in zf.namelist():
        if not name.lower().endswith(".zip"):
            continue
        try:
            with zipfile.ZipFile(io.BytesIO(zf.read(name))) as nested:
                if _zip_contains_signature(nested, signatures, depth - 1):
                    return True
        except zipfile.BadZipFile, OSError, KeyError:
            continue
    return False


class _ScrobbleImporter(Importer):
    """Shared base for sources that only carry play history; delegates to a ScrobbleParser."""

    provides = DataKind.SCROBBLES
    parser_cls: ClassVar[type[ScrobbleParser]]

    def import_scrobbles(self, s: Session) -> None:
        stats = self.parser_cls(self.path).import_aliases_scrobbles(s)
        _done(
            "Scrobbles",
            f"[green]{stats.scrobbles_created}[/green] new "
            f"[dim]({stats.scrobbles_ignored} already known)[/dim]",
        )
        console.print(
            f"    [dim]aliases: {stats.aliases_created} new, "
            f"{stats.aliases_ignored} matched, {stats.aliases_skipped} skipped[/dim]"
        )


class AppleXmlImporter(Importer):
    name = "apple_xml"
    label = "Apple iTunes XML"
    provides = DataKind.TRACKS | DataKind.PLAYLISTS

    @classmethod
    def detect(cls, path: Path) -> bool:
        if not path.is_file() or path.suffix.lower() != ".xml":
            return False
        try:
            with open(path, "rb") as f:
                head = f.read(512).lstrip().lower()
        except OSError:
            return False
        return head.startswith(b"<?xml") and b"plist" in head

    @cached_property
    def _plist(self) -> dict:
        with open(self.path, "rb") as f:
            return plistlib.load(f)

    def import_tracks(self, s: Session) -> None:
        tracks_data = self._plist["Tracks"]
        with make_import_progress(transient=True) as progress:
            task = progress.add_task("Tracks", total=len(tracks_data), created=0, updated=0)
            result = do_import_tracks(
                s, tracks_data, exported=export_date(self._plist), progress=progress, task_id=task
            )
        _done("Tracks", result.summary())

    def import_playlists(self, s: Session) -> None:
        playlists_data = self._plist["Playlists"]
        with make_progress(transient=True) as progress:
            task = progress.add_task("Playlists", total=len(playlists_data))
            result = do_import_playlists(
                s,
                playlists_data,
                self._plist["Tracks"],
                exported=export_date(self._plist),
                progress=progress,
                task_id=task,
            )
        _done("Playlists", result.summary())


class AppleMsImporter(_ScrobbleImporter):
    name = "apple_ms"
    label = "Apple Media Services"
    provides = DataKind.TRACKS | DataKind.PLAYLISTS | DataKind.SCROBBLES
    parser_cls = AppleScrobbleParser

    @classmethod
    def detect(cls, path: Path) -> bool:
        if path.is_dir():
            return any(sig in p.name for p in path.rglob("*") for sig in _MS_SIGNATURES)
        if path.is_file() and zipfile.is_zipfile(path):
            with zipfile.ZipFile(path) as z:
                return _zip_contains_signature(z, _MS_SIGNATURES, depth=2)
        return False

    @cached_property
    def _package(self) -> AppleMediaServicesPackage:
        return AppleMediaServicesPackage(self.path)

    def import_tracks(self, s: Session) -> None:
        items = self._package.load_tracks()
        created = 0
        with make_import_progress(transient=True) as progress:
            task = progress.add_task("Tracks", total=len(items), created=0, updated=0)
            for item in items:
                if import_ms_track(s, item):
                    created += 1
                    if created % 100 == 0:
                        s.flush()
                progress.update(task, advance=1, created=created)
        s.flush()
        _done("Tracks", f"[green]{created}[/green] new")

    def import_playlists(self, s: Session) -> None:
        items = self._package.load_playlists()
        result = PlaylistImport()
        with make_progress(transient=True) as progress:
            task = progress.add_task("Playlists", total=len(items))
            for pl in items:
                import_ms_playlist(s, pl, result)
                progress.advance(task)
        _done("Playlists", result.summary())


class SpotifyImporter(Importer):
    """The Spotify account-data export: saved tracks plus playlists (`cloud/spotify/library.py`).

    Streaming history is not read (Last.fm and ListenBrainz carry the plays), so a folder of
    `StreamingHistory*.json` alone is not a Spotify source, `--as spotify` included.
    """

    name = "spotify"
    label = "Spotify"
    provides = DataKind.TRACKS | DataKind.PLAYLISTS
    forced_needs_detect = True

    @classmethod
    def detect(cls, path: Path) -> bool:
        """A zip or folder holding `YourLibrary.json` or a `Playlist*.json`."""
        try:
            return spotify.has_library_files(path)
        except OSError, zipfile.BadZipFile:
            return False

    @cached_property
    def _export(self) -> spotify.SpotifyExport:
        """The export, read once for both kinds."""
        return spotify.load_export(self.path)

    def import_tracks(self, s: Session) -> None:
        """Every saved or playlisted track as a Spotify `SourceTrack`."""
        created = spotify.import_tracks(s, self._export)
        _done("Tracks", f"[green]{created}[/green] new")

    def import_playlists(self, s: Session) -> None:
        """Liked Songs and every playlist as Spotify `SourcePlaylist`s; skipped items are counted."""
        export = self._export
        result = spotify.import_playlists(s, export)
        skipped = ""
        if export.local_skipped or export.other_skipped:
            skipped = (
                f" [dim]({export.local_skipped} local file(s), "
                f"{export.other_skipped} other item(s) skipped)[/dim]"
            )
        _done("Playlists", f"{result.summary()}{skipped}")


class ListenBrainzImporter(_ScrobbleImporter):
    name = "listenbrainz"
    label = "ListenBrainz"
    parser_cls = ListenBrainzScrobbleParser

    @classmethod
    def detect(cls, path: Path) -> bool:
        return any(n.endswith(".jsonl") for n in _member_names(path))


class LastFmImporter(_ScrobbleImporter):
    name = "lastfm"
    label = "Last.fm"
    parser_cls = LastFMScrobbleParser

    @classmethod
    def detect(cls, path: Path) -> bool:
        # Last.fm CSV export: headerless artist,album,track,date rows.
        if not path.is_file() or path.suffix.lower() != ".csv":
            return False
        try:
            with open(path, newline="", encoding="utf-8") as f:
                for row in csv.reader(f):
                    return len(row) >= 4
        except OSError:
            return False
        return False


def _report_line(c: Candidate) -> str:
    """One report line: outcome, artist — title, and the copy count.

    Loose files are often untagged, so a blank tag falls back to the matched library track's, then
    (title only) to the file name.
    """
    canon = c.group_canon
    artist = c.tags.artist or (canon.artist if canon else None)
    title = c.tags.title or (canon.title if canon else None) or c.best.name
    copies = f"  [dim]\\[{len(c.paths)} copies][/dim]" if len(c.paths) > 1 else ""
    why = f"  [dim]({c.reason.value})[/dim]" if c.reason else ""
    return f"  {c.outcome.value:<7}  {escape(artist or '?')} — {escape(title)}{copies}{why}"


class MusicFolderImporter(Importer):
    name = "folder"
    label = "Music folder"
    provides = DataKind.TRACKS

    def __init__(self, path: Path, *more: Path) -> None:
        """Import `path` and any `more` folders as one batch, so repeats across them collapse."""
        super().__init__(path)
        self.roots = [path, *more]

    @classmethod
    def detect(cls, path: Path) -> bool:
        if not path.is_dir():
            return False
        return any(p.suffix.lower() in AUDIO_EXTENSIONS for p in path.rglob("*") if p.is_file())

    def import_tracks(self, s: Session) -> None:
        """Classify every copy against the library, report it, import what is not `SKIPPED`; bind nothing.

        One rule for every folder, an empty library included (docs/model.md, *Folder import*).
        `land` binds the imported files: there an export's paths (the Apple path rung) are in view, which
        binding here, before the export is landed, would miss — making tag-keyed duplicates of its tracks.
        """
        candidates = classify(s, self.roots, ctx=library_context(s))
        # The report comes before any write, so `-n` (which only rolls back) prints the same thing.
        for c in candidates:
            console.print(_report_line(c))

        to_import = untagged = 0
        for c in candidates:
            # A skipped copy is still date-added evidence, and it is stored nowhere else.
            evidence = earliest_files(c.paths)
            if c.outcome in SKIPPED or c.in_library:
                if c.group_canon is not None:
                    lower_date_added(c.group_canon, evidence)
                elif c.match is not None:  # the same as a file imported earlier, not yet landed
                    lower_copies_date(c.match, evidence)
                continue
            # The copies not imported beside it date the file's track once `land` binds it (`copies_date`).
            s.add(c.to_trackfile())
            if c.group_canon is not None:
                lower_date_added(c.group_canon, evidence)
            if c.outcome is ImportOutcome.NEW and c.group_canon is None and not (c.tags.title or "").strip():
                # No rung matched and there is no title to make a Track from (R4): `land` cannot bind it.
                untagged += 1
            to_import += 1
        s.flush()

        counts = {v: sum(c.outcome is v for c in candidates) for v in ImportOutcome}
        removed = f", {n} removed by you" if (n := counts[ImportOutcome.REMOVED]) else ""
        _done(
            "Files",
            f"[green]{counts[ImportOutcome.NEW]}[/green] new, {counts[ImportOutcome.UPGRADE]} upgrade, "
            f"[yellow]{counts[ImportOutcome.UNSURE]} unsure[/yellow], "
            # Mode-neutral wording: under -n the same line prints, and the session is rolled back.
            f"[dim]{counts[ImportOutcome.HAVE]} have{removed}[/dim] — "
            f"{to_import} file(s) to import; `land` binds them",
        )
        if counts[ImportOutcome.UNSURE]:
            console.print(
                f"  [yellow]{counts[ImportOutcome.UNSURE]} unsure:[/yellow] "
                "kept beside the library's copy, never main until you decide — "
                "`review_pairs` lists them after `land`"
            )
        if untagged:
            console.print(
                f"  [yellow]{untagged} new file(s) have no tags:[/yellow] `land` cannot bind them — "
                "tag them, then `maint enrich` + `land`"
            )
