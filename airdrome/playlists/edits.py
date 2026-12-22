"""The owner's AI edits of the player's playlists, straight into the player.

docs/model.md *Playlist namespace*.

Each edit works on the player's own song ids, so an entry airdrome does not index keeps its place. Its order:

1. refuse what the next run would undo or duplicate, before any write (`_refuse_*`);
2. hold the edit in the adapter (`SubsonicAdapter` writes nothing until `commit`);
3. set airdrome's copy to the list as now held and flush (`copy.keep`);
4. write the player (`adapter.commit()`), last: a player that cannot be reached raises `SubsonicError`,
   and the caller's session rolls back, so airdrome is left as it was and nothing is queued.

Functions take the session and an entered adapter and only flush; the MCP server owns the commit.
"""

from collections import Counter
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.orm import Session

from airdrome.models import PlaylistMirror, playlist_key
from airdrome.subsonic.adapter import SubsonicAdapter

from .adapter import ExternalPlaylist, ExternalTrackRef
from .copy import copy_of, keep


class PlaylistEditError(ValueError):
    """An edit refused before any write; its message says why and what to do instead."""


@dataclass(frozen=True)
class Entry:
    """One entry of a player playlist: its position (from 0), the player's song and airdrome's track."""

    index: int
    song_id: str
    title: str | None
    artist: str | None
    album: str | None
    track_id: int | None  # the canon of airdrome's track for this song; None when airdrome does not index it


# ── reading ──────────────────────────────────────────────────────────────────


def _mirror(s: Session, ext: ExternalPlaylist) -> PlaylistMirror | None:
    """The mirror that keeps a player playlist, by the player's id; None for a playlist of the owner's."""
    return s.scalars(select(PlaylistMirror).filter_by(player_id=ext.id)).one_or_none()


def _summary(s: Session, ext: ExternalPlaylist) -> dict:
    """A player playlist as the AI reads it in a list."""
    mirror = _mirror(s, ext)
    return {
        "id": ext.id,
        "name": ext.name,
        "song_count": ext.song_count,
        "readonly": ext.locked,
        "mirror_of": f"{mirror.service}: {mirror.name}" if mirror is not None else None,
    }


def list_playlists(s: Session, adapter: SubsonicAdapter) -> dict:
    """The owner's playlists in the player, by name."""
    pls = sorted(adapter.list_playlists(), key=lambda e: (playlist_key(e.name), e.id))
    return {"playlists": [_summary(s, e) for e in pls]}


def _entry(adapter: SubsonicAdapter, index: int, raw: dict) -> Entry:
    """One raw player entry as an `Entry`."""
    song_id = str(raw["id"])
    return Entry(
        index=index,
        song_id=song_id,
        title=raw.get("title"),
        artist=raw.get("artist"),
        album=raw.get("album"),
        track_id=adapter.to_canonical_track(ExternalTrackRef(id=song_id)),
    )


def show(s: Session, adapter: SubsonicAdapter, playlist_id: str, offset: int = 0, limit: int = 200) -> dict:
    """One player playlist with its entries from `offset`, at most `limit` of them."""
    if offset < 0 or not 1 <= limit <= 500:
        raise PlaylistEditError("offset must be 0 or more and limit between 1 and 500")
    ext = _playlist(adapter, playlist_id)
    raw = adapter.entries(playlist_id)
    window = raw[offset : offset + limit]
    return {
        **_summary(s, ext),
        "song_count": len(raw),
        "entries": [_entry(adapter, offset + i, e) for i, e in enumerate(window)],
        "next_offset": offset + limit if offset + limit < len(raw) else None,
    }


# ── guards ───────────────────────────────────────────────────────────────────


def _playlist(adapter: SubsonicAdapter, playlist_id: str) -> ExternalPlaylist:
    """The owner's player playlist of that id, else a refusal."""
    ext = adapter.get(playlist_id)
    if ext is None:
        raise PlaylistEditError(f"the player has no playlist {playlist_id!r} of the owner's")
    return ext


