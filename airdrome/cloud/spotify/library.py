"""Spotify account-data export: saved tracks (`YourLibrary.json`) and playlists (`Playlist*.json`).

The export ("Download your data", account data) is a zip, or the folder it unpacks to. Field mapping:

- `YourLibrary.json` `tracks[]` = `{artist, album, track, uri}`: the saved ("liked") tracks, no dates.
  Each becomes a `SourceTrack(provider=SPOTIFY, source_id=uri)`, and together they are one synthetic
  playlist, "Liked Songs" (`source_id="liked"`), in file order.
- `Playlist*.json` `playlists[]` = `{name, lastModifiedDate, collaborators, items, numberOfFollowers}`;
  an item is `{track: {trackName, artistName, albumName, trackUri}, addedDate}`, or `{localTrack: {uri}}`
  for a file the Spotify app played from disk (skipped and counted: it names no Spotify track). The export
  carries no playlist id and cannot tell an own playlist from a followed one, so every playlist comes in
  and the owner's pick (`playlists import` / `follow`) decides. A playlist is its name: its `source_id` is
  its name key, and two playlists of one name are one row.

No duration and no album artist anywhere. The account's streaming history (`StreamingHistory*.json`) is
not read: play history comes from Last.fm and ListenBrainz.
"""

import json
import re
import zipfile
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from pathlib import Path, PurePosixPath

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from airdrome.cloud.sources import SourcePlaylist, SourcePlaylistTrack, SourceTrack
from airdrome.enums import Source
from airdrome.models import playlist_key


LIBRARY_FILE = "YourLibrary.json"
_PLAYLIST_FILE = re.compile(r"^Playlist\d*\.json$")
LIKED_ID = "liked"
LIKED_NAME = "Liked Songs"
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


def is_library_file(name: str) -> bool:
    """Whether a file name (any directory) is one of the export's library files."""
    base = PurePosixPath(name).name
    return base == LIBRARY_FILE or bool(_PLAYLIST_FILE.match(base))


@dataclass(frozen=True)
class SpotifyTrack:
    """One Spotify track as the export names it."""

    uri: str
    title: str
    artist: str | None
    album: str | None


@dataclass
class SpotifyPlaylist:
    """One playlist of the export, its tracks in file order (repeats kept as listed)."""

    name: str
    modified: datetime | None
    tracks: list[SpotifyTrack] = field(default_factory=list)
    added: dict[str, datetime] = field(default_factory=dict)
    """Track uri -> the earliest `addedDate` it carries in this playlist."""


@dataclass
class SpotifyExport:
    """Everything the importer reads from one export."""

    liked: list[SpotifyTrack] = field(default_factory=list)
    playlists: list[SpotifyPlaylist] = field(default_factory=list)
    local_skipped: int = 0
    """Playlist items that point at a local file (`localTrack`), not at a Spotify track."""
    other_skipped: int = 0
    """Playlist items with neither a track nor a local file (an episode, an empty slot)."""


def _date(value: object) -> datetime | None:
    """A `YYYY-MM-DD` export date as midnight UTC; None when absent or unparsable."""
    if not isinstance(value, str):
        return None
    try:
        d = date.fromisoformat(value[:10])
    except ValueError:
        return None
    return datetime(d.year, d.month, d.day, tzinfo=UTC)


def _blank_to_none(value: object) -> str | None:
    """A string field, None when missing or blank."""
    return value if isinstance(value, str) and value.strip() else None


def _read_files(path: Path) -> list[tuple[str, dict]]:
    """Every library file under `path` (zip or folder) as (name, parsed JSON), sorted by name."""
    found: list[tuple[str, dict]] = []
    if path.is_file() and zipfile.is_zipfile(path):
        with zipfile.ZipFile(path) as z:
            for name in sorted(z.namelist()):
                if is_library_file(name):
                    with z.open(name) as f:
                        found.append((name, json.load(f)))
    elif path.is_dir():
        for p in sorted(path.rglob("*.json")):
            if is_library_file(p.name):
                found.append((str(p), json.loads(p.read_text(encoding="utf-8"))))
    return found


def _library_tracks(data: dict) -> list[SpotifyTrack]:
    """`YourLibrary.json` saved tracks with a uri and a title, file order."""
    out = []
    for t in data.get("tracks") or []:
        uri, title = _blank_to_none(t.get("uri")), _blank_to_none(t.get("track"))
        if uri and title:
            out.append(
                SpotifyTrack(uri, title, _blank_to_none(t.get("artist")), _blank_to_none(t.get("album")))
            )
    return out


def _playlist(raw: dict, export: SpotifyExport) -> SpotifyPlaylist | None:
    """One `Playlist*.json` entry; counts the items it skips on `export`. None for a nameless one."""
    name = _blank_to_none(raw.get("name"))
    if name is None:
        return None
    pl = SpotifyPlaylist(name=name, modified=_date(raw.get("lastModifiedDate")))
    for item in raw.get("items") or []:
        t = item.get("track")
        if not t:
            if item.get("localTrack"):
                export.local_skipped += 1
            else:
                export.other_skipped += 1
            continue
        uri, title = _blank_to_none(t.get("trackUri")), _blank_to_none(t.get("trackName"))
        if not (uri and title):
            export.other_skipped += 1
            continue
        pl.tracks.append(
            SpotifyTrack(uri, title, _blank_to_none(t.get("artistName")), _blank_to_none(t.get("albumName")))
        )
        added = _date(item.get("addedDate"))
        if added is not None and (uri not in pl.added or added < pl.added[uri]):
            pl.added[uri] = added
    return pl


