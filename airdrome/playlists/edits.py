"""The owner's AI edits of the player's playlists, straight into the player.

docs/model.md *Playlist namespace*.

Each edit works on the player's own song ids, so an entry airdrome does not index keeps its place. Its order:

1. refuse what the next sync would undo or duplicate, before any write (`_refuse_*`);
2. hold the edit in the adapter (`SubsonicAdapter` writes nothing until `commit`);
3. refresh airdrome's copy from the held list and flush (`_refresh`);
4. write the player (`adapter.commit()`), last: a player that cannot be reached raises `SubsonicError`,
   and the caller's session rolls back, so airdrome is left as it was and nothing is queued.

**The copy, until #96, is the hub playlist linked to the player's.** The refresh is the sync's own three-way
merge with the player's list leading (`_three_way_merge(base, theirs, ours)`), and the link's base is set to
the player's list: a hub change not yet pushed stays pending for the next sync (a hub track the player has
no song for stays too), and the next sync finds nothing of the edit to merge.

Functions take the session and an entered adapter and only flush; the MCP server owns the commit.
"""

from collections import Counter
from dataclasses import dataclass
from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from airdrome.enums import FollowMode, Source
from airdrome.models import FollowedPlaylist, Playlist, PlaylistLink, playlist_key
from airdrome.subsonic.adapter import SubsonicAdapter

from .adapter import ExternalPlaylist, ExternalTrackRef
from .names import fed_by, follows_of, matched_by_name, rename_hub
from .sync import _airdrome_canonical_ids, _apply_to_airdrome, _three_way_merge, remote_membership


REMOTE = Source.NAVIDROME  # the library player's links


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


def _follows_named(s: Session, key: str) -> list[FollowedPlaylist]:
    """The follows of a source playlist of this name key."""
    return list(s.scalars(select(FollowedPlaylist).where(FollowedPlaylist.name_key == key)))


def _follows(s: Session, adapter: SubsonicAdapter, ext: ExternalPlaylist) -> list[FollowedPlaylist]:
    """The follows that feed a player playlist, whatever it is called: those of its hub playlist.

    With no hub playlist yet, a follow of its name counts while it feeds none either: the next take would
    find this one.
    """
    hub = _hub(s, ext) or matched_by_name(s, adapter).get(ext.id)
    if hub is not None:
        return follows_of(s, hub)
    key = playlist_key(ext.name)
    return _follows_named(s, key) if fed_by(s, key) is None else []


def _follow_label(follows: list[FollowedPlaylist]) -> str | None:
    """How a playlist is followed, for the owner: "mirror of apple", "new only from spotify", or None."""
    if not follows:
        return None
    return ", ".join(
        f"mirror of {f.service}" if f.mode == FollowMode.MIRROR else f"new only from {f.service}"
        for f in follows
    )


def _summary(s: Session, adapter: SubsonicAdapter, ext: ExternalPlaylist) -> dict:
    """A player playlist as the AI reads it in a list."""
    return {
        "id": ext.id,
        "name": ext.name,
        "song_count": ext.song_count,
        "readonly": ext.locked,
        "followed": _follow_label(_follows(s, adapter, ext)),
    }


def list_playlists(s: Session, adapter: SubsonicAdapter) -> dict:
    """The owner's playlists in the player, by name."""
    pls = sorted(adapter.list_playlists(), key=lambda e: (playlist_key(e.name), e.id))
    return {"playlists": [_summary(s, adapter, e) for e in pls]}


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
        **_summary(s, adapter, ext),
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


def _link(s: Session, playlist_id: str) -> PlaylistLink | None:
    """The link of the hub playlist to this player playlist, if any."""
    return s.scalars(
        select(PlaylistLink).where(PlaylistLink.remote == REMOTE, PlaylistLink.external_id == playlist_id)
    ).first()


def _hub(s: Session, ext: ExternalPlaylist) -> Playlist | None:
    """The hub playlist linked to a player playlist, if any."""
    link = _link(s, ext.id)
    return s.get(Playlist, link.playlist_id) if link is not None else None


