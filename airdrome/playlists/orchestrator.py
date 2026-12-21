"""Multi-remote playlist reconcile, over the read-write remotes (the player).

One pass that reconciles every canonical playlist against a set of writable remotes, in the
order given. For each playlist it gathers what each remote currently holds versus its base and
detects order-dependent (add-vs-remove) conflicts across remotes. Clean playlists auto-merge via
the pairwise engine in `sync.py`; conflicted ones are settled non-interactively by
`resolve_latest` — the last remote that edited each conflicted track wins — and applied by
forcing that membership outward. `sync` never prompts.

Sources are not remotes of this merge: their picked playlists are applied to the hub first
(`take.py`), and a mirrored one is passed in `forced`, so its hub membership overwrites the
remote's instead of merging with it.
"""

from collections.abc import Callable, Collection
from dataclasses import dataclass
from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from airdrome.console import console, done
from airdrome.enums import Source
from airdrome.models import Playlist, PlaylistLink, Track

from .adapter import ExternalPlaylist, PlaylistAdapter
from .conflicts import PlaylistConflict, RemoteState, detect_conflicts, resolve_latest, verdicts
from .names import matched_by_name, rename_hub
from .sync import _airdrome_canonical_ids, _apply_to_airdrome, _sync_pair, remote_membership


@dataclass
class _Ctx:
    """One remote's resolved state for a playlist, carried from pre-pass into apply."""

    adapter: PlaylistAdapter
    ext: ExternalPlaylist | None
    link: PlaylistLink | None
    theirs: list[int]
    base: list[int]


def _get_link(s: Session, playlist_id: int, remote: Source) -> PlaylistLink | None:
    return s.scalars(
        select(PlaylistLink).where(PlaylistLink.playlist_id == playlist_id, PlaylistLink.remote == remote)
    ).one_or_none()


def _links(s: Session, remote: Source) -> list[tuple[PlaylistLink, str]]:
    """Every link to `remote` that names a remote playlist, with that id (not the lazy-create window)."""
    rows = s.scalars(select(PlaylistLink).where(PlaylistLink.remote == remote).order_by(PlaylistLink.id))
    return [(link, link.external_id) for link in rows if link.external_id is not None]


def _label(remote: Source) -> str:
    """A remote's name as the owner reads it in a status line."""
    return remote.value.replace("_", " ").capitalize()


def _drop_deleted(s: Session, adapter: PlaylistAdapter) -> None:
    """A playlist deleted in a writable remote is deleted in airdrome: links and members cascade.

    A link with no external id is the window before a lazy create, not a deletion; `_links`
    leaves it out.
    """
    for link, ext_id in _links(s, adapter.remote):
        if adapter.get(ext_id) is not None:
            continue
        playlist = s.get(Playlist, link.playlist_id)
        s.delete(link)
        if playlist is not None:
            console.print(f"  [red]-[/red]  {playlist.name} (deleted in {_label(adapter.remote)})")
            s.delete(playlist)
    s.flush()


def _take_names(s: Session, adapter: PlaylistAdapter) -> None:
    """A playlist renamed in a writable remote is renamed in airdrome: the same hub playlist, link and base.

    Its name may be another playlist's too; the remote's id tells them apart.
    """
    names = {ext.id: ext.name for ext in adapter.list_playlists()}
    for link, ext_id in _links(s, adapter.remote):
        hub = s.get(Playlist, link.playlist_id)
        name = names.get(ext_id)
        if hub is None or name is None or name == hub.name:
            continue
        console.print(f"  [cyan]~[/cyan]  {hub.name} → {name} (renamed in {_label(adapter.remote)})")
        rename_hub(s, hub, name)


def _prepare_writable(s: Session, adapter: PlaylistAdapter, dry_run: bool) -> None:
    """Take a writable remote's deletions and renames into airdrome, before the loop; it is only read."""
    _drop_deleted(s, adapter)
    _take_names(s, adapter)
    _commit(s, dry_run)


