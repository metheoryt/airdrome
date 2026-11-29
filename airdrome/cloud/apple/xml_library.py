from dataclasses import dataclass
from datetime import UTC, datetime

from rich.progress import Progress, TaskID
from sqlalchemy import select
from sqlalchemy.orm import Session

from airdrome.cloud.sources import (
    PlaylistImport,
    SourcePlaylist,
    SourceTrack,
    export_replaces,
    replace_members,
)
from airdrome.enums import Source

from .schemas import ApplePlaylistImport


# Maps Apple's iTunes-XML keys to SourceTrack column names; unmapped/non-column targets
# (apple_music, location, kind, sort_*, …) are preserved in SourceTrack.extra.
_TRACK_ALIAS_MAP = {
    "Track ID": "apple_track_id",
    "Name": "title",
    "Album": "album",
    "Artist": "artist",
    "Album Artist": "album_artist",
    "Apple Music": "apple_music",
    "Compilation": "compilation",
    "Track Number": "track_number",
    "Disc Number": "disc_number",
    "Year": "year",
    "Release Date": "release_date",
    "Loved": "loved",
    "Favorited": "favorited",
    "Rating": "rating",
    "Rating Computed": "rating_computed",
    "Album Loved": "album_loved",
    "Album Rating": "album_rating",
    "Album Rating Computed": "album_rating_computed",
    "Date Added": "date_added",
    "Date Modified": "date_modified",
    "Play Date UTC": "play_date_utc",
    "Play Date": "play_date",
    "Total Time": "duration_ms",
    "Size": "size",
    "Track Type": "track_type",
    "Persistent ID": "persistent_id",
    "Kind": "kind",
    "Grouping": "grouping",
    "Genre": "genre",
    "Location": "location",
    "Bit Rate": "bit_rate",
    "Sample Rate": "sample_rate",
    "BPM": "bpm",
    "Normalization": "normalization",
    "Volume Adjustment": "volume_adjustment",
    "Play Count": "play_count",
    "Skip Count": "skip_count",
    "Skip Date": "skip_date",
    "Disliked": "disliked",
    "Comments": "comments",
    "Sort Name": "sort_name",
    "Sort Artist": "sort_artist",
    "Sort Album Artist": "sort_album_artist",
    "Sort Album": "sort_album",
    "Sort Composer": "sort_composer",
    "Work": "work",
    "Composer": "composer",
    "Movement Name": "movement_name",
    "Movement Count": "movement_count",
    "Disc Count": "disc_count",
    "Track Count": "track_count",
    "Artwork Count": "artwork_count",
    "File Folder Count": "file_folder_count",
    "Library Folder Count": "library_folder_count",
    "Protected": "protected",
    "Music Video": "music_video",
    "Has Video": "has_video",
    "Part Of Gapless Album": "part_of_gapless_album",
    "Playlist Only": "playlist_only",
    "Purchased": "purchased",
    "Matched": "matched",
    "Explicit": "explicit",
    "Clean": "clean",
    "HD": "hd",
}


@dataclass
class TrackImport:
    """What one export's track import did: rows created, rows updated, tracks skipped for want of a key."""

    created: int = 0
    updated: int = 0
    skipped: int = 0
    """Tracks with no persistent id: nothing stable to key them by (never seen in a real export)."""

    def summary(self) -> str:
        """The import summary's detail: rows created and updated, then the skipped tracks, if any."""
        line = f"[green]{self.created}[/green] new, {self.updated} updated"
        if self.skipped:
            line += f", {self.skipped} skipped (no persistent id)"
        return line


# Where a track row records the export it was last written from (the plist's `Date`), in `extra`.
_EXPORT_DATE = "export_date"


def do_import_tracks(
    s: Session,
    tracks_data: dict,
    *,
    exported: datetime | None = None,
    progress: Progress | None = None,
    task_id: TaskID | None = None,
) -> TrackImport:
    """
    Import Apple Music tracks into the database: one `SourceTrack` per persistent id.

    The key is the track's `Persistent ID`, not its `Track ID`, which iTunes renumbers between exports (#42).
    A track already stored is updated from the export, unless the stored row comes from a newer export
    (`exported` is the plist's `Date`; an undated side updates), the rule `export_replaces` applies to
    playlists. The row keeps its id and its canonical track.

    Testable directly — no session creation, no progress output.
    """
    result = TrackImport()
    stored = _tracks_by_persistent_id(s, tracks_data)
    for data in tracks_data.values():
        pid = data.get("Persistent ID")
        if not pid:
            result.skipped += 1
        elif (st := stored.get(pid)) is None:
            st = SourceTrack.from_raw(Source.APPLE_XML, pid, data, alias_map=_TRACK_ALIAS_MAP)
            _stamp(st, exported)
            s.add(st)
            stored[pid] = st
            result.created += 1
        elif _export_updates(st, exported):
            structured, extra = SourceTrack.split_raw(data, alias_map=_TRACK_ALIAS_MAP)
            # Every structured column is rewritten, so a field the newer export dropped becomes NULL (or its
            # default), as `from_raw` would have built it.
            for column in SourceTrack._structured_keys():
                default = SourceTrack.__table__.columns[column].default
                setattr(st, column, structured.get(column, default.arg if default is not None else None))
            st.extra = extra
            _stamp(st, exported)
            result.updated += 1

        if progress is not None:
            progress.update(task_id, advance=1, created=result.created, updated=result.updated)

    s.flush()
    return result