def _refuse_mirror(s: Session, adapter: SubsonicAdapter, ext: ExternalPlaylist) -> None:
    """A mirror's list is rewritten from its source on every sync: a track edit there would be undone."""
    for f in _follows(s, adapter, ext):
        if f.mode == FollowMode.MIRROR:
            raise PlaylistEditError(
                f"{ext.name!r} mirrors {f.service}: the next sync would overwrite this edit; "
                f"unfollow it first (`airdrome playlists unfollow {f.service} {f.name!r}`)"
            )


def _refuse_followed(s: Session, adapter: SubsonicAdapter, ext: ExternalPlaylist) -> None:
    """A followed playlist deleted here is made again by the next sync of its source."""
    if follows := _follows(s, adapter, ext):
        f = follows[0]
        raise PlaylistEditError(
            f"{ext.name!r} is followed from {f.service}: deleting it would bring it back on the next sync; "
            f"unfollow it first (`airdrome playlists unfollow {f.service} {f.name!r}`)"
        )


def _refuse_taken(
    s: Session, adapter: SubsonicAdapter, name: str, own: ExternalPlaylist | None = None
) -> None:
    """A name another playlist or a follow has: two of one name are the owner's to make, in the player.

    Here it is more likely a retry of an edit whose answer was lost, which must not leave a second playlist.
    """
    key = playlist_key(name)
    if not key:
        raise PlaylistEditError("a playlist needs a name")
    hub = _hub(s, own) if own is not None else None
    if own is not None and key == playlist_key(own.name):
        return  # the playlist's own name in another case
    for ext in adapter.list_playlists():
        if (own is None or ext.id != own.id) and playlist_key(ext.name) == key:
            raise PlaylistEditError(f"the player already has a playlist named {ext.name!r}")
    for other in s.scalars(select(Playlist).where(Playlist.name_key == key)):
        if other is not hub:
            raise PlaylistEditError(
                f"airdrome already has a playlist named {other.name!r} (not yet in the player)"
            )
    if (follows := _follows_named(s, key)) and (hub is None or hub.source_key != key):
        raise PlaylistEditError(f"{name!r} is the name of a playlist followed from {follows[0].service}")


def _songs(adapter: SubsonicAdapter, track_ids: list[int], song_ids: list[str]) -> list[str]:
    """The player's songs for airdrome tracks (each group's main file), then the songs named; all or none."""
    songs: list[str] = []
    missing: list[int] = []
    for tid in track_ids:
        ref = adapter.from_canonical_track(tid)
        if ref is None:
            missing.append(tid)
        else:
            songs.append(ref.id)
    if missing:
        raise PlaylistEditError(f"no song in the player for track(s) {missing}: no file, or not scanned yet")
    if unknown := [sid for sid in song_ids if not adapter.has_song(sid)]:
        raise PlaylistEditError(f"the player has no song {unknown}")
    return songs + list(song_ids)


# ── the copy ─────────────────────────────────────────────────────────────────


def _new_link(s: Session, hub_id: int, playlist_id: str) -> PlaylistLink:
    """Link a hub playlist to a player playlist with an empty base (the refresh sets it)."""
    link = PlaylistLink(
        playlist_id=hub_id,
        remote=REMOTE,
        external_id=playlist_id,
        synced_track_ids=[],
        synced_at=datetime.now(UTC),
    )
    s.add(link)
    s.flush()
    return link


def _refresh(
    s: Session, adapter: SubsonicAdapter, ext: ExternalPlaylist, songs: list[str] | None = None
) -> None:
    """Bring airdrome's copy of a player playlist in line with the player's list as now held.

    Linked: the hub list becomes the merge with the player's list leading, and the base that list. Not
    linked yet: the hub playlist its name finds (`matched_by_name`), else a new one, is linked first, as the
    sync would. `songs` is the list when the caller knows it (a playlist just created), so nothing is read
    back.
    """
    if songs is None:
        theirs = remote_membership(adapter, ext)
    else:
        theirs = [
            c for sid in songs if (c := adapter.to_canonical_track(ExternalTrackRef(id=sid))) is not None
        ]
    link = _link(s, ext.id)
    if link is None:
        hub = matched_by_name(s, adapter).get(ext.id)
        if hub is None:
            hub = Playlist(name=ext.name, description=ext.comment)
            s.add(hub)
            s.flush()
        link = _new_link(s, hub.id, ext.id)
    ours = _airdrome_canonical_ids(s, link.playlist_id)
    merged = _three_way_merge(list(link.synced_track_ids or []), theirs, ours)
    if merged != ours:
        _apply_to_airdrome(s, link.playlist_id, merged)
    link.synced_track_ids = theirs
    link.synced_at = datetime.now(UTC)
    s.flush()


