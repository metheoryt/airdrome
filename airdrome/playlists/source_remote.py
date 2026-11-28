"""Read-only `PlaylistAdapter` over an imported cloud source.

A cloud source (Apple iTunes XML, Apple Media Services, …) has no write API, so its
"current state" is the `SourcePlaylist`/`SourceTrack` rows the last import wrote. This
adapter exposes those rows through the same interface the reconcile engine drives for
backends, so a source becomes just another — read-only — remote. The write half raises:
the engine must never call it for a `writable = False` remote.
"""

from types import TracebackType

from sqlalchemy import select
from sqlalchemy.orm import Session

from airdrome.cloud.sources import SourcePlaylist, SourceTrack
from airdrome.enums import Source
from airdrome.library.unify import newest_first
from airdrome.models import Playlist, Track, playlist_key

from .adapter import ExternalPlaylist, ExternalTrackRef, PlaylistAdapter


class SourcePlaylistRemote(PlaylistAdapter):
    """Reconcile remote backed by one source provider's imported playlists.

    Scoped to a single `provider` (e.g. `apple_xml`) — the two Apple exports are distinct
    remotes with their own bases. A playlist is its name, so this remote shows one *virtual*
    playlist per name key: its external id is the name key, and its tracks are every same-name
    `SourcePlaylist` of the provider, newest first. That keeps one link per (playlist, remote)
    when a source lists "Chill" twice. Track refs are stringified `SourceTrack.id`s.
    """

    writable = False

    def __init__(self, session: Session, provider: Source) -> None:
        self._s = session
        self.remote = provider  # the source provider IS this remote's identity
        self._groups: dict[str, list[SourcePlaylist]] | None = None

    # source remotes only read the local DB — no external session to manage.
    def __enter__(self) -> SourcePlaylistRemote:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        return None

    def _by_key(self) -> dict[str, list[SourcePlaylist]]:
        """The provider's non-folder playlists grouped by name key, newest `date_modified` first.

        Read once per adapter: a sync never changes source rows, and every hub playlist asks.
        """
        if self._groups is not None:
            return self._groups
        rows = self._s.scalars(
            select(SourcePlaylist)
            .where(SourcePlaylist.provider == self.remote, ~SourcePlaylist.folder)
            .order_by(SourcePlaylist.id)
        ).all()
        groups: dict[str, list[SourcePlaylist]] = {}
        for pl in sorted(rows, key=lambda p: newest_first(p.date_modified)):
            groups.setdefault(playlist_key(pl.name), []).append(pl)
        self._groups = groups
        return groups

    @staticmethod
    def _virtual(key: str, rows: list[SourcePlaylist]) -> ExternalPlaylist:
        """The virtual playlist of one name key: the newest row's name and description."""
        return ExternalPlaylist(id=key, name=rows[0].name, comment=rows[0].description)

    # ── read interface ────────────────────────────────────────────────────────

    def list_playlists(self) -> list[ExternalPlaylist]:
        return [self._virtual(key, rows) for key, rows in self._by_key().items()]

    def get(self, external_id: str) -> ExternalPlaylist | None:
        rows = self._by_key().get(external_id)
        return self._virtual(external_id, rows) if rows else None

    def get_track_refs(self, external_id: str) -> list[ExternalTrackRef]:
        """The newest row's tracks in order (its own repeats kept), then older rows' new tracks.

        Older same-name rows are set-appended, as `land` seeds the playlist: concatenating them
        whole would count a track both rows hold twice, and the first sync's union would then add
        a duplicate `land` never made.
        """
        refs: list[ExternalTrackRef] = []
        seen: set[int] = set()
        for i, pl in enumerate(self._by_key().get(external_id, [])):
            for m in sorted(pl.members, key=lambda m: m.position):
                if i == 0 or m.track_id not in seen:
                    refs.append(ExternalTrackRef(id=str(m.track_id)))
                seen.add(m.track_id)
        return refs

    def to_canonical_track(self, ref: ExternalTrackRef) -> int | None:
        st = self._s.get(SourceTrack, int(ref.id))
        if st is None or st.track_id is None:
            return None
        track = self._s.get(Track, st.track_id)
        if track is None:
            return None
        return track.canon_id or track.id

    # ── write interface (never called for a read-only remote) ─────────────────

    def create(self, playlist: Playlist) -> ExternalPlaylist:
        raise NotImplementedError("source remotes are read-only")

    def delete(self, external_id: str) -> None:
        raise NotImplementedError("source remotes are read-only")

    def add_track(self, external_id: str, ref: ExternalTrackRef) -> None:
        raise NotImplementedError("source remotes are read-only")

    def remove_track(self, external_id: str, ref: ExternalTrackRef) -> None:
        raise NotImplementedError("source remotes are read-only")

    def from_canonical_track(self, track_id: int) -> ExternalTrackRef | None:
        raise NotImplementedError("source remotes are read-only")
