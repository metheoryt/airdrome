"""Backend-agnostic playlist adapter interface.

Each music server (Navidrome, Jellyfin, Plex, ...) provides a `PlaylistAdapter`
that translates between Airdrome's canonical `Track`/`Playlist` model and the
server's own playlist representation. The merge engine in `sync.py` is written
against this interface and never touches a backend's tables directly.
"""

from abc import ABC, abstractmethod
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime
from types import TracebackType

from airdrome.enums import Source
from airdrome.models import Playlist


@dataclass(frozen=True)
class ExternalTrackRef:
    """Opaque handle to a track inside a backend playlist.

    `id` is the backend-specific media identifier (Navidrome's media_file_id,
    Plex's ratingKey, ...). Adapters can subclass to carry extra fields needed
    for write-back (e.g. the row id of the playlist_tracks association).
    """

    id: str


@dataclass(frozen=True)
class ExternalPlaylist:
    """A playlist as one remote reports it.

    `locked` marks a playlist the remote derives from something else (a Navidrome smart
    playlist, or one backed by a playlist file): reconcile never folds or deletes it.
    `created_at` picks which of two same-name playlists survives a fold (oldest wins).
    """

    id: str
    name: str
    comment: str | None = None
    created_at: datetime | None = None
    locked: bool = False
    song_count: int | None = None  # as the remote reports it, when it does


class PlaylistAdapter(ABC):
    """Translates between Airdrome canonical playlists and a specific remote.

    A *remote* is any peer Airdrome reconciles playlists with — a read-write server
    backend (Navidrome, …) or a read-only cloud source (Apple, …). `writable` gates the
    write half: read-only remotes (`writable = False`) only ever feed `theirs` into the
    merge and never have `create`/`delete`/`add_track`/`remove_track`/`from_canonical_track` called.
    """

    remote: Source
    writable: bool = True

    # Every adapter is driven under `with`/`ExitStack`; remotes that own an external
    # session override these, read-only ones inherit the no-ops.
    def __enter__(self) -> PlaylistAdapter:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        return None

    @abstractmethod
    def list_playlists(self) -> Iterable[ExternalPlaylist]:
        """All playlists owned by the configured user on the backend."""

    @abstractmethod
    def get(self, external_id: str) -> ExternalPlaylist | None:
        """Look up a playlist by its backend ID. None if it no longer exists."""

    @abstractmethod
    def create(self, playlist: Playlist) -> ExternalPlaylist:
        """Create a backend playlist mirroring an Airdrome canonical playlist."""

    @abstractmethod
    def delete(self, external_id: str) -> None:
        """Delete a backend playlist and its tracks (pending until `commit`)."""

    @abstractmethod
    def get_track_refs(self, external_id: str) -> list[ExternalTrackRef]:
        """Tracks currently in the backend playlist, in playback order."""

    @abstractmethod
    def add_track(self, external_id: str, ref: ExternalTrackRef) -> None:
        """Append `ref` to the end of the backend playlist."""

    @abstractmethod
    def remove_track(self, external_id: str, ref: ExternalTrackRef) -> None:
        """Remove `ref` from the backend playlist."""

    def replace_tracks(self, external_id: str, refs: list[ExternalTrackRef]) -> None:
        """Make the playlist's list exactly `refs`, in order (pending until `commit`).

        The default clears every ref once and appends the list from the top (`remove_track` clears every
        copy of a ref, `add_track` appends); a remote that can send a whole list overrides it.
        """
        for ref in {r.id: r for r in self.get_track_refs(external_id)}.values():
            self.remove_track(external_id, ref)
        for ref in refs:
            self.add_track(external_id, ref)

    @abstractmethod
    def to_canonical_track(self, ref: ExternalTrackRef) -> int | None:
        """Map a backend track ref to a canonical Airdrome `Track.id`.

        Returns None when no Airdrome track corresponds to this backend track
        (e.g. the file isn't indexed in Airdrome). The merge engine treats
        such tracks as backend-only and leaves them untouched.
        """

    @abstractmethod
    def from_canonical_track(self, track_id: int) -> ExternalTrackRef | None:
        """Map a canonical Airdrome `Track.id` to a backend track ref.

        Returns None when the track has no backend representation yet (no
        local file, or the file hasn't been indexed by the backend). The
        merge engine treats such tracks as Airdrome-only and skips writing.
        """

    def commit(self) -> None:
        """Flush pending writes to the backend. Called after each playlist is synced."""

    def rollback(self) -> None:
        """Discard pending writes to the backend on error."""
