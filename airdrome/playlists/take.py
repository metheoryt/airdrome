"""Taking playlists from a source: import (once, new only) and follow (every sync, new only or mirror).

docs/model.md *Taking playlists from a source* is the spec. A source is never reconciled 3-way: each
picked playlist is applied to the hub playlist of its name in one of two modes —

- **new only**: append, in source order and once each, the tracks this source playlist never listed
  before (its *seen set*, `PlaylistSeen`); a track the source removes changes nothing, and one the owner
  removed in Navidrome is not brought back, because the source listed it before;
- **mirror**: the hub playlist becomes exactly the source's tracks, in its order — of the newest copy only
  when the source holds several (both Apple exports, #43). The caller then forces
  the Navidrome pair of that playlist (`reconcile(..., forced=...)`), so Navidrome edits are overwritten.
  While any of its source tracks is not landed yet, a mirror leaves the hub playlist as it is.

Either way the seen set grows by every track the source lists *that already resolved to a track*: one
listed before `land` made its track is not yet "had", and comes in once it resolves. The seen set is
mirrored to the decisions file, so every change to it stashes the mirror snapshot.
"""

from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.orm import Session

from airdrome.console import console
from airdrome.enums import DecisionOrigin, FollowMode
from airdrome.models import FollowedPlaylist, Playlist, PlaylistSeen, playlist_key
from airdrome.normalize.dedup.decisions import Seen, SeenId, follow
from airdrome.normalize.dedup.store import edit_time, merge_seen, stash_mirror_snapshot, upsert_follow

from .source_remote import SERVICE_PROVIDERS, SourcePlaylistRemote, SourcePlaylistView
from .sync import _airdrome_canonical_ids, _apply_to_airdrome


@dataclass(frozen=True)
class Taken:
    """What applying one source playlist did to its hub playlist."""

    playlist_id: int
    name: str
    created: bool
    added: int
    removed: int
    unresolved: int
    """Tracks the source lists that no track resolves yet (imported, not landed): left for a later run."""

    @property
    def changed(self) -> bool:
        """True when the hub playlist was created or its tracks changed."""
        return self.created or self.added > 0 or self.removed > 0


def seen_ids(s: Session, service: str, name_key: str) -> set[SeenId]:
    """The seen set of one source playlist, empty when it has none yet."""
    row = s.scalars(select(PlaylistSeen).filter_by(service=service, name_key=name_key)).one_or_none()
    return {(p, i) for p, i in row.track_ids} if row is not None else set()


def take(s: Session, src: SourcePlaylistView, mode: FollowMode) -> Taken:
    """Apply one source playlist to the hub playlist of its name (created if missing), in `mode`.

    Flushes, never commits. Stashes the decisions-mirror snapshot when the seen set grew.
    """
    playlist = s.scalars(select(Playlist).filter_by(name_key=src.name_key)).one_or_none()
    created = playlist is None
    if playlist is None:
        playlist = Playlist(name=src.name)
        s.add(playlist)
        s.flush()

    seen = seen_ids(s, src.service, src.name_key)
    ours = _airdrome_canonical_ids(s, playlist.id)
    # (native id, track) of every entry of every copy that already resolved to a track: the seen set grows
    # by these in either mode, since an older copy did list them (docs/model.md: "never had before").
    resolved = [(e.native, e.track_id) for e in src.entries if e.track_id is not None]

    # A mirror reads the newest copy alone (docs/model.md, #43); new only reads every copy.
    read = src.newest if mode is FollowMode.MIRROR else src.entries
    unresolved = sum(1 for e in read if e.track_id is None)
    if mode is FollowMode.MIRROR and unresolved:
        # A mirror over a partly landed source would drop the unlanded tracks from the hub — and, forced,
        # from Navidrome (a `sync all` right after a rebuild, before `land`). Left as it is until `land`.
        final = list(ours)
    elif mode is FollowMode.MIRROR:
        final: list[int] = []
        for e in read:  # two twins in one copy resolve to one canon: once
            if e.track_id is not None and e.track_id not in final:
                final.append(e.track_id)
    else:
        have = set(ours)
        final = list(ours)
        for native, tid in resolved:
            if native in seen or tid in have:
                continue
            final.append(tid)
            have.add(tid)

    if final != ours:
        _apply_to_airdrome(s, playlist.id, final)

    grown = {native for native, _ in resolved} - seen
    if grown:
        merge_seen(s, Seen(src.service, src.name_key, tuple(sorted(grown))))
        stash_mirror_snapshot(s)

    kept, before = set(final), set(ours)
    return Taken(
        playlist_id=playlist.id,
        name=playlist.name,
        created=created,
        added=sum(1 for t in final if t not in before),
        removed=sum(1 for t in ours if t not in kept),
        unresolved=unresolved,
    )


def followed(s: Session, services: list[str] | None = None) -> list[FollowedPlaylist]:
    """The owner's follows, of `services` only when given, by (service, name key)."""
    stmt = select(FollowedPlaylist).order_by(FollowedPlaylist.service, FollowedPlaylist.name_key)
    if services is not None:
        stmt = stmt.where(FollowedPlaylist.service.in_(services))
    return list(s.scalars(stmt))