def _linked(s: Session, adapter: SubsonicAdapter, ext: ExternalPlaylist) -> None:
    """Link a player playlist to its hub playlist before an edit, from the list as it is before the edit.

    The owner made it in the player, or the hub has a playlist of that name not pushed yet (`playlists
    import`, `gaps playlist`): the sync would link them with an empty base, a union, and bring back a track
    the edit removed, or keep the old name's hub playlist after a rename or delete and re-create it. Linked
    first, the edit is merged against a real base.
    """
    if _link(s, ext.id) is None:
        _refresh(s, adapter, ext)


def _write(s: Session, adapter: SubsonicAdapter, ext: ExternalPlaylist, songs: list[str]) -> dict:
    """Hold `songs` as the playlist's whole list, refresh the copy, then write the player."""
    adapter.replace_tracks(ext.id, [ExternalTrackRef(id=sid) for sid in songs])
    _refresh(s, adapter, ext)
    adapter.commit()
    return {"id": ext.id, "name": ext.name, "song_count": len(songs)}


def _track_edit(
    s: Session, adapter: SubsonicAdapter, playlist_id: str
) -> tuple[ExternalPlaylist, list[dict]]:
    """A playlist whose tracks may be edited, linked, with its entries as the player has them now."""
    ext = _editable(adapter, playlist_id)
    _refuse_mirror(s, adapter, ext)
    _linked(s, adapter, ext)
    return ext, adapter.entries(ext.id)


def _ids(raw: list[dict]) -> list[str]:
    """The song ids of raw player entries, in order."""
    return [str(e["id"]) for e in raw]


# ── the edits ────────────────────────────────────────────────────────────────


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
    """Rename a player playlist, and its hub playlist in place; a source that feeds it goes on doing so."""
    ext = _editable(adapter, playlist_id)
    name = name.strip()
    _refuse_taken(s, adapter, name, own=ext)
    _linked(s, adapter, ext)
    adapter.rename(ext.id, name)
    if (hub := _hub(s, ext)) is not None:
        rename_hub(s, hub, name)
    renamed = _playlist(adapter, ext.id)
    _refresh(s, adapter, renamed)
    adapter.commit()
    return {"id": ext.id, "name": name, "song_count": renamed.song_count}


def create(
    s: Session,
    adapter: SubsonicAdapter,
    name: str,
    track_ids: list[int] | None = None,
    song_ids: list[str] | None = None,
) -> dict:
    """Create a player playlist holding the tracks and songs given, in one call, and its hub playlist."""
    name = name.strip()
    _refuse_taken(s, adapter, name)
    songs = _songs(adapter, list(track_ids or []), list(song_ids or []))
    hub = Playlist(name=name)
    s.add(hub)
    s.flush()
    # The one immediate write: the link needs the player's id. Nothing is read back after it, so the call
    # either fails before the player has the playlist or airdrome records it; a crash between the two leaves
    # a playlist the next sync takes in by name.
    ext = adapter.create(hub, songs)
    _new_link(s, hub.id, ext.id)
    _refresh(s, adapter, ext, songs)
    return {"id": ext.id, "name": name, "song_count": len(songs)}


def delete(s: Session, adapter: SubsonicAdapter, playlist_id: str) -> dict:
    """Delete a player playlist and its hub playlist; the entries it held come back, to rebuild it from."""
    ext = _editable(adapter, playlist_id)
    _refuse_followed(s, adapter, ext)
    _linked(s, adapter, ext)
    entries = [_entry(adapter, i, e) for i, e in enumerate(adapter.entries(ext.id))]
    adapter.delete(ext.id)
    if (link := _link(s, ext.id)) is not None:
        hub = s.get(Playlist, link.playlist_id)
        s.delete(link)
        if hub is not None:
            s.delete(hub)
        s.flush()
    adapter.commit()
    return {"deleted": ext.id, "name": ext.name, "entries": entries}
