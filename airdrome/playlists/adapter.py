"""What airdrome asks of a library player's playlists.

One player speaks for all of them today, through the standard Subsonic API (`subsonic.adapter`). The copy
(`copy.py`), the builds and the AI edits are written against this interface and know nothing of the API.
"""

from abc import ABC, abstractmethod
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from types import TracebackType

from airdrome.models import playlist_key


@dataclass(frozen=True)
class ExternalTrackRef:
    """A song by the player's own id."""

    id: str


@dataclass(frozen=True)
class ExternalPlaylist:
    """A playlist as the player reports it.

    `locked` marks one the player derives from something else (a smart playlist, or one synced from a file):
    its tracks cannot be edited.
    """

    id: str
    name: str
    comment: str | None = None
    locked: bool = False
    song_count: int | None = None  # as the player reports it, when it does


class PlaylistAdapter(ABC):
    """The library player's playlists, and which of its songs is which airdrome track. Used under `with`."""

    def __enter__(self) -> PlaylistAdapter:
        """Open the player; nothing to do by default."""
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        """Close the player; nothing to do by default."""
        return None

    @abstractmethod
    def list_playlists(self) -> Iterable[ExternalPlaylist]:
        """All playlists the configured user owns."""

    @abstractmethod
    def get(self, external_id: str) -> ExternalPlaylist | None:
        """A playlist by the player's id. None if it no longer exists."""

    @abstractmethod
    def create(self, name: str, songs: Sequence[str] = ()) -> ExternalPlaylist:
        """Make a playlist holding `songs` (the player's ids) in order, at once: its id is needed."""

    @abstractmethod
    def rename(self, external_id: str, name: str) -> None:
        """Rename a playlist (pending until `commit`)."""

    @abstractmethod
    def delete(self, external_id: str) -> None:
        """Delete a playlist (pending until `commit`)."""

    @abstractmethod
    def get_track_refs(self, external_id: str) -> list[ExternalTrackRef]:
        """The playlist's songs, in playback order, pending writes included."""

    @abstractmethod
    def replace_tracks(self, external_id: str, refs: list[ExternalTrackRef]) -> None:
        """Make the playlist's list exactly `refs`, in order (pending until `commit`)."""

    @abstractmethod
    def to_canonical_track(self, ref: ExternalTrackRef) -> int | None:
        """The canon of the track this song is. None when airdrome does not index its file."""

    @abstractmethod
    def from_canonical_track(self, track_id: int) -> ExternalTrackRef | None:
        """The song that plays this track. None when it has no file, or the player has not scanned it."""

    def commit(self) -> None:
        """Send the pending writes to the player."""

    def rollback(self) -> None:
        """Drop the pending writes."""

    def songs_of(self, track_ids: Sequence[int]) -> tuple[list[str], list[int]]:
        """The player's song of each track (its group's main file), in order, and those it has none for."""
        songs: list[str] = []
        missing: list[int] = []
        for tid in track_ids:
            ref = self.from_canonical_track(tid)
            if ref is None:
                missing.append(tid)
            else:
                songs.append(ref.id)
        return songs, missing

    def named(self, name: str, *, other_than: str | None = None) -> ExternalPlaylist | None:
        """A playlist of this name, if the player has one; `other_than` leaves the playlist of that id out."""
        key = playlist_key(name)
        return next(
            (p for p in self.list_playlists() if p.id != other_than and playlist_key(p.name) == key), None
        )
