"""Mirrors: a source playlist kept as a playlist of airdrome's own in the player.

docs/model.md *Mirror*. A mirror is a rule (`PlaylistMirror`) and the player's id of the playlist its first
run made. Only that id finds the playlist again: a rename in the player changes nothing, a deletion ends the
mirror (unless the player lost most of its playlists at once), and no playlist of the owner's is ever taken
for it.
"""

from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum

from rich.markup import escape
from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from airdrome.enums import DecisionOrigin
from airdrome.models import Playlist, PlaylistMirror, playlist_key

from .adapter import PlaylistAdapter
from .build import BuildError, Built, landed_tracks, make, plan_new, rewrite, source_views
from .copy import player_lost
from .source_remote import SourcePlaylistRemote


PREFIX = "🛬 "  # what the name of a playlist airdrome keeps starts with in the player
LOST = "the player lost most of its playlists; if you deleted them, run `airdrome sync navidrome --replace`"


class RunState(StrEnum):
    """How one mirror's run went."""

    BUILT = "built"
    UNCHANGED = "unchanged"
    STUCK = "stuck"
    """Not built this time: it waits for `land`, its name is taken, the export has no such playlist, or
    the player lost its playlists."""
    ENDED = "ended"
    """Its playlist was deleted in the player, so the mirror is gone too."""


@dataclass(frozen=True)
class MirrorRun:
    """One mirror's run: its source, how it went, why when it is stuck, and the build when there was one."""

    service: str
    name: str
    state: RunState
    reason: str | None = None
    built: Built | None = None

    def line(self) -> str:
        """The run as one status line, for the terminal and the server's log."""
        source = f"{self.service}: {escape(self.name)}"
        if self.state is RunState.ENDED:
            return f"  [red]-[/red]  {source} (its playlist was deleted in the player: the mirror ends)"
        if self.built is None:
            return f"  [yellow]?[/yellow]  {source} ({escape(self.reason or '')})"
        left_out = f", {len(self.built.no_song)} not in the player" if self.built.no_song else ""
        made = "new, " if self.built.created else ""
        mark = "[green]+[/green]" if self.built.changed else "[dim]=[/dim]"
        return f"  {mark}  {escape(self.built.name)} [dim]({source}, {made}{self.built.songs} songs{left_out})[/dim]"  # noqa: E501


def list_mirrors(s: Session, services: list[str] | None = None) -> list[PlaylistMirror]:
    """The owner's mirrors, of `services` only when given, by (service, name key)."""
    stmt = select(PlaylistMirror).order_by(PlaylistMirror.service, PlaylistMirror.name_key)
    if services is not None:
        stmt = stmt.where(PlaylistMirror.service.in_(services))
    return list(s.scalars(stmt))


def add_mirrors(
    s: Session, service: str, names: list[str], origin: DecisionOrigin = DecisionOrigin.CLI
) -> list[PlaylistMirror]:
    """Mirror the named playlists of `service` from now on; one mirrored already stays as it is. Flushes.

    One mirror per name: two services' playlists of one name would both want the same playlist in the
    player. Every name and that rule are checked before anything is written.
    """
    views = source_views(s, service, names)
    rows: list[PlaylistMirror] = []
    for view in views:
        same_name = s.scalars(select(PlaylistMirror).filter_by(name_key=view.name_key)).all()
        if other := next((m for m in same_name if m.service != service), None):
            raise BuildError(
                f"{view.name!r} is already mirrored from {other.service}: a name is mirrored from one "
                "service only — unmirror it there first"
            )
        rows.extend(
            same_name
            or [
                PlaylistMirror(
                    service=service,
                    name_key=view.name_key,
                    name=view.name,
                    decided_at=datetime.now(UTC),
                    origin=origin,
                )
            ]
        )
    s.add_all(rows)
    s.flush()
    return rows


def remove_mirrors(s: Session, service: str, names: list[str]) -> list[str]:
    """End the named mirrors; returns their names. Flushes only.

    The playlist stays in the player as it is, the owner's from now on. A name not mirrored is a BuildError,
    before anything is written.
    """
    rows: dict[str, PlaylistMirror] = {}
    unknown = []
    for name in names:
        key = playlist_key(name)
        row = s.scalars(select(PlaylistMirror).filter_by(service=service, name_key=key)).one_or_none()
        if row is None:
            unknown.append(name)
        else:
            rows[key] = row
    if unknown:
        raise BuildError(f"not mirrored from {service}: {', '.join(map(repr, unknown))}")
    for row in rows.values():
        s.delete(row)
    s.flush()
    return [row.name for row in rows.values()]


def run_mirrors(
    s: Session,
    adapter: PlaylistAdapter,
    mirrors: list[PlaylistMirror],
    *,
    dry_run: bool = False,
) -> list[MirrorRun]:
    """Rebuild each of `mirrors` in the player, one commit each.

    A mirror that cannot be built is reported and the others still run; a player that fails stops the run
    (`SubsonicError`), and what was built before it stays.
    """
    sources: dict[str, SourcePlaylistRemote] = {}
    runs: list[MirrorRun] = []
    for mirror_id in [m.id for m in mirrors]:
        try:
            run = _run(s, adapter, mirror_id, sources, dry_run=dry_run)
        except Exception:
            adapter.rollback()
            s.rollback()
            raise
        if run is not None:
            runs.append(run)
    return runs


def _run(
    s: Session,
    adapter: PlaylistAdapter,
    mirror_id: int,
    sources: dict[str, SourcePlaylistRemote],
    *,
    dry_run: bool,
) -> MirrorRun | None:
    """Rebuild one mirror; None when it was removed meanwhile.

    Its row is locked until the commit: the schedule and a `sync` are two processes, and two first runs at
    once would each make a playlist.
    """
    mirror = s.scalars(
        select(PlaylistMirror)
        .where(PlaylistMirror.id == mirror_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    ).one_or_none()
    if mirror is None:
        return None
    service, name = mirror.service, mirror.name
    ext = adapter.get(mirror.player_id) if mirror.player_id is not None else None
    if mirror.player_id is not None and ext is None:
        if player_lost(s, adapter):
            if not dry_run:
                s.commit()  # nothing to save: it lets the row's lock go
            return MirrorRun(service, name, RunState.STUCK, reason=LOST)
        if not dry_run:
            # Its copy too, now: runs with no sync between them would count it as one more playlist lost.
            s.execute(delete(Playlist).where(Playlist.player_id == mirror.player_id))
            s.delete(mirror)
            s.commit()
        return MirrorRun(service, name, RunState.ENDED)
    if service not in sources:
        sources[service] = SourcePlaylistRemote(s, service)
    view = sources[service].get(mirror.name_key)
    try:
        if view is None:
            raise BuildError("not in the imported export")
        tracks = landed_tracks(view)
        if ext is None:
            new = plan_new(adapter, PREFIX + name, tracks)
            built = make(s, adapter, new, mirror=mirror, dry_run=dry_run)
        else:
            built = rewrite(s, adapter, ext, tracks, dry_run=dry_run)
    except BuildError as exc:  # raised before any write; the commit only lets the row's lock go
        if not dry_run:
            s.commit()
        return MirrorRun(service, name, RunState.STUCK, reason=str(exc))
    state = RunState.BUILT if built.changed else RunState.UNCHANGED
    return MirrorRun(service, name, state, built=built)
