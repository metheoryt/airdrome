"""The build: one player playlist made from its source, in one whole-list write.

docs/model.md *Playlist namespace*. Import once (here), a mirror (`mirrors.py`) and a release playlist
(`release.py`) are this one action; they differ in when it runs and whose playlist it leaves.

- **A new playlist** is refused when the player already has its name, before any write (`plan_new`). The same
  rule keeps a retry after a lost answer from making a second playlist, and means a build never takes over a
  playlist by its name.
- **A mirror's own playlist** is known by the player's id and rewritten whole (`rewrite`).
- **The hub copy is exactly what the player got** (until #96), linked with that list as its base, so the next
  sync has nothing to merge.

A build commits: right after the player's own write, so a later failure of the same run cannot lose the id of
a playlist the player already holds. Under `dry_run` it stops before any write, in the player or in airdrome.
"""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from airdrome.models import Playlist, PlaylistLink, PlaylistMirror, playlist_key

from .adapter import ExternalPlaylist, ExternalTrackRef, PlaylistAdapter
from .names import unpushed
from .source_remote import SERVICE_PROVIDERS, SourcePlaylistRemote, SourcePlaylistView
from .sync import _apply_to_airdrome


class BuildError(ValueError):
    """A build that cannot be done as asked; nothing was written. Its message says why and what to do."""


@dataclass(frozen=True)
class Built:
    """What one build did (or, under a dry run, would do)."""

    name: str
    player_id: str | None
    """The player's playlist id; None for a new playlist under a dry run."""
    created: bool
    changed: bool
    songs: int
    no_song: tuple[int, ...]
    """Tracks left out: the player has no song for them (no file yet, or not scanned)."""


@dataclass(frozen=True)
class NewPlaylist:
    """A new playlist checked and ready to be made."""

    name: str
    songs: list[str]
    no_song: tuple[int, ...]


def _songs(adapter: PlaylistAdapter, track_ids: Sequence[int]) -> tuple[list[str], tuple[int, ...]]:
    """The player's song of each track (its group's main file), in order, and the tracks it has none for."""
    songs: list[str] = []
    no_song: list[int] = []
    for tid in track_ids:
        ref = adapter.from_canonical_track(tid)
        if ref is None:
            no_song.append(tid)
        else:
            songs.append(ref.id)
    return songs, tuple(no_song)


def plan_new(adapter: PlaylistAdapter, name: str, track_ids: Sequence[int]) -> NewPlaylist:
    """Check that a playlist `name` of these tracks can be made; BuildError when not. Writes nothing."""
    name = name.strip()
    key = playlist_key(name)
    if not key:
        raise BuildError("a playlist needs a name")
    if taken := next((p for p in adapter.list_playlists() if playlist_key(p.name) == key), None):
        raise BuildError(
            f"the player already has a playlist named {taken.name!r}: rename or delete it there first"
        )
    songs, no_song = _songs(adapter, track_ids)
    if not songs:
        raise BuildError(f"the player has no song for any of the {len(no_song)} track(s) of {name!r}")
    return NewPlaylist(name, songs, no_song)


def _keep_copy(
    s: Session, adapter: PlaylistAdapter, hub: Playlist, ext: ExternalPlaylist, songs: list[str]
) -> None:
    """Set airdrome's copy of a player playlist, and the base of its link, to exactly `songs`; flushes."""
    refs = (ExternalTrackRef(id=sid) for sid in songs)
    tracks = [tid for ref in refs if (tid := adapter.to_canonical_track(ref)) is not None]
    _apply_to_airdrome(s, hub.id, tracks)
    link = s.scalars(select(PlaylistLink).filter_by(playlist_id=hub.id, remote=adapter.remote)).one_or_none()
    if link is None:
        link = PlaylistLink(playlist_id=hub.id, remote=adapter.remote, external_id=ext.id)
        s.add(link)
    link.synced_track_ids = tracks
    link.synced_at = datetime.now(UTC)
    s.flush()