def _editable(adapter: SubsonicAdapter, playlist_id: str) -> ExternalPlaylist:
    """A playlist the owner may edit: the player's read-only ones (smart, synced from a file) are refused."""
    ext = _playlist(adapter, playlist_id)
    if ext.locked:
        raise PlaylistEditError(f"{ext.name!r} is read-only in the player (a smart or file-synced playlist)")
    return ext


def _refuse_mirror(s: Session, ext: ExternalPlaylist) -> None:
    """A mirror's list is rewritten from its source on every run: a track edit there would be undone."""
    if (m := _mirror(s, ext)) is not None:
        raise PlaylistEditError(
            f"{ext.name!r} mirrors {m.name!r} of {m.service}: the next run would overwrite this edit; "
            f"end the mirror first (`playlist_unmirror`)"
        )


def _refuse_taken(adapter: SubsonicAdapter, name: str, own: ExternalPlaylist | None = None) -> None:
    """A name another playlist has: two of one name are the owner's to make, in the player.

    Here it is more likely a retry of an edit whose answer was lost, which must not leave a second playlist.
    """
    if not name:
        raise PlaylistEditError("a playlist needs a name")
    if own is not None and playlist_key(name) == playlist_key(own.name):
        return  # the playlist's own name in another case
    if taken := adapter.named(name, other_than=own.id if own is not None else None):
        raise PlaylistEditError(f"the player already has a playlist named {taken.name!r}")


def _songs(adapter: SubsonicAdapter, track_ids: list[int], song_ids: list[str]) -> list[str]:
    """The player's songs for airdrome tracks (each group's main file), then the songs named; all or none."""
    songs, missing = adapter.songs_of(track_ids)
    if missing:
        raise PlaylistEditError(f"no song in the player for track(s) {missing}: no file, or not scanned yet")
    if unknown := [sid for sid in song_ids if not adapter.has_song(sid)]:
        raise PlaylistEditError(f"the player has no song {unknown}")
    return songs + list(song_ids)


# ── the edits ────────────────────────────────────────────────────────────────


def _write(s: Session, adapter: SubsonicAdapter, ext: ExternalPlaylist, songs: list[str]) -> dict:
    """Hold `songs` as the playlist's whole list, set the copy to it, then write the player."""
    adapter.replace_tracks(ext.id, [ExternalTrackRef(id=sid) for sid in songs])
    keep(s, adapter, ext)
    adapter.commit()
    return {"id": ext.id, "name": ext.name, "song_count": len(songs)}


def _track_edit(
    s: Session, adapter: SubsonicAdapter, playlist_id: str
) -> tuple[ExternalPlaylist, list[dict]]:
    """A playlist whose tracks may be edited, with its entries as the player has them now."""
    ext = _editable(adapter, playlist_id)
    _refuse_mirror(s, ext)
    return ext, adapter.entries(ext.id)


def _ids(raw: list[dict]) -> list[str]:
    """The song ids of raw player entries, in order."""
    return [str(e["id"]) for e in raw]


def add(
    s: Session,
    adapter: SubsonicAdapter,
    playlist_id: str,
    track_ids: list[int] | None = None,
    song_ids: list[str] | None = None,
    index: int | None = None,
) -> dict:
    """Insert airdrome tracks (as their main file's song) and player songs before `index`, else at the end."""
    new = _songs(adapter, list(track_ids or []), list(song_ids or []))
    if not new:
        raise PlaylistEditError("give track_ids or song_ids to add")
    ext, raw = _track_edit(s, adapter, playlist_id)
    songs = _ids(raw)
    at = len(songs) if index is None else index
    if not 0 <= at <= len(songs):
        raise PlaylistEditError(f"index {index} is outside 0..{len(songs)}")
    return _write(s, adapter, ext, songs[:at] + new + songs[at:])