def _stamp(st: SourceTrack, exported: datetime | None) -> None:
    """Record on `st` the export it was written from; an undated export leaves no date."""
    if exported is not None:
        st.extra = {**st.extra, _EXPORT_DATE: exported.isoformat()}


def _export_updates(st: SourceTrack, exported: datetime | None) -> bool:
    """Whether an export dated `exported` may update `st`: not when the row is from a newer export."""
    stored = st.extra.get(_EXPORT_DATE)
    return exported is None or stored is None or exported >= datetime.fromisoformat(stored)


def do_import_playlists(
    s: Session,
    playlists_data: list,
    tracks_data: dict,
    *,
    exported: datetime | None = None,
    progress: Progress | None = None,
    task_id: TaskID | None = None,
) -> PlaylistImport:
    """
    Import Apple Music playlists into the database: what was created, and what a newer export kept.

    The export is each playlist's complete state: its members replace the stored ones, unless the stored row
    comes from a newer export (`exported` is the plist's `Date`; XML playlists carry no date of their own).
    `tracks_data` is the same export's `Tracks`: an item's `Track ID` is renumbered between exports, so it
    is resolved to the track's persistent id there, and the stored row found by that.

    Testable directly — no session creation, no progress output.
    """
    result = PlaylistImport()
    by_persistent = _tracks_by_persistent_id(s, tracks_data)
    persistent_of = {str(d["Track ID"]): d.get("Persistent ID") for d in tracks_data.values()}
    for pl in playlists_data:
        pl_import = ApplePlaylistImport(**pl)

        if progress is not None:
            progress.update(task_id, description=pl_import.name)

        # Skip smart playlists and iTunes' internal Library/Music containers.
        if pl_import.smart_info or pl_import.master or pl_import.music:
            if progress is not None:
                progress.advance(task_id)
            continue

        pl_db = s.scalars(
            select(SourcePlaylist).where(
                SourcePlaylist.provider == Source.APPLE_XML,
                SourcePlaylist.source_id == pl_import.persistent_id,
            )
        ).one_or_none()
        if not pl_db:
            dump = pl_import.model_dump(exclude={"smart_info", "smart_criteria", "items"})
            pl_db = SourcePlaylist(
                provider=Source.APPLE_XML,
                source_id=dump.pop("persistent_id"),
                name=dump.pop("name"),
                description=dump.pop("description") or None,
                folder=dump.pop("folder"),
                extra=dump,  # master, music, and the rest preserved here
                date_modified=exported,
            )
            s.add(pl_db)
            result.created += 1
        elif export_replaces(pl_db, exported):
            # A playlist renamed in Apple keeps its persistent id: the newer export names it.
            pl_db.name, pl_db.description = pl_import.name, pl_import.description or None
            pl_db.date_modified = exported
        else:
            result.kept_newer.append(pl_db.name)
            if progress is not None:
                progress.advance(task_id)
            continue

        # An item whose track was not imported (`--no-tracks`, or a track row the export lacks) is skipped.
        members: list[SourceTrack] = []
        for item in pl_import.items:
            pid = persistent_of.get(str(item.apple_track_id))
            if pid and (st := by_persistent.get(pid)) is not None:
                members.append(st)
        replace_members(pl_db, members)
        s.flush()

        if progress is not None:
            progress.advance(task_id)

    return result


def _tracks_by_persistent_id(s: Session, tracks_data: dict) -> dict[str, SourceTrack]:
    """The stored Apple XML track of each persistent id the export lists (its `source_id`)."""
    pids = [pid for d in tracks_data.values() if (pid := d.get("Persistent ID"))]
    if not pids:
        return {}
    rows = s.scalars(
        select(SourceTrack).where(SourceTrack.provider == Source.APPLE_XML, SourceTrack.source_id.in_(pids))
    )
    return {st.source_id: st for st in rows}


def export_date(plist: dict) -> datetime | None:
    """The plist's `Date` header (when the library was exported) as aware UTC; None when absent."""
    value = plist.get("Date")
    if not isinstance(value, datetime):
        return None
    # plistlib reads a <date> as a naive datetime in UTC.
    return value if value.tzinfo else value.replace(tzinfo=UTC)