def load_export(path: Path) -> SpotifyExport:
    """Read the saved tracks and playlists of the export at `path` (a zip or a folder)."""
    export = SpotifyExport()
    for name, data in _read_files(path):
        if PurePosixPath(name).name == LIBRARY_FILE:
            export.liked.extend(_library_tracks(data))
        else:
            for raw in data.get("playlists") or []:
                if (pl := _playlist(raw, export)) is not None:
                    export.playlists.append(pl)
    return export


def import_tracks(s: Session, export: SpotifyExport) -> int:
    """Store every saved or playlisted track as a Spotify `SourceTrack`; returns the rows created.

    Tracks of playlists are library too (`wanted` reads them). The first listing of a uri names the row; its
    date added is the earliest `addedDate` any playlist gives it, lowered on a re-import, never raised.
    """
    tracks: dict[str, SpotifyTrack] = {}
    added: dict[str, datetime] = {}
    for t in export.liked:
        tracks.setdefault(t.uri, t)
    for pl in export.playlists:
        for t in pl.tracks:
            tracks.setdefault(t.uri, t)
        for uri, at in pl.added.items():
            if uri not in added or at < added[uri]:
                added[uri] = at

    existing = {
        st.source_id: st
        for st in s.scalars(select(SourceTrack).where(SourceTrack.provider == Source.SPOTIFY))
    }
    created = 0
    for uri, t in tracks.items():
        st = existing.get(uri)
        at = added.get(uri)
        if st is None:
            s.add(
                SourceTrack(
                    provider=Source.SPOTIFY,
                    source_id=uri,
                    title=t.title,
                    artist=t.artist,
                    album=t.album,
                    date_added=at,
                )
            )
            created += 1
        elif at is not None and (st.date_added is None or at < st.date_added):
            st.date_added = at
    s.flush()
    return created


def _members(pl: SourcePlaylist, uris: list[str], by_uri: dict[str, SourceTrack]) -> None:
    """Replace `pl`'s members with `uris` in order, each once (a repeat keeps its first place)."""
    pl.members.clear()
    seen: set[str] = set()
    for uri in uris:
        st = by_uri.get(uri)
        if st is None or uri in seen:  # its track was not imported (`--no-tracks`)
            continue
        seen.add(uri)
        pl.members.append(SourcePlaylistTrack(track=st, position=len(seen)))


def _upsert(s: Session, source_id: str, name: str, modified: datetime | None) -> SourcePlaylist | None:
    """The playlist row to fill, created if missing; None when the stored one is newer than this export.

    The export is a complete statement of a playlist, so its members replace the stored ones (a track the
    owner removed in Spotify leaves the row, which a mirror relies on), unless an older export is imported
    after a newer one.
    """
    row = s.scalars(
        select(SourcePlaylist).where(
            SourcePlaylist.provider == Source.SPOTIFY, SourcePlaylist.source_id == source_id
        )
    ).one_or_none()
    if row is None:
        row = SourcePlaylist(provider=Source.SPOTIFY, source_id=source_id, name=name, date_modified=modified)
        s.add(row)
        return row
    if modified is not None and row.date_modified is not None and modified < row.date_modified:
        return None
    row.name, row.date_modified = name, modified
    return row


def import_playlists(s: Session, export: SpotifyExport) -> int:
    """Store the export's playlists and "Liked Songs" as Spotify `SourcePlaylist`s; returns the rows created.

    Same-name playlists (case and surrounding spaces ignored) are one row, the newest one's name leading and
    the others' tracks appended once each.
    """
    by_uri = {
        st.source_id: st
        for st in s.scalars(select(SourceTrack).where(SourceTrack.provider == Source.SPOTIFY))
    }
    before = s.scalar(
        select(func.count()).select_from(SourcePlaylist).where(SourcePlaylist.provider == Source.SPOTIFY)
    )

    if export.liked:
        row = _upsert(s, LIKED_ID, LIKED_NAME, None)
        if row is not None:
            _members(row, [t.uri for t in export.liked], by_uri)

    groups: dict[str, list[SpotifyPlaylist]] = {}
    # Newest first, undated last; `sorted` is stable, so file order breaks ties.
    newest = sorted(export.playlists, key=lambda p: (p.modified is None, -(p.modified or _EPOCH).timestamp()))
    for pl in newest:
        groups.setdefault(playlist_key(pl.name), []).append(pl)
    for key, group in groups.items():
        modified = max((p.modified for p in group if p.modified), default=None)
        row = _upsert(s, key, group[0].name, modified)
        if row is not None:
            _members(row, [t.uri for p in group for t in p.tracks], by_uri)
    s.flush()
    after = s.scalar(
        select(func.count()).select_from(SourcePlaylist).where(SourcePlaylist.provider == Source.SPOTIFY)
    )
    return (after or 0) - (before or 0)


def has_library_files(path: Path) -> bool:
    """Whether `path` (a zip or a folder) holds `YourLibrary.json` or a `Playlist*.json`."""
    if path.is_file() and zipfile.is_zipfile(path):
        with zipfile.ZipFile(path) as z:
            return any(is_library_file(n) for n in z.namelist())
    if path.is_dir():
        return any(is_library_file(p.name) for p in path.rglob("*.json"))
    return False
