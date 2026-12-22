"""Airdrome's copy of the library player's playlists: only ever read from the player, which always wins.

docs/model.md *Playlist*. `refresh` is what a sync does. An AI edit (`edits.py`) and a build (`build.py`)
write the player themselves and call `keep` for the one playlist they touched, just before the player's own
commit, so the copy never waits for the next sync.

Everything here only flushes: the command, the tool call or the build owns the commit.
"""

from collections.abc import Sequence
from dataclasses import dataclass, field

from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from airdrome.models import Playlist, PlaylistTrack, Track

from .adapter import ExternalPlaylist, ExternalTrackRef, PlaylistAdapter


@dataclass
class Refreshed:
    """What one refresh changed in the copy, by playlist name."""

    total: int = 0
    """How many playlists the copy holds now."""
    new: list[str] = field(default_factory=list)
    renamed: list[tuple[str, str]] = field(default_factory=list)
    """(old name, new name)."""
    changed: list[str] = field(default_factory=list)
    """Its tracks or their order."""
    deleted: list[str] = field(default_factory=list)
    lost: bool = False
    """The player lists no playlist while the copy holds several: nothing was touched."""

    @property
    def touched(self) -> int:
        """How many changes there were."""
        return len(self.new) + len(self.renamed) + len(self.changed) + len(self.deleted)


def copy_of(s: Session, player_id: str) -> Playlist | None:
    """The copy of a player playlist, if there is one."""
    return s.scalars(select(Playlist).filter_by(player_id=player_id)).one_or_none()


def _read(adapter: PlaylistAdapter, songs: Sequence[ExternalTrackRef]) -> list[int]:
    """The canons of player songs, in order, repeats kept; a song airdrome does not index is left out."""
    return [tid for ref in songs if (tid := adapter.to_canonical_track(ref)) is not None]


def _stored(s: Session, playlist_id: int) -> list[int]:
    """The canons of the copy's entries, in order.

    Through today's canons: a `dedup` that made an entry a twin changed nothing in the player.
    """
    canon = func.coalesce(Track.canon_id, Track.id)
    entries = select(canon).join(PlaylistTrack, PlaylistTrack.track_id == Track.id)
    return list(
        s.scalars(entries.filter(PlaylistTrack.playlist_id == playlist_id).order_by(PlaylistTrack.position))
    )


def _set(s: Session, ext: ExternalPlaylist, tracks: list[int], done: Refreshed) -> None:
    """Make the copy of `ext` hold its name, comment and `tracks`, noting in `done` what differed; flushes."""
    copy = copy_of(s, ext.id)
    if copy is None:
        copy = Playlist(player_id=ext.id, name=ext.name)
        s.add(copy)
        s.flush()
        done.new.append(ext.name)
    else:
        if copy.name != ext.name:
            done.renamed.append((copy.name, ext.name))
        if _stored(s, copy.id) == tracks:
            tracks = []
        else:
            done.changed.append(ext.name)
            s.execute(delete(PlaylistTrack).where(PlaylistTrack.playlist_id == copy.id))
    copy.name, copy.description = ext.name, ext.comment
    s.add_all(
        PlaylistTrack(playlist_id=copy.id, track_id=tid, position=pos)
        for pos, tid in enumerate(tracks, start=1)
    )
    s.flush()


def keep(
    s: Session, adapter: PlaylistAdapter, ext: ExternalPlaylist, songs: Sequence[str] | None = None
) -> None:
    """Set the copy of one player playlist to what the player holds, writes pending in `adapter` included.

    `songs` is the list when the caller knows it: a playlist just made is not read back, since a read that
    fails there would lose the id of a playlist the player already has.
    """
    refs = adapter.get_track_refs(ext.id) if songs is None else [ExternalTrackRef(id=sid) for sid in songs]
    _set(s, ext, _read(adapter, refs), Refreshed())


def refresh(s: Session, adapter: PlaylistAdapter) -> Refreshed:
    """Make the copy what the player holds: its playlists by id, their names, tracks and order.

    The whole player is read before the first change here: a player that fails half way changes nothing, and
    no row stays locked while the player answers.

    A player that lists nothing at all while the copy holds several playlists has more likely lost them (a
    new database, another user) than been emptied by hand, one by one, since the last sync. The copy is then
    the owner's only backup, so it stays as it is (`Refreshed.lost`).
    """
    # The copy's ids first: a playlist an AI edit makes meanwhile is then in neither list, not "deleted".
    copies = {c.player_id: c for c in s.scalars(select(Playlist))}
    held: list[tuple[ExternalPlaylist, list[int]]] = []
    listed = sorted(adapter.list_playlists(), key=lambda e: (e.name, e.id))
    if not listed and len(copies) > 1:
        return Refreshed(total=len(copies), lost=True)
    for ext in listed:
        refs = adapter.get_track_refs(ext.id)
        if not refs and adapter.get(ext.id) is None:
            continue  # deleted since the listing, which reads as an empty list
        held.append((ext, _read(adapter, refs)))

    done = Refreshed(total=len(held))
    for player_id in copies.keys() - {ext.id for ext, _ in held}:
        done.deleted.append(copies[player_id].name)
        s.delete(copies[player_id])
    s.flush()
    for ext, tracks in held:
        _set(s, ext, tracks, done)
    return done
