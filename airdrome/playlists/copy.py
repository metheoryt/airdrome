"""Airdrome's copy of the library player's playlists: only ever read from the player, which always wins.

docs/model.md *Playlist*. `refresh` is what a sync does. An AI edit (`edits.py`) and a build (`build.py`)
write the player themselves and call `keep` for the one playlist they touched, just before the player's own
commit, so the copy never waits for the next sync.

Everything here only flushes: the command, the tool call or the build owns the commit.
"""

from collections.abc import Collection, Sequence
from dataclasses import dataclass, field

from sqlalchemy import delete, func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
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
    """The player lacks most of the copied playlists: nothing was touched."""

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


def _locked(s: Session, ext: ExternalPlaylist) -> tuple[Playlist, bool]:
    """The copy of `ext`, made when there is none (True), its row locked until the commit.

    The server and a command are two processes: without the lock two writers would leave both their lists in
    one copy, and without `on conflict` the slower one would fail after the player already has its playlist.
    """
    insert = pg_insert(Playlist).values(player_id=ext.id, name=ext.name).on_conflict_do_nothing()
    made = s.execute(insert.returning(Playlist.id)).one_or_none() is not None
    row = select(Playlist).filter_by(player_id=ext.id).with_for_update()
    return s.scalars(row.execution_options(populate_existing=True)).one(), made


def _set(s: Session, ext: ExternalPlaylist, tracks: list[int], done: Refreshed) -> None:
    """Make the copy of `ext` hold its name, comment and `tracks`, noting in `done` what differed; flushes."""
    copy, made = _locked(s, ext)
    if made:
        done.new.append(ext.name)
    elif copy.name != ext.name:
        done.renamed.append((copy.name, ext.name))
    copy.name, copy.description = ext.name, ext.comment
    if _stored(s, copy.id) != tracks:
        if not made:
            done.changed.append(ext.name)
        s.execute(delete(PlaylistTrack).where(PlaylistTrack.playlist_id == copy.id))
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


def _lost(copied: Collection[str], listed: Collection[str]) -> bool:
    """Whether the player lost its playlists: most of the copied ones, and more than one, are not listed.

    A new database or another user lists none of them, though it may list a playlist or two made since. An
    owner who deletes that many by hand between two syncs says so (`refresh(replace=True)`).
    """
    missing = set(copied) - set(listed)
    return len(missing) > 1 and 2 * len(missing) > len(copied)


def player_lost(s: Session, adapter: PlaylistAdapter) -> bool:
    """`_lost`, asked of the player now: a playlist missing there then says nothing about the owner's wish."""
    return _lost(s.scalars(select(Playlist.player_id)).all(), [e.id for e in adapter.list_playlists()])


def refresh(s: Session, adapter: PlaylistAdapter, *, replace: bool = False) -> Refreshed:
    """Make the copy what the player holds: its playlists by id, their names, tracks and order.

    The whole player is read before the first change here: a player that fails half way changes nothing, and
    no row stays locked while the player answers.

    When the player lost its playlists the copy is the owner's only backup, so it stays as it is
    (`Refreshed.lost`) until the owner asks to `replace` it.
    """
    # The copy's ids first: a playlist an AI edit makes meanwhile is then in neither list, not "deleted".
    copies = {c.player_id: c for c in s.scalars(select(Playlist))}
    listed = sorted(adapter.list_playlists(), key=lambda e: (e.name, e.id))
    if not replace and _lost(copies.keys(), [e.id for e in listed]):
        return Refreshed(total=len(copies), lost=True)
    held: list[tuple[ExternalPlaylist, list[int]]] = []
    for ext in listed:
        refs = adapter.get_track_refs(ext.id)
        if not refs and adapter.get(ext.id) is None:
            continue  # deleted since the listing, which reads as an empty list
        held.append((ext, _read(adapter, refs)))

    done = Refreshed(total=len(held))
    for player_id in sorted(copies.keys() - {ext.id for ext, _ in held}, key=lambda i: (copies[i].name, i)):
        done.deleted.append(copies[player_id].name)
        s.delete(copies[player_id])
    s.flush()
    for ext, tracks in held:
        _set(s, ext, tracks, done)
    return done