def make(
    s: Session,
    adapter: PlaylistAdapter,
    new: NewPlaylist,
    *,
    mirror: PlaylistMirror | None = None,
    dry_run: bool = False,
) -> Built:
    """Make a checked playlist in the player, with its copy, and tie `mirror` to it; commits."""
    if dry_run:
        return Built(new.name, None, True, True, len(new.songs), new.no_song)
    hub = unpushed(s, adapter.remote, new.name)
    if hub is None:
        hub = Playlist(name=new.name)
        s.add(hub)
        s.flush()
    ext = adapter.create(hub, new.songs)
    if mirror is not None:
        mirror.player_id = ext.id
    _keep_copy(s, adapter, hub, ext, new.songs)
    adapter.commit()
    s.commit()
    return Built(new.name, ext.id, True, True, len(new.songs), new.no_song)


def rewrite(
    s: Session,
    adapter: PlaylistAdapter,
    ext: ExternalPlaylist,
    track_ids: Sequence[int],
    *,
    dry_run: bool = False,
) -> Built:
    """Make a player playlist airdrome keeps exactly these tracks, whatever it holds now; commits.

    The player's list is sent only when it differs, last, once airdrome's copy is flushed. BuildError when the
    player has no song for any track: the list stays as it is.
    """
    songs, no_song = _songs(adapter, track_ids)
    if no_song and not songs:  # more likely a player that lost sight of the library than a wish for nothing
        raise BuildError(f"the player has no song for any of the {len(no_song)} track(s) of {ext.name!r}")
    changed = [r.id for r in adapter.get_track_refs(ext.id)] != songs
    built = Built(ext.name, ext.id, False, changed, len(songs), no_song)
    if dry_run:
        return built
    hub = s.scalars(
        select(Playlist)
        .join(PlaylistLink)
        .where(PlaylistLink.remote == adapter.remote, PlaylistLink.external_id == ext.id)
    ).one_or_none()
    if hub is None:
        hub = Playlist(name=ext.name)
        s.add(hub)
        s.flush()
    _keep_copy(s, adapter, hub, ext, songs)
    if changed:
        adapter.replace_tracks(ext.id, [ExternalTrackRef(id=sid) for sid in songs])
        adapter.commit()
    s.commit()
    return built


# ── from a source playlist ───────────────────────────────────────────────────


def source_views(s: Session, service: str, names: Sequence[str]) -> list[SourcePlaylistView]:
    """The service's playlists of `names`, in order, each once; BuildError naming every unknown one."""
    if service not in SERVICE_PROVIDERS:
        raise BuildError(f"unknown service {service!r}: one of {', '.join(SERVICE_PROVIDERS)}")
    remote = SourcePlaylistRemote(s, service)
    views: dict[str, SourcePlaylistView] = {}
    unknown = []
    for name in names:
        view = remote.get(playlist_key(name))
        if view is None:
            unknown.append(name)
        else:
            views.setdefault(view.name_key, view)
    if unknown:
        raise BuildError(
            f"no {service} playlist named {', '.join(map(repr, unknown))} — `playlists list` names them"
        )
    return list(views.values())


def landed_tracks(view: SourcePlaylistView) -> list[int]:
    """The source playlist's tracks in its order, each once; BuildError while one has no track yet.

    Built over a partly landed source, a playlist would silently lack those tracks, and a mirror would drop
    them from the player until the next `land`.
    """
    if waiting := sum(1 for tid in view.track_ids if tid is None):
        raise BuildError(
            f"{view.name!r} waits: {waiting} of its {len(view.track_ids)} track(s) not landed yet — "
            "run `airdrome land` first"
        )
    # Two twins in one copy resolve to one canon: once, at the first place.
    return list(dict.fromkeys(tid for tid in view.track_ids if tid is not None))


def import_playlists(
    s: Session, adapter: PlaylistAdapter, service: str, names: Sequence[str], *, dry_run: bool = False
) -> list[Built]:
    """Build the named playlists of `service` once; each is an ordinary playlist of the owner's afterwards.

    Every one is checked before the first is made: an unknown name, one the player already has or a track
    not landed yet refuses the whole call.
    """
    new = [plan_new(adapter, view.name, landed_tracks(view)) for view in source_views(s, service, names)]
    return [make(s, adapter, n, dry_run=dry_run) for n in new]
