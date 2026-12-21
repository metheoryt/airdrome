from datetime import datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from airdrome.cloud.sources import PlaylistImport, SourcePlaylist, SourceTrack, store_copy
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
    """Import one Apple Media Services playlist. Returns whether the playlist was not stored before.

    The export's copy is stored beside the earlier ones (`store_copy`), dated by the playlist's own
    `Playlist Items Modified Date`; `result` counts what happened.
    """
    result = result if result is not None else PlaylistImport()
    if pl.get("Container Type", "") in _SKIP_PLAYLIST_TYPES:
        return False

    item_identifiers = pl.get("Playlist Item Identifiers") or []
    source_id = str(pl["Container Identifier"])
    if not item_identifiers:
        # An empty playlist is not worth a row, but an emptied one is: its empty copy is the current one.
        known = select(SourcePlaylist.id).filter_by(provider=Source.APPLE_MS, source_id=source_id)
        if s.scalars(known.limit(1)).first() is None:
            return False

    # Apple's "Playlist Item Identifiers" can be badly inflated: an export was seen
    # listing 36,797 identifiers for a 206-track playlist (each early track repeated up
    # to 384x, a doubling artifact of Apple concatenating version snapshots). Dedup by
    # first occurrence — keeps order, kills the corruption. This loses any intentional
    # in-playlist repeat, but those are indistinguishable from the corruption and absent
    # in practice. `store_copy` keeps each track once, at its first place.
    member_source_ids = [str(i) for i in item_identifiers]
    ms_tracks = s.scalars(
        select(SourceTrack).where(
            SourceTrack.provider == Source.APPLE_MS, SourceTrack.source_id.in_(set(member_source_ids))
        )
    )
    ms_tracks_by_source_id = {t.source_id: t for t in ms_tracks}
    # A track the playlist references but the library lacks is skipped.
    members = [st for sid in member_source_ids if (st := ms_tracks_by_source_id.get(sid)) is not None]
    copy = SourcePlaylist(
        provider=Source.APPLE_MS,
        source_id=source_id,
        name=pl.get("Title", ""),
        date_added=_parse_dt(pl.get("Added Date")),
        date_modified=_parse_dt(pl.get("Playlist Items Modified Date")),
        extra={
            "container_type": pl.get("Container Type", ""),
            "parent_folder_identifier": pl.get("Parent Folder Identifier"),
        },
    )
    before = result.created
    store_copy(s, copy, members, result)
    return result.created > before
