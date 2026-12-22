"""A streaming service's imported playlists, read as one read-only source per service.

Its "current state" is the current copy of each playlist its exports brought (`cloud.sources.current_copies`,
#94); older copies are kept, never read here. A mirror is keyed by *service*, so one reader spans every export
provider of it: `apple` reads both Apple exports (iTunes XML and Media Services).

A playlist is its name, and a build reads its **newest** copy alone (docs/model.md *Source playlist*, #43):
the latest `date_modified` across providers, an undated one after every dated one, on a tie the provider
order (iTunes XML first), then the playlist first imported. The XML's date is its export date, never earlier
than the edits it holds, so comparing it with Media Services' per-playlist date still picks the newer
content.
"""

from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from airdrome.cloud.sources import SourcePlaylist, SourcePlaylistTrack, current_copies
from airdrome.enums import Source
from airdrome.library.unify import newest_first
from airdrome.models import Track, playlist_key


# Every streaming service airdrome reads playlists from, with its export providers in reading order.
SERVICE_PROVIDERS: dict[str, tuple[Source, ...]] = {
    "apple": (Source.APPLE_XML, Source.APPLE_MS),
    "spotify": (Source.SPOTIFY,),
}


@dataclass(frozen=True)
class SourcePlaylistView:
    """One service's playlist of one name, as its newest copy lists it."""

    service: str
    name_key: str
    name: str
    track_ids: tuple[int | None, ...]
    """Each entry's canonical track in order, None for one not landed yet."""


def current_playlists(s: Session, service: str | None = None) -> list[SourcePlaylist]:
    """The current copy of every playlist the exports of `service` (else every streaming service) list.

    Folders are left out.
    """
    services = SERVICE_PROVIDERS if service is None else (service,)
    providers = [p for name in services for p in SERVICE_PROVIDERS[name]]
    return current_copies(
        s.scalars(
            select(SourcePlaylist).where(SourcePlaylist.provider.in_(providers), ~SourcePlaylist.folder)
        )
    )


class SourcePlaylistRemote:
    """The playlists one streaming service's imports hold, by name key. Read once per instance."""

    def __init__(self, session: Session, service: str) -> None:
        """Read `service`'s playlists from `session`; ValueError for a service with no playlists."""
        if service not in SERVICE_PROVIDERS:
            raise ValueError(f"not a playlist source: {service!r} (one of {', '.join(SERVICE_PROVIDERS)})")
        self._s = session
        self.service = service
        self._views: dict[str, SourcePlaylistView] | None = None

    def _canon(self, rows: list[SourcePlaylist]) -> dict[int, int]:
        """`Track.id` -> its canon's id (itself for a canon), for every track the rows' members bound to."""
        ids = {m.track.track_id for pl in rows for m in pl.members if m.track.track_id is not None}
        if not ids:
            return {}
        pairs = self._s.execute(select(Track.id, Track.canon_id).where(Track.id.in_(ids)))
        return {tid: canon or tid for tid, canon in pairs}

    def playlists(self) -> dict[str, SourcePlaylistView]:
        """Every non-folder playlist of the service, by name key."""
        if self._views is not None:
            return self._views
        providers = SERVICE_PROVIDERS[self.service]
        rows = current_playlists(self._s, self.service)
        # Members of the current copies only: every other copy's stay unloaded.
        self._s.scalars(
            select(SourcePlaylist)
            .where(SourcePlaylist.id.in_([pl.id for pl in rows]))
            .options(selectinload(SourcePlaylist.members).selectinload(SourcePlaylistTrack.track))
        ).all()
        canon = self._canon(rows)
        # Provider order (the XML before Media Services); a tie keeps the order of `current_copies`,
        # the playlist first imported leading.
        rows.sort(key=lambda pl: providers.index(pl.provider))
        groups: dict[str, list[SourcePlaylist]] = {}
        for pl in rows:
            groups.setdefault(playlist_key(pl.name), []).append(pl)
        views: dict[str, SourcePlaylistView] = {}
        for key, group in groups.items():
            newest = min(group, key=lambda pl: newest_first(pl.date_modified))  # the first of a tie
            members = sorted(newest.members, key=lambda m: m.position)
            landed = (m.track.track_id for m in members)
            tracks = tuple(canon.get(tid) if tid is not None else None for tid in landed)
            views[key] = SourcePlaylistView(self.service, key, newest.name, tracks)
        self._views = views
        return views

    def get(self, name_key: str) -> SourcePlaylistView | None:
        """The service's playlist of this name key, or None."""
        return self.playlists().get(name_key)
