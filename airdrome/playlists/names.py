"""Finding a hub playlist by a name, for the few places where nothing else ties the two.

docs/model.md *Playlist*. In the player a playlist is its id (`PlaylistLink.external_id`), so several may
share a name. A bare name decides only when exactly one free playlist has it: guessing between two of the
owner's would put one's tracks into the other.
"""

from sqlalchemy import Select, select
from sqlalchemy.orm import Session

from airdrome.enums import Source
from airdrome.models import Playlist, PlaylistLink, playlist_key

from .adapter import ExternalPlaylist, PlaylistAdapter


def _unlinked(remote: Source) -> Select[tuple[Playlist]]:
    """The hub playlists not in `remote` yet."""
    linked = select(PlaylistLink.playlist_id).where(PlaylistLink.remote == remote)
    return select(Playlist).where(Playlist.id.not_in(linked))


def unpushed(s: Session, remote: Source, name: str) -> Playlist | None:
    """The one hub playlist of this name not in the player yet, None when there is none or several.

    A build into that name takes it over: the player never had it, and left beside the new playlist, the
    next sync would push it as a second one of the name.
    """
    found = s.scalars(_unlinked(remote).where(Playlist.name_key == playlist_key(name))).all()
    return found[0] if len(found) == 1 else None


def matched_by_name(s: Session, adapter: PlaylistAdapter) -> dict[str, Playlist]:
    """The hub playlist each still unlinked player playlist belongs to by name, by the player's id.

    Only where one unlinked hub playlist and one unlinked player playlist share the name (locked ones left
    out); every other player playlist is one airdrome does not hold yet, and gets a copy of its own.
    """
    hubs: dict[str, list[Playlist]] = {}
    for hub in s.scalars(_unlinked(adapter.remote)):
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