def remove(
    s: Session, adapter: SubsonicAdapter, playlist_id: str, indexes: list[int], song_ids: list[str]
) -> dict:
    """Remove the entries at `indexes` (from 0, as `show` gives them), each named by the song expected there.

    A position alone would remove another song when the playlist changed since it was read (the owner edits
    it in the player too), so each index carries its song id and a mismatch refuses the whole edit.
    """
    if not indexes or len(indexes) != len(song_ids):
        raise PlaylistEditError("give each index to remove with the song id expected at it (same length)")
    ext, raw = _track_edit(s, adapter, playlist_id)
    songs = _ids(raw)
    expected = dict(zip(indexes, song_ids, strict=True))
    if len(expected) != len(indexes):
        raise PlaylistEditError("an index is listed twice")
    if bad := sorted(i for i in expected if not 0 <= i < len(songs)):
        raise PlaylistEditError(f"index(es) {bad} outside 0..{len(songs) - 1}; read the playlist again")
    for i, sid in sorted(expected.items()):
        if songs[i] != sid:
            raise PlaylistEditError(
                f"the playlist changed since it was read: index {i} holds {songs[i]!r}, not {sid!r}; "
                f"read it again"
            )
    removed = [_entry(adapter, i, raw[i]) for i in sorted(expected)]
    result = _write(s, adapter, ext, [sid for i, sid in enumerate(songs) if i not in expected])
    return {**result, "removed": removed}


def reorder(s: Session, adapter: SubsonicAdapter, playlist_id: str, song_ids: list[str]) -> dict:
    """Set the playlist's order: `song_ids` must hold exactly its entries, each as often, in the new order.

    Anything else is refused, so a stale or cut-short list from the AI can never drop an entry: adds and
    removals have their own edits.
    """
    ext, raw = _track_edit(s, adapter, playlist_id)
    songs = _ids(raw)
    have, given = Counter(songs), Counter(song_ids)
    if have != given:
        lacking = sorted((have - given).elements())
        extra = sorted((given - have).elements())
        raise PlaylistEditError(
            f"a reorder must list every entry of the playlist exactly as often as it has it "
            f"({len(songs)} entries): missing {lacking}, not in it {extra}"
        )
    return _write(s, adapter, ext, list(song_ids))


def rename(s: Session, adapter: SubsonicAdapter, playlist_id: str, name: str) -> dict:
    """Rename a player playlist, and its copy; a mirror goes on rewriting it."""
    ext = _editable(adapter, playlist_id)
    name = name.strip()
    _refuse_taken(adapter, name, own=ext)
    adapter.rename(ext.id, name)
    renamed = _playlist(adapter, ext.id)
    keep(s, adapter, renamed)
    adapter.commit()
    return {"id": ext.id, "name": name, "song_count": renamed.song_count}


def create(
    s: Session,
    adapter: SubsonicAdapter,
    name: str,
    track_ids: list[int] | None = None,
    song_ids: list[str] | None = None,
) -> dict:
    """Create a player playlist holding the tracks and songs given, in one call, and its copy."""
    name = name.strip()
    _refuse_taken(adapter, name)
    songs = _songs(adapter, list(track_ids or []), list(song_ids or []))
    # The one immediate write: the copy needs the player's id. Nothing is read back after it, so the call
    # either fails before the player has the playlist or airdrome records it; a crash between the two leaves
    # a playlist the next sync copies.
    ext = adapter.create(name, songs)
    keep(s, adapter, ext, songs)
    return {"id": ext.id, "name": name, "song_count": len(songs)}


def delete(s: Session, adapter: SubsonicAdapter, playlist_id: str) -> dict:
    """Delete a player playlist and its copy; the entries it held come back, to rebuild it from.

    A mirror's playlist takes the mirror with it, as a deletion in the player does (docs/model.md *Mirror*).
    """
    ext = _editable(adapter, playlist_id)
    if (mirror := _mirror(s, ext)) is not None:
        s.delete(mirror)
    entries = [_entry(adapter, i, e) for i, e in enumerate(adapter.entries(ext.id))]
    adapter.delete(ext.id)
    if (copy := copy_of(s, ext.id)) is not None:
        s.delete(copy)
    s.flush()
    adapter.commit()
    return {"deleted": ext.id, "name": ext.name, "entries": entries}
