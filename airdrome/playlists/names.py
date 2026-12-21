"""Finding a hub playlist by a name, for the few places where nothing else ties the two.

docs/model.md *Playlist*. In the player a playlist is its id (`PlaylistLink.external_id`), so several may
share a name. What a source feeds is tied by `Playlist.source_key`, the source playlist's name key, which a
rename leaves alone. A bare name decides only when exactly one free playlist has it: guessing between two of
the owner's would put one's tracks into the other, or let a mirror overwrite the wrong one.
"""

from sqlalchemy import select
from sqlalchemy.orm import Session

from airdrome.models import FollowedPlaylist, Playlist, PlaylistLink, playlist_key

from .adapter import ExternalPlaylist, PlaylistAdapter


def fed_by(s: Session, source_key: str) -> Playlist | None:
    """The hub playlist the source playlist of this name key feeds, or would feed when taken next.

    The one tied to it, else the only playlist of that name no source feeds yet; None when there is none
    or several (the source then gets a playlist of its own).
    """
    tied = s.scalars(select(Playlist).filter_by(source_key=source_key)).one_or_none()
    if tied is not None:
        return tied
    free = s.scalars(select(Playlist).filter_by(name_key=source_key, source_key=None)).all()
    return free[0] if len(free) == 1 else None


def follows_of(s: Session, hub: Playlist) -> list[FollowedPlaylist]:
    """The owner's follows that feed this hub playlist, whatever it is called now."""
    key = hub.source_key or hub.name_key
    if fed_by(s, key) is not hub:
        return []
    return list(
        s.scalars(select(FollowedPlaylist).filter_by(name_key=key).order_by(FollowedPlaylist.service))
    )


def rename_hub(s: Session, hub: Playlist, name: str) -> None:
    """Rename a hub playlist in place; flushes.

    A follow that finds it only by its name so far (never taken yet) is tied to it first, or the next take
    would miss it and bring the old name back.
    """
    if hub.source_key is None and follows_of(s, hub):
        hub.source_key = hub.name_key
    hub.name = name  # its key follows (`Playlist._populate_key`)
    s.flush()


def matched_by_name(s: Session, adapter: PlaylistAdapter) -> dict[str, Playlist]:
    """The hub playlist each still unlinked player playlist belongs to by name, by the player's id.

    Only where one unlinked hub playlist and one unlinked player playlist share the name (locked ones left
    out); every other player playlist is one airdrome does not hold yet, and gets a copy of its own.
    """
    linked = select(PlaylistLink.playlist_id).where(PlaylistLink.remote == adapter.remote)
    hubs: dict[str, list[Playlist]] = {}
    for hub in s.scalars(select(Playlist).where(Playlist.id.not_in(linked))):
        hubs.setdefault(hub.name_key, []).append(hub)
    if not hubs:
        return {}
    known = set(s.scalars(select(PlaylistLink.external_id).where(PlaylistLink.remote == adapter.remote)))
    exts: dict[str, list[ExternalPlaylist]] = {}
    for ext in adapter.list_playlists():
        if ext.id not in known and not ext.locked:
            exts.setdefault(playlist_key(ext.name), []).append(ext)
    return {
        found[0].id: hubs[key][0]
        for key, found in exts.items()
        if len(found) == 1 and len(hubs.get(key, [])) == 1
    }
