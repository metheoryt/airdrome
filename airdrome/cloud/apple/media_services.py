from datetime import datetime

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


_SKIP_PLAYLIST_TYPES = {"Smart Playlist", "Genius Mix", "Genius Playlist", "Folder"}


def _parse_dt(s: str | None) -> datetime | None:
    if not s:
        return None
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


def import_ms_track(s: Session, item: dict) -> bool:
    """Import Apple Media Services tracks. Returns whether a SourceTrack record was created."""
    source_id = str(item["Track Identifier"])

    if s.scalars(
        select(SourceTrack).where(SourceTrack.provider == Source.APPLE_MS, SourceTrack.source_id == source_id)
    ).one_or_none():
        return False

    st = SourceTrack(
        provider=Source.APPLE_MS,
        source_id=source_id,
        title=item["Title"],
        artist=item.get("Artist"),
        album=item.get("Album"),
        album_artist=item.get("Album Artist"),
        compilation=item.get("Is Part of Compilation", False),
        track_number=item.get("Track Number On Album"),
        disc_number=item.get("Disc Number Of Album"),
        year=item.get("Track Year"),
        duration_ms=item.get("Track Duration"),
        date_added=_parse_dt(item.get("Date Added To Library")),
        date_modified=_parse_dt(item.get("Last Modified Date")),
        extra={
            "track_identifier": item["Track Identifier"],
            "track_count": item.get("Track Count On Album"),
            "disc_count": item.get("Disc Count Of Album"),
            "play_count": item.get("Track Play Count"),
            "skip_count": item.get("Skip Count"),
            "release_date": item.get("Release Date"),
            "genre": item.get("Genre"),
            "audio_file_extension": item.get("Audio File Extension") or None,
            "is_purchased": bool(item.get("Is Purchased", False)),
            "purchased_track_identifier": item.get("Purchased Track Identifier") or None,
            "audio_matched_track_identifier": item.get("Audio Matched Track Identifier") or None,
        },
    )
    s.add(st)
    return True


def import_ms_playlist(s: Session, pl: dict, result: PlaylistImport | None = None) -> bool:
    """Import one Apple Media Services playlist. Returns whether a new playlist row was created.

    The export is the playlist's complete state: its members replace the stored ones, unless the stored row
    comes from a newer export, judged by the playlist's own `Playlist Items Modified Date` (then the row is
    left alone and its name added to `result.kept_newer`). A playlist without that date replaces.
    """
    container_id = pl["Container Identifier"]
    container_type = pl.get("Container Type", "")
    title = pl.get("Title", "")
    created = False

    if container_type in _SKIP_PLAYLIST_TYPES:
        return created

    item_identifiers = pl.get("Playlist Item Identifiers") or []
    source_id = str(container_id)
    modified = _parse_dt(pl.get("Playlist Items Modified Date"))
    pl_db = s.scalars(
        select(SourcePlaylist).where(
            SourcePlaylist.provider == Source.APPLE_MS, SourcePlaylist.source_id == source_id
        )
    ).one_or_none()

    if not pl_db:
        # An empty playlist is not worth a row; an emptied one that has a row is replaced below.
        if not item_identifiers:
            return created
        pl_db = SourcePlaylist(
            provider=Source.APPLE_MS,
            source_id=source_id,
            name=title,
            date_added=_parse_dt(pl.get("Added Date")),
            date_modified=modified,
            extra={
                "container_type": container_type,
                "parent_folder_identifier": pl.get("Parent Folder Identifier"),
            },
        )
        s.add(pl_db)
        created = True
    elif export_replaces(pl_db, modified):
        pl_db.name, pl_db.date_modified = title, modified
    else:
        if result is not None:
            result.kept_newer.append(pl_db.name)
        return created
    if created and result is not None:
        result.created += 1

    # Apple's "Playlist Item Identifiers" can be badly inflated: an export was seen
    # listing 36,797 identifiers for a 206-track playlist (each early track repeated up
    # to 384x, a doubling artifact of Apple concatenating version snapshots). Dedup by
    # first occurrence — keeps order, kills the corruption. This loses any intentional
    # in-playlist repeat, but those are indistinguishable from the corruption and absent
    # in practice. `replace_members` keeps each track once, at its first place.
    member_source_ids = [str(i) for i in item_identifiers]
    ms_tracks = s.scalars(
        select(SourceTrack).where(
            SourceTrack.provider == Source.APPLE_MS, SourceTrack.source_id.in_(set(member_source_ids))
        )
    )
    ms_tracks_by_source_id = {t.source_id: t for t in ms_tracks}
    # A track the playlist references but the library lacks is skipped.
    members = [st for sid in member_source_ids if (st := ms_tracks_by_source_id.get(sid)) is not None]
    replace_members(pl_db, members)
    s.flush()

    return created
