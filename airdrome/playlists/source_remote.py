"""A streaming service's imported playlists, read as one read-only source remote per service.

A service has no write API, so its "current state" is the current copy of each playlist its exports brought
(`cloud.sources.current_copies`, #94); older copies are kept, never read here. A "row" below is a current
copy. A source is no longer reconciled 3-way: the owner picks which of its playlists come in and how
(`take.py`, docs/model.md *Followed playlist*), so this module only reads.

A follow is keyed by *service*, so one remote spans every export provider of it: `apple` reads both Apple
exports (iTunes XML first, then Media Services), and their same-name playlists are one, tracks concatenated.
A playlist is its name: every row of one name key is one playlist — within a provider the newest
`date_modified` row leads and older rows add only the tracks it lacks. That union (`entries`) is what
new only and import read; a mirror reads only the newest row of the name (`newest`, docs/model.md, #43):
the latest `date_modified` across providers, an undated row after every dated one, and on a tie the
provider order (iTunes XML first), then the playlist first imported. The XML's date is its export date, never
earlier than the edits it holds, so comparing it with Media Services' per-playlist date still picks the
newer content.
"""

from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from airdrome.cloud.sources import SourcePlaylist, SourcePlaylistTrack, SourceTrack, current_copies
from airdrome.enums import Source
from airdrome.library.unify import newest_first
from airdrome.models import Track, playlist_key
from airdrome.normalize.dedup.decisions import SeenId


# Every streaming service airdrome reads playlists from, with its export providers in reading order.
SERVICE_PROVIDERS: dict[str, tuple[Source, ...]] = {
    "apple": (Source.APPLE_XML, Source.APPLE_MS),
    "spotify": (Source.SPOTIFY,),
}


def native_id(st: SourceTrack) -> SeenId:
    """A source track's own id, stable across exports, with its provider: what a seen set remembers.

    The iTunes XML's `Track ID` is renumbered between exports, so its persistent id is used; the Media
    Services track identifier and the Spotify URI are stable as they are.
    """
    if st.provider is Source.APPLE_XML:
        return (st.provider.value, str(st.extra.get("persistent_id") or st.source_id))
    return (st.provider.value, st.source_id)


@dataclass(frozen=True)
class SourceEntry:
    """One track a source playlist lists: its native id and its canonical track (None before `land`)."""

    native: SeenId
    track_id: int | None


@dataclass(frozen=True)
class SourcePlaylistView:
    """One service's playlist of one name: its display name and its tracks in order, each once."""

    service: str
    name_key: str
    name: str
    entries: tuple[SourceEntry, ...]
    """Every row of the name, concatenated: what new only and import read."""
    newest: tuple[SourceEntry, ...]
    """The newest row of the name alone: what a mirror reads."""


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
        rows = current_copies(
            self._s.scalars(
                select(SourcePlaylist).where(SourcePlaylist.provider.in_(providers), ~SourcePlaylist.folder)
            )
        )
        # Members of the current copies only: every other copy's stay unloaded.
        self._s.scalars(
            select(SourcePlaylist)
            .where(SourcePlaylist.id.in_([pl.id for pl in rows]))
            .options(selectinload(SourcePlaylist.members).selectinload(SourcePlaylistTrack.track))
        ).all()
        canon = self._canon(rows)
        # Provider order first (the XML before Media Services), then newest first within a provider; a tie
        # keeps the order of `current_copies`, the playlist first imported leading.
        rows.sort(key=lambda pl: (providers.index(pl.provider), *newest_first(pl.date_modified)))
        groups: dict[str, list[SourcePlaylist]] = {}
        for pl in rows:
            groups.setdefault(playlist_key(pl.name), []).append(pl)

        def entries(group: list[SourcePlaylist]) -> tuple[SourceEntry, ...]:
            """The rows' tracks in row then position order, each native id once."""
            out: list[SourceEntry] = []
            seen_native: set[SeenId] = set()
            for pl in group:
                for m in sorted(pl.members, key=lambda m: m.position):
                    nid = native_id(m.track)
                    if nid in seen_native:
                        continue
                    seen_native.add(nid)
                    tid = m.track.track_id
                    out.append(SourceEntry(nid, canon.get(tid) if tid is not None else None))
            return tuple(out)

        views: dict[str, SourcePlaylistView] = {}
        for key, group in groups.items():
            # The latest date across providers; `min` keeps the group's own order on a tie.
            newest = min(group, key=lambda pl: newest_first(pl.date_modified))
            # The leading row names it: the first provider's newest.
            views[key] = SourcePlaylistView(
                self.service, key, group[0].name, entries(group), entries([newest])
            )
        self._views = views
        return views

    def get(self, name_key: str) -> SourcePlaylistView | None:
        """The service's playlist of this name key, or None."""
        return self.playlists().get(name_key)
