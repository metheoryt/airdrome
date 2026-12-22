"""A release as a playlist (#56): a soundtrack or compilation made whole from the groups that hold it.

docs/model.md *Release playlist*. In tracklist order each entry becomes its recording's group (the canon), so
the player plays the group's main file, whatever release holds it, the owner's chosen version included
(#58). Entries the library lacks are left out and reported. It is built once (`build.py`), named by the
release or by the owner, and is an ordinary playlist of the owner's from then on.
"""

from dataclasses import dataclass

from sqlalchemy.orm import Session

from airdrome.cloud.musicbrainz.api import MusicBrainz, ReleaseTrack
from airdrome.wanted.gaps import holdings, release_view

from .adapter import PlaylistAdapter
from .build import BuildError, Built, make, plan_new


@dataclass(frozen=True)
class ReleasePlaylist:
    """What building one release playlist did, and the entries the library lacks."""

    built: Built
    missing: list[ReleaseTrack]


def build_release_playlist(
    s: Session,
    adapter: PlaylistAdapter,
    mb: MusicBrainz,
    release_mbid: str,
    name: str | None = None,
    *,
    dry_run: bool = False,
) -> ReleasePlaylist:
    """Build the playlist `name` (default: the release's title) of the release's entries the library has."""
    release = mb.release(release_mbid)
    view = release_view(holdings(s), mb, release)  # a merged recording id followed (docs/model.md *Gap*)
    track_ids: list[int] = []
    missing: list[ReleaseTrack] = []
    for t in release.tracks:
        rec = t.recording_mbid.lower()
        if (canon := view.had.get(rec)) is not None:
            track_ids.append(canon)
        elif rec not in view.removed:  # the owner removed it: left out, and not reported as lacking
            missing.append(t)
    if not track_ids:
        raise BuildError(f"the library has none of the {len(missing)} track(s) of release {release.mbid}")
    new = plan_new(adapter, name or release.title, track_ids)
    return ReleasePlaylist(make(s, adapter, new, dry_run=dry_run), missing)
