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
from airdrome.models import Playlist, PlaylistLink, Track, playlist_key

from .adapter import ExternalPlaylist, PlaylistAdapter
from .conflicts import PlaylistConflict, RemoteState, detect_conflicts, resolve_latest, verdicts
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


def _oldest(ext: ExternalPlaylist) -> tuple[bool, float, str]:
    """Sort key: the oldest `created_at` first, undated last, then by id."""
    return (ext.created_at is None, ext.created_at.timestamp() if ext.created_at else 0.0, ext.id)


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


def _fold_duplicates(s: Session, adapter: PlaylistAdapter) -> bool:
    """Fold same-name playlists of a writable remote into one and delete the emptied ones.

    The survivor is the one linked to the hub playlist of that name, else any linked one, else the
    oldest. Each other one's tracks the survivor lacks are appended (the survivor's own repeats
    stay). A folded-away playlist that was linked to another hub playlist (renamed into this name)
    loses its link, so that hub playlist is re-created, not read as deleted. Smart and file-backed
    playlists are never folded. The remote is written after airdrome's links are flushed; the
    caller commits airdrome first, so a crash between the two leaves duplicates to fold again,
    never a link to a deleted playlist.
    """
    linked = {ext_id: link for link, ext_id in _links(s, adapter.remote)}
    hub_key: dict[str, str] = {}
    for ext_id, link in linked.items():
        hub = s.get(Playlist, link.playlist_id)
        if hub is not None:
            hub_key[ext_id] = hub.name_key

    groups: dict[str, list[ExternalPlaylist]] = {}
    for ext in adapter.list_playlists():
        groups.setdefault(playlist_key(ext.name), []).append(ext)

    folded = False
    for key, exts in groups.items():
        if len(exts) < 2:
            continue
        for ext in exts:
            if ext.locked:
                console.print(f"  [yellow]![/yellow]  {ext.name} (smart or file-backed — not folded)")
        plain = [e for e in exts if not e.locked]
        if len(plain) < 2:
            continue
        survivor = min(plain, key=lambda e: (hub_key.get(e.id) != key, e.id not in linked, *_oldest(e)))
        have = {ref.id for ref in adapter.get_track_refs(survivor.id)}
        for other in sorted((e for e in plain if e is not survivor), key=_oldest):
            for ref in adapter.get_track_refs(other.id):
                if ref.id not in have:
                    adapter.add_track(survivor.id, ref)
                    have.add(ref.id)
            adapter.delete(other.id)
            if (link := linked.get(other.id)) is not None:
                s.delete(link)
            folded = True
            console.print(f"  [cyan]~[/cyan]  {other.name} folded into {survivor.name}")
    s.flush()
    return folded


def _follow_renames(s: Session, adapter: PlaylistAdapter) -> None:
    """A playlist renamed in a writable remote is a new playlist: move its link to that name.

    The link moves to the hub playlist of the new name (created if missing) with an empty base,
    so the next merge unions instead of reading the new hub playlist's empty list as deletions.
    The old hub playlist, now unlinked, is re-created in the remote on this sync. A case-only
    change keeps the name key and is not a rename.
    """
    moves: list[tuple[str, ExternalPlaylist]] = []
    for link, ext_id in _links(s, adapter.remote):
        ext = adapter.get(ext_id)
        hub = s.get(Playlist, link.playlist_id)
        if ext is None or hub is None or playlist_key(ext.name) == hub.name_key:
            continue
        moves.append((hub.name, ext))
        s.delete(link)
    s.flush()
    for old_name, ext in moves:
        target, _ = Playlist.get_or_create(
            s, defaults={"name": ext.name, "description": ext.comment}, name_key=playlist_key(ext.name)
        )
        if _get_link(s, target.id, adapter.remote) is None:
            s.add(
                PlaylistLink(
                    playlist_id=target.id,
                    remote=adapter.remote,
                    external_id=ext.id,
                    synced_track_ids=[],
                    synced_at=datetime.now(UTC),
                )
            )
        console.print(f"  [cyan]~[/cyan]  {old_name} → {ext.name} (renamed in {_label(adapter.remote)})")
    s.flush()


def _prepare_writable(s: Session, adapter: PlaylistAdapter, dry_run: bool) -> None:
    """Bring a writable remote's playlists in line with "a playlist is its name", before the loop.

    Deletions first (a vanished playlist must not be mistaken for a fold or a rename), then
    folds, then renames. Airdrome is committed before the remote (see `_fold_duplicates`).
    """
    _drop_deleted(s, adapter)
    folded = _fold_duplicates(s, adapter)
    _follow_renames(s, adapter)
    _commit(s, dry_run)
    if folded:
        adapter.commit()  # under a dry run the adapter discards it


def _unlinked_by_key(s: Session, adapter: PlaylistAdapter) -> dict[str, ExternalPlaylist]:
    """A writable remote's playlists no hub playlist links yet, by name key (locked ones left out).

    With two of one name (only under a dry run, where folds were discarded) the oldest is taken.
    """
    linked = {ext_id for _, ext_id in _links(s, adapter.remote)}
    found: dict[str, ExternalPlaylist] = {}
    for ext in sorted(adapter.list_playlists(), key=_oldest):
        if ext.id not in linked and not ext.locked:
            found.setdefault(playlist_key(ext.name), ext)
    return found


def _gather(
    s: Session,
    playlist: Playlist,
    adapters: list[PlaylistAdapter],
    unlinked: dict[Source, dict[str, ExternalPlaylist]],
) -> list[_Ctx]:
    """Resolve each remote's link, current playlist, and membership for one playlist."""
    ctxs: list[_Ctx] = []
    for adapter in adapters:
        link = _get_link(s, playlist.id, adapter.remote)
        ext = adapter.get(link.external_id) if (link and link.external_id) else None
        if link is None:
            # A playlist is its name: a remote with no link yet is looked up by the name key. The
            # empty base then unions both sides, and `_sync_pair` writes the link.
            ext = unlinked[adapter.remote].pop(playlist.name_key, None)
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
    """Create canonical playlists for backend playlists Airdrome doesn't mirror yet.

    Get-or-create by name key: a hub playlist of that name that already holds a link to this remote
    keeps it (the backend has a second same-name playlist only under a dry run, where the fold was
    discarded, or when it is smart or file-backed), so the backend playlist is skipped.
    """
    pulled = 0
    for ext in adapter.list_playlists():
        if ext.id in seen:
            continue
        playlist, created = Playlist.get_or_create(
            s, defaults={"name": ext.name, "description": ext.comment}, name_key=playlist_key(ext.name)
        )
        if not created and _get_link(s, playlist.id, adapter.remote) is not None:
            continue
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

    Each remote is first brought in line with "a playlist is its name" (deletions, folds,
    renames: `_prepare_writable`), before the playlists are listed, so a hub playlist deleted or
    created there is seen by the loop.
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
    unlinked = {a.remote: _unlinked_by_key(s, a) for a in adapters}
    playlist_ids = list(s.scalars(select(Playlist.id).order_by(Playlist.name)).all())

    changed = total = 0
    seen: dict = {a.remote: set() for a in adapters}
    for pid in playlist_ids:
        playlist = s.get(Playlist, pid)
        if playlist is None:  # deleted between the id scan and now
            continue
        ctxs = _gather(s, playlist, adapters, unlinked)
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