def _gather(
    s: Session,
    playlist: Playlist,
    adapters: list[PlaylistAdapter],
    by_name: dict[Source, dict[int, str]],
) -> list[_Ctx]:
    """Resolve each remote's link, current playlist, and membership for one playlist."""
    ctxs: list[_Ctx] = []
    for adapter in adapters:
        link = _get_link(s, playlist.id, adapter.remote)
        ext = adapter.get(link.external_id) if (link and link.external_id) else None
        if link is None:
            # Not in the remote yet, as far as the ids say: its name may still find it (`matched_by_name`).
            # The empty base then unions both sides, and `_sync_pair` writes the link.
            ext_id = by_name[adapter.remote].get(playlist.id)
            ext = adapter.get(ext_id) if ext_id is not None else None
        theirs = remote_membership(adapter, ext)
        base = link.synced_track_ids if link else []
        ctxs.append(_Ctx(adapter, ext, link, theirs, base))
    return ctxs


def _report_resolution(s: Session, conflict: PlaylistConflict) -> None:
    """Name each auto-resolved track and the remote that won it, so `sync` isn't silent.

    One line per conflicted track — conflicts are rare, and a bare `Track.id` would say
    nothing at the terminal, so the ids are resolved to titles here.
    """
    decided = verdicts(conflict)
    if not decided:
        return
    titles = {
        t.id: f"{t.title} — {t.artist}" if t.artist else t.title
        for t in s.scalars(select(Track).where(Track.id.in_(decided)))
    }
    for track_id, (remote, _) in decided.items():
        console.print(
            f"  [yellow]![/yellow]  {conflict.playlist_name}: "
            f"{titles.get(track_id, f'#{track_id}')} → {remote.value}"
        )


def _make_ext(adapter: PlaylistAdapter, playlist: Playlist) -> Callable[[], ExternalPlaylist]:
    return lambda: adapter.create(playlist)


def _apply_auto(s: Session, playlist: Playlist, ctxs: list[_Ctx]) -> bool:
    changed = False
    for ctx in ctxs:
        if _sync_pair(s, ctx.adapter, playlist, ctx.ext, ctx.link, _make_ext(ctx.adapter, playlist)):
            changed = True
    return changed


def _apply_override(s: Session, playlist: Playlist, ctxs: list[_Ctx], final: list[int]) -> bool:
    """Force `final` as the playlist's membership and propagate it to every remote.

    Setting each remote's base to its current `theirs` makes the pairwise merge collapse
    to `final` (ours + theirs - theirs), so every remote is pushed to it — without a separate
    write-back code path. A remote playlist met for the first time (no link yet) gets a link
    with that base too, or the empty base would union its tracks back in.
    """
    changed = _airdrome_canonical_ids(s, playlist.id) != final
    if changed:
        _apply_to_airdrome(s, playlist.id, final)
    for ctx in ctxs:
        if ctx.link is not None:
            ctx.link.synced_track_ids = list(ctx.theirs)
            s.flush()
        elif ctx.ext is not None:
            ctx.link = PlaylistLink(
                playlist_id=playlist.id,
                remote=ctx.adapter.remote,
                external_id=ctx.ext.id,
                synced_track_ids=list(ctx.theirs),
                synced_at=datetime.now(UTC),
            )
            s.add(ctx.link)
            s.flush()
        if _sync_pair(s, ctx.adapter, playlist, ctx.ext, ctx.link, _make_ext(ctx.adapter, playlist)):
            changed = True
    return changed


