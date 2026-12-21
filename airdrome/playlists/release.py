"""A release as a playlist (#56): a soundtrack or compilation made whole from the groups that hold it.

docs/model.md *Release playlist*. In tracklist order each entry becomes its recording's group (the
canon; a hub playlist holds canons), so the player plays the group's main file — whatever release holds
it, the owner's chosen version included (#58). Entries the library lacks are left out and reported. The
hub playlist is named by the release (or by the owner) and set to the resolved entries on every build;
the next `sync navidrome` carries it to the player. Flushes only.
"""

from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.orm import Session

from airdrome.cloud.musicbrainz.api import MusicBrainz, ReleaseTrack
from airdrome.models import FollowedPlaylist, Playlist, playlist_key
from airdrome.wanted.gaps import holdings, release_view

from .names import follows_of
from .sync import _airdrome_canonical_ids, _apply_to_airdrome


@dataclass(frozen=True)
class ReleasePlaylist:
    """What building one release playlist did."""

    playlist_id: int
    name: str
    created: bool
    changed: bool
    tracks: int
    missing: list[ReleaseTrack]


def build_release_playlist(
    s: Session, mb: MusicBrainz, release_mbid: str, name: str | None = None
) -> ReleasePlaylist:
    """Set the hub playlist `name` (default: the release's title) to the release's entries the library has."""
    release = mb.release(release_mbid)
    had = release_view(holdings(s), mb, release).had  # a merged recording id followed (docs/model.md *Gap*)
    track_ids: list[int] = []
    missing: list[ReleaseTrack] = []
    for t in release.tracks:
        canon = had.get(t.recording_mbid.lower())
        if canon is None:
            missing.append(t)
        else:
            track_ids.append(canon)

    name = (name or release.title).strip()
    if not name:
        raise ValueError(f"release {release.mbid} has no title; give the playlist a name")
    key = playlist_key(name)
    if s.scalar(select(FollowedPlaylist.id).filter_by(name_key=key).limit(1)) is not None:
        # Each sync would set the followed source's tracks and each build the release's: two writers.
        raise ValueError(f"a source playlist named {name!r} is followed; give the release playlist a --name")
    named = s.scalars(select(Playlist).filter_by(name_key=key)).all()
    if len(named) > 1:
        raise ValueError(f"{len(named)} playlists are named {name!r}; give the release playlist a --name")
    playlist = named[0] if named else None
    if playlist is not None and follows_of(s, playlist):
        raise ValueError(f"{name!r} is fed by a followed source playlist; give the release playlist a --name")
    created = playlist is None
    if playlist is None:
        playlist = Playlist(name=name)
        s.add(playlist)
        s.flush()
    changed = created or _airdrome_canonical_ids(s, playlist.id) != track_ids
    if changed:
        _apply_to_airdrome(s, playlist.id, track_ids)
    return ReleasePlaylist(playlist.id, playlist.name, created, changed, len(track_ids), missing)
