"""The build: one player playlist made from its source, in one whole-list write.

docs/model.md *Playlist namespace*. Import once (here), a mirror (`mirrors.py`) and a release playlist
(`release.py`) are this one action; they differ in when it runs and whose playlist it leaves.

- **A new playlist** is refused when the player already has its name, before any write (`plan_new`). The same
  rule keeps a retry after a lost answer from making a second playlist, and means a build never takes over a
  playlist by its name.
- **A mirror's own playlist** is known by the player's id and rewritten whole (`rewrite`).
- **Airdrome's copy is exactly what the player got** (`copy.keep`), so the next sync changes nothing.

A build commits: right after the player's own write, so a later failure of the same run cannot lose the id of
a playlist the player already holds. Under `dry_run` it stops before any write, in the player or in airdrome.
"""

from collections.abc import Sequence
from dataclasses import dataclass

from sqlalchemy.orm import Session

from airdrome.models import PlaylistMirror, playlist_key

from .adapter import ExternalPlaylist, ExternalTrackRef, PlaylistAdapter
from .copy import keep
from .source_remote import SERVICE_PROVIDERS, SourcePlaylistRemote, SourcePlaylistView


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


def refuse_name(
    adapter: PlaylistAdapter,
    name: str,
    error: type[ValueError],
    *,
    own: ExternalPlaylist | None = None,
    advice: str = "",
) -> None:
    """Raise `error` when a playlist cannot take `name` (already stripped): empty, or another one has it.

    `own` is the playlist being renamed, which may change the case of its own name; `advice` ends the
    message about a taken name.
    """
    if not name:
        raise error("a playlist needs a name")
    if own is not None and playlist_key(name) == playlist_key(own.name):
        return
    if taken := adapter.named(name, other_than=own.id if own is not None else None):
        raise error(f"the player already has a playlist named {taken.name!r}{advice}")


def create_kept(s: Session, adapter: PlaylistAdapter, name: str, songs: Sequence[str]) -> ExternalPlaylist:
    """Make a playlist of `songs` in the player, with airdrome's copy of it; flushes only.

    The player write is immediate, since the copy needs the player's id. Nothing is read back after it, so
    the call either fails before the player has the playlist or airdrome records it; a crash between the two
    leaves a playlist the next sync copies.
    """
    ext = adapter.create(name, songs)
    keep(s, adapter, ext, songs)
    return ext


def plan_new(adapter: PlaylistAdapter, name: str, track_ids: Sequence[int]) -> NewPlaylist:
    """Check that a playlist `name` of these tracks can be made; BuildError when not. Writes nothing."""
    name = name.strip()
    refuse_name(adapter, name, BuildError, advice=": rename or delete it there first")
    songs, no_song = adapter.songs_of(track_ids)
    if not songs:
        raise BuildError(f"the player has no song for any of the {len(no_song)} track(s) of {name!r}")
    return NewPlaylist(name, songs, tuple(no_song))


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
    ext = create_kept(s, adapter, new.name, new.songs)
    if mirror is not None:
        mirror.player_id = ext.id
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
    songs, no_song = adapter.songs_of(track_ids)
    if no_song and not songs:  # more likely a player that lost sight of the library than a wish for nothing
        raise BuildError(f"the player has no song for any of the {len(no_song)} track(s) of {ext.name!r}")
    changed = [r.id for r in adapter.get_track_refs(ext.id)] != songs
    built = Built(ext.name, ext.id, False, changed, len(songs), tuple(no_song))
    if dry_run:
        return built
    keep(s, adapter, ext, songs)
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