def _pull_backend_only(s: Session, adapter: PlaylistAdapter, seen: set[str], dry_run: bool) -> int:
    """Create a hub playlist for each backend playlist Airdrome does not hold yet, its name taken or not."""
    pulled = 0
    for ext in adapter.list_playlists():
        if ext.id in seen:
            continue
        playlist = Playlist(name=ext.name, description=ext.comment)
        s.add(playlist)
        s.flush()
        try:
            _sync_pair(s, adapter, playlist, ext, None, lambda e=ext: e)
        except Exception:
            adapter.rollback()
            s.rollback()
            raise
        _commit(s, dry_run)
        console.print(f"  [cyan]<[/cyan]  {playlist.name}")
        pulled += 1
    return pulled


def _commit(s: Session, dry_run: bool) -> None:
    """Commit one playlist's reconcile; under a dry run only flush, so the close hook's rollback undoes it."""
    if dry_run:
        s.flush()
    else:
        s.commit()


def reconcile(
    s: Session,
    adapters: list[PlaylistAdapter],
    *,
    dry_run: bool = False,
    forced: Collection[int] = (),
) -> None:
    """Reconcile every canonical playlist against the writable `adapters`, in order.

    Single pass, no prompting: a playlist with no hard conflict auto-merges pairwise; a
    conflicted one is settled by `resolve_latest` and that membership forced outward. A playlist
    in `forced` (the ids of mirrored source playlists) skips the merge: its hub membership is
    pushed to every remote as is. Each playlist commits on its own (the backend has already
    committed its half); `dry_run` keeps every one of them in the session instead, and an adapter
    must be built with its own dry run.

    Each remote's deletions and renames come in first (`_prepare_writable`), before the playlists are
    listed, so the loop sees them. Two playlists of one name stay two (docs/model.md *Playlist*).
    """
    if any(not a.writable for a in adapters):
        raise ValueError("reconcile takes writable remotes only; sources go through playlists.take")
    for adapter in adapters:
        try:
            _prepare_writable(s, adapter, dry_run)
        except Exception:
            adapter.rollback()
            s.rollback()
            raise
    by_name = {a.remote: {hub.id: ext_id for ext_id, hub in matched_by_name(s, a).items()} for a in adapters}
    playlist_ids = list(s.scalars(select(Playlist.id).order_by(Playlist.name, Playlist.id)).all())

    changed = total = 0
    seen: dict = {a.remote: set() for a in adapters}
    for pid in playlist_ids:
        playlist = s.get(Playlist, pid)
        if playlist is None:  # deleted between the id scan and now
            continue
        ctxs = _gather(s, playlist, adapters, by_name)
        states = [RemoteState(c.adapter.remote, list(c.base), list(c.theirs)) for c in ctxs]
        conflicts = set() if pid in forced else detect_conflicts(states)
        try:
            if pid in forced:
                # A mirror: the remote's edits are overwritten, not merged (docs/model.md).
                had = _apply_override(s, playlist, ctxs, _airdrome_canonical_ids(s, playlist.id))
            elif conflicts:
                conflict = PlaylistConflict(
                    playlist_id=playlist.id,
                    playlist_name=playlist.name,
                    ours=_airdrome_canonical_ids(s, playlist.id),
                    states=states,
                    conflicts=conflicts,
                )
                had = _apply_override(s, playlist, ctxs, resolve_latest(conflict))
                _report_resolution(s, conflict)
            else:
                had = _apply_auto(s, playlist, ctxs)
        except Exception:
            for ctx in ctxs:
                ctx.adapter.rollback()
            s.rollback()
            raise
        _commit(s, dry_run)
        for ctx in ctxs:
            link = _get_link(s, playlist.id, ctx.adapter.remote)
            if link and link.external_id:
                seen[ctx.adapter.remote].add(link.external_id)
        changed += int(had)
        total += 1
        console.print(f"  {'[green]+[/green]' if had else '[dim]=[/dim]'}  {playlist.name}")

    # Remote-only playlists are pulled in (a source makes a playlist only through import or follow).
    for adapter in adapters:
        pulled = _pull_backend_only(s, adapter, seen[adapter.remote], dry_run)
        changed += pulled
        total += pulled

    done(f"{changed}/{total} playlists reconciled")