def mirrored_playlist_ids(s: Session) -> set[int]:
    """Ids of the hub playlists a mirror follow names: the ones whose player edits are overwritten."""
    keys = select(FollowedPlaylist.name_key).where(FollowedPlaylist.mode == FollowMode.MIRROR)
    return set(s.scalars(select(Playlist.id).where(Playlist.name_key.in_(keys))))


def apply_follows(s: Session, services: list[str], *, dry_run: bool = False) -> set[int]:
    """Apply every followed playlist of `services`, one commit each; returns the mirrored hub playlists' ids.

    The caller forces the Navidrome pair of each returned playlist. A followed playlist the source does
    not list (not imported yet, or renamed there) is reported and skipped; a rename in a service is a new
    playlist, as everywhere.
    """
    remotes = {svc: SourcePlaylistRemote(s, svc) for svc in services}
    mirrored: set[int] = set()
    for f in followed(s, services):
        src = remotes[f.service].get(f.name_key)
        if src is None:
            console.print(f"  [yellow]?[/yellow]  {f.name} ({f.service}: not in the imported export)")
            continue
        try:
            t = take(s, src, f.mode)
        except Exception:
            s.rollback()
            raise
        commit_or_flush(s, dry_run)
        if f.mode is FollowMode.MIRROR:
            mirrored.add(t.playlist_id)
        console.print(f"  {_mark(t)}  {t.name} [dim]({f.service}, {f.mode.value}{_detail(t)})[/dim]")
    return mirrored


def _mark(t: Taken) -> str:
    """The status glyph of one taken playlist, as `reconcile` prints its own."""
    return "[green]+[/green]" if t.changed else "[dim]=[/dim]"


def _detail(t: Taken) -> str:
    """The counts worth a word: created, added, removed, unresolved."""
    parts = [
        "new" if t.created else "",
        f"+{t.added}" if t.added else "",
        f"-{t.removed}" if t.removed else "",
        f"{t.unresolved} not landed yet" if t.unresolved else "",
    ]
    return "".join(f", {p}" for p in parts if p)


class PickError(ValueError):
    """An import, follow or unfollow the owner asked for that cannot be done; nothing was written."""


def _views(s: Session, service: str, names: list[str]) -> list[SourcePlaylistView]:
    """The service's playlists of `names`, in order, each once; PickError naming every unknown one."""
    if service not in SERVICE_PROVIDERS:
        raise PickError(f"unknown service {service!r}: one of {', '.join(SERVICE_PROVIDERS)}")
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
        raise PickError(
            f"no {service} playlist named {', '.join(map(repr, unknown))} — `playlists list` names them"
        )
    return list(views.values())


def import_playlists(s: Session, service: str, names: list[str]) -> list[Taken]:
    """Take the named playlists of `service` once, new only (docs/model.md: import); flushes only.

    Every name is checked first, so an unknown one writes nothing. Re-importing adds only what the source
    playlist never listed before: a track the owner removed since stays removed.
    """
    return [take(s, view, FollowMode.NEW_ONLY) for view in _views(s, service, names)]


def follow_playlists(s: Session, service: str, names: list[str], mode: FollowMode) -> list[FollowedPlaylist]:
    """Follow the named playlists of `service` in `mode` (a new mode replaces the old); flushes only.

    One mirror per name: a name mirrored from one service is followed from no other service, in either
    mode — two overwriters would fight. Every name and that rule are checked before anything is written.
    """
    views = _views(s, service, names)
    for view in views:
        others = [
            f
            for f in s.scalars(select(FollowedPlaylist).filter_by(name_key=view.name_key))
            if f.service != service
        ]
        if others and (mode is FollowMode.MIRROR or any(f.mode is FollowMode.MIRROR for f in others)):
            taken = ", ".join(f"{f.service} ({f.mode.value})" for f in others)
            raise PickError(
                f"{view.name!r} is already followed from {taken}: a mirrored name is followed from one "
                "service only — unfollow it there first"
            )
    rows = []
    for view in views:
        row = s.scalars(
            select(FollowedPlaylist).filter_by(service=service, name_key=view.name_key)
        ).one_or_none()
        at = edit_time(row.decided_at if row else None)
        upsert_follow(s, follow(service, view.name, mode, at, DecisionOrigin.CLI))
        rows.append(
            s.scalars(select(FollowedPlaylist).filter_by(service=service, name_key=view.name_key)).one()
        )
    stash_mirror_snapshot(s)
    return rows


def unfollow_playlists(s: Session, service: str, names: list[str]) -> list[str]:
    """Stop following the named playlists of `service`; returns their names. Flushes only.

    The hub playlist and its tracks stay (unfollow only stops the flow), and so does the seen set, so a
    later import or follow still knows what the source listed. A name not followed is a PickError, before
    anything is written.
    """
    rows = []
    unknown = []
    for name in names:
        row = s.scalars(
            select(FollowedPlaylist).filter_by(service=service, name_key=playlist_key(name))
        ).one_or_none()
        if row is None:
            unknown.append(name)
        elif row not in rows:
            rows.append(row)
    if unknown:
        raise PickError(f"not followed from {service}: {', '.join(map(repr, unknown))}")
    for row in rows:
        s.delete(row)
    s.flush()
    stash_mirror_snapshot(s)
    return [row.name for row in rows]


def commit_or_flush(s: Session, dry_run: bool) -> None:
    """Commit one playlist's change; under a dry run only flush, so the close hook's rollback undoes it."""
    if dry_run:
        s.flush()
    else:
        s.commit()
