"""Unify: build canonical ``Track`` records from imported source data.

``do_unify`` runs its idempotent stages in order. Each one turns *source*
rows (whatever a given import wrote) into the canonical records the rest of Airdrome uses:

1. **Source tracks** — every ``SourceTrack`` (Apple XML, Apple Media Services, Spotify, …) becomes
   or joins a canonical ``Track`` keyed on title/artist/album/album_artist; then its on-disk
   copies are bound to it (see "binding files", below; only Apple XML rows by path).
2. *(no stage)* Source playlists make no canonical ``Playlist`` here: only ``playlists import`` and
   ``follow`` take one (``playlists/take.py``).
3. **Orphan files** — ``TrackFile`` rows that *no* source claimed (e.g. scanned from disk but
   never imported) go through the identity ladder (``ladder.resolve_file``): recording id →
   fingerprint → tags, a new ``Track`` from tags being the last resort.
4. **Key-less source tracks** — a non-iTunes-XML ``SourceTrack`` with no album artist (Spotify never has
   one) skips stage 1 and joins here the one track of its title, artist and album, once every source
   and file above is a track (``unify_keyless_source_tracks``; docs/model.md *Track*).

Binding files — the subtle part
--------------------------------
A ``TrackFile`` carries both an on-disk ``source_path`` (named by the Apple app / a prior
organize run) and its own embedded tags (``title``/``artist``/…, read by ``enrich``). Those two
can disagree: tags get edited, go stale, or are missing entirely. So files reach their track
through **two complementary passes with different join keys**, in this order:

  1. By **filename** (stage 1, ``_bind_track_files``): ``possible_locations`` rebuilds the Apple
     on-disk path from the *source's* metadata and tail-matches ``source_path`` through an in-memory
     index (``PathTailIndex``). This binds a file to its source track even when the file's own tags
     are messy or absent.
  2. By **the ladder** (stage 3, ``_unify_orphan_files``): whatever the filename pass left unbound
     is resolved by its recording id, then its fingerprint, then its embedded tags.

Pass 1 is not redundant with pass 2: dropping it would re-route tag-divergent files into pass 2,
whose tags rung would mint a *second* canonical track from the tags — leaving one track with the
source data and no file, and a duplicate with the file and no source data. (Fingerprints cannot
rescue those: an Apple source track has no audio to compare.)

"Idempotent" means re-running unify only fills gaps: existing canonical records are reused and
their NULL fields backfilled, never duplicated — except a hashed field of a stored dedup group's
member (``ladder.backfill``). Stage 1 uses ``upsert_track`` for that get-or-create-then-backfill
logic; stage 3's ladder splits the two, backfilling only a track it binds to.
"""

from collections import Counter
from collections.abc import Iterator

from rich.progress import Progress, TaskID, TextColumn
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from airdrome.cloud.sources import SourceTrack
from airdrome.console import console, detail, make_progress
from airdrome.enums import BindMethod, Source
from airdrome.library.enrich import fingerprint_files
from airdrome.library.ladder import LadderContext, backfill, resolve_file, upsert_track
from airdrome.library.pathindex import PathTailIndex
from airdrome.models import AwareDatetime, Track, TrackFile, VersionLabel


def _progress(summary: str) -> Progress:
    """A stage progress bar: the standard bar plus a per-stage summary column."""
    return make_progress(TextColumn(summary))


# ── Stage 1: source tracks ─────────────────────────────────────────────────────


def _bind_track_files(source_track: SourceTrack, s: Session, index: PathTailIndex) -> list[TrackFile]:
    """Bind unbound TrackFiles whose on-disk path matches this source track's Apple naming.

    This is the *filename* binding pass (see module docstring): it joins on ``source_path``, not
    on the file's embedded tags, so it still works when those tags diverge from the source. The
    path-tail ``index`` was built once per run; each bound file is claimed in it so no second
    source track can take it.
    """
    # Only the iTunes XML names Apple's on-disk layout: rebuilding an Apple path from another source's
    # metadata (Spotify, the Media Services export) could bind a file that merely path-matches. The ladder
    # still binds those rows' tracks by tags.
    if source_track.provider is not Source.APPLE_XML:
        return []
    # One rel_path can hit several files (same tail under different roots) and overlapping
    # possible_locations can re-hit the same file — hence dict keyed by id to dedup.
    # Matching is case-insensitive (the rebuilt path and the stored one routinely differ in case)
    # and on a component boundary; '_' stays literal (paths sanitize '/' to '_', e.g. "AC_DC").
    ids: dict[int, None] = {}
    for rel_path in source_track.possible_locations(max_suffix=2):
        ids.update(dict.fromkeys(index.lookup(rel_path)))
    if not ids:
        return []
    # A file the owner labeled is not this source's unversioned track: it is left to the ladder, which binds
    # it to its version track.
    labeled = select(VersionLabel.id).where(VersionLabel.content_hash == TrackFile.content_hash).exists()
    stmt = (
        select(TrackFile)
        .where(TrackFile.id.in_(ids), TrackFile.track_id.is_(None), ~labeled)
        .order_by(TrackFile.id)
    )
    tfs = list(s.scalars(stmt))
    for tf in tfs:
        # The path is rebuilt from the source track's own metadata, so it outranks tag evidence.
        tf.bind_method = BindMethod.APPLE_PATH
        tf.bind_confidence = 0.9
        index.claim(tf.id)
    return tfs


def expects_local_file(st: SourceTrack) -> bool:
    """Whether a local audio file is expected on disk for this source track.

    File binding is attempted for every source track regardless; this helper only encodes the
    "a local copy should exist" expectation (XML tracks not added from Apple Music; MS tracks with
    a known audio extension) so a missing match can be surfaced.
    """
    if st.provider == Source.APPLE_XML:
        return not st.extra.get("apple_music", False)
    return False


def _source_defaults(st: SourceTrack) -> dict:
    """The Track fields a source row fills: a new track's values, or NULLs it backfills on an existing one."""
    return {
        "track_n": st.track_number,
        "disc_n": st.disc_number,
        "compilation": st.compilation,
        "year": st.year,
        "duration": round(st.duration_ms / 1000) if st.duration_ms else None,
        "loved": st.loved or None,
        "album_loved": st.album_loved or None,
        "rating": st.rating if not st.rating_computed else None,
        "album_rating": st.album_rating if not st.album_rating_computed else None,
        "date_added": st.date_added,
    }


# A source row with no album artist from a provider whose export has no such field (Spotify) or may omit
# it (Apple Media Services): it does not know the album artist, so it names the one track of its title,
# artist and album (docs/model.md *Track*). The iTunes XML is excluded: an empty album artist there is a
# real value, and its rows must stay in stage 1, where their path binding runs before the ladder.
_KEYLESS = (SourceTrack.album_artist.is_(None)) & (SourceTrack.provider != Source.APPLE_XML)


def _unify_source_tracks(s: Session) -> Iterator[tuple[bool, bool, int]]:
    """Yield ``(created, updated, n_files_bound)`` per unlinked SourceTrack as it is unified.

    Key-less rows (``_KEYLESS``) are left for ``unify_keyless_source_tracks``, after the orphan files.
    """
    # Process in insertion order: makes runs reproducible and gives a deterministic "first import wins"
    # for canonical metadata — the earliest-inserted source row creates the Track and sets its defaults,
    # later siblings only backfill NULLs (see upsert_track).
    index = PathTailIndex.build(s)
    stmt = select(SourceTrack).where(SourceTrack.track_id.is_(None), ~_KEYLESS).order_by(SourceTrack.id)
    for st in s.scalars(stmt):
        st: SourceTrack
        track, created, updated = upsert_track(
            s,
            title=st.title,
            artist=st.artist,
            album=st.album,
            album_artist=st.album_artist,
            # A source names no version: its entry is the unversioned track, never a labeled twin.
            version="",
            defaults=_source_defaults(st),
        )
        st.track = track

        # Rely on FS discovery for everyone; the flag only tells us whether to complain on a miss.
        # Appends stay idempotent without a membership check here: _bind_track_files dedups within a
        # call and only returns unbound files, and the per-source-track flush below sets track_id so
        # the next source track's guard skips files already claimed.
        tfs = _bind_track_files(st, s, index)
        for tf in tfs:
            track.files.append(tf)
        # Warn only on a genuine miss. The same physical file usually has two source rows (Apple XML
        # *and* Apple MS) that resolve to one canonical track; whichever is processed first binds the
        # file, leaving none for the second. Checking ``track.files`` — populated by that sibling —
        # avoids a spurious "not found" for a file that is, in fact, already bound to this track.
        if not tfs and not track.files and expects_local_file(st):
            # Verbose-only: a large XML import misses many files, which would swamp the bar.
            detail(f"[dim yellow]not found: {st.possible_locations()[0]!r}[/dim yellow]")

        s.flush()
        yield created, updated, len(tfs)


def unify_source_tracks(
    s: Session, progress: Progress | None = None, task: TaskID | None = None
) -> tuple[int, int, int]:
    """Create canonical Tracks from SourceTracks and bind matching files. Returns
    ``(created, updated, files_bound)``."""
    created = updated = files_bound = 0
    for was_created, was_updated, n_files in _unify_source_tracks(s):
        created += was_created
        updated += was_updated
        files_bound += n_files
        if progress is not None:
            progress.update(task, advance=1, created=created, updated=updated, files_bound=files_bound)
    return created, updated, files_bound


# ── Stage 4: key-less source tracks ────────────────────────────────────────────


def _same_title_artist_album(s: Session, st: SourceTrack) -> list[Track]:
    """Unversioned tracks with ``st``'s raw title, artist and album, whatever their album artist.

    Raw and NULL-safe, like the natural key (NULLS NOT DISTINCT): no case folding, since decisions name
    tracks by these raw values. At most two are read — the caller only tells one from several.
    """
    # `== None` renders `IS NULL` (as in `get_or_create`), which, unlike IS NOT DISTINCT FROM, can use the
    # natural key's unique index: title, artist, album is its leading prefix.
    stmt = (
        select(Track)
        .where(
            Track.title == st.title,
            Track.artist == st.artist,
            Track.album == st.album,
            Track.version == "",
        )
        .order_by(Track.id)
        .limit(2)
    )
    return list(s.scalars(stmt))


def unify_keyless_source_tracks(s: Session) -> Counter[str]:
    """Link every unlinked key-less source row (``_KEYLESS``) to its track; count the outcomes.

    Runs after the orphan files, so every source and file of this ``land`` is already a track and the
    result does not depend on import order. Exactly one track of the row's title, artist and album:
    ``joined`` (backfilled from the row, as ``upsert_track`` does). None: ``created`` — its own track,
    no album artist. Several: ``unsure`` — its own track (get-or-created), no guess.
    """
    stats: Counter[str] = Counter()
    stmt = select(SourceTrack).where(SourceTrack.track_id.is_(None), _KEYLESS).order_by(SourceTrack.id)
    for st in s.scalars(stmt):
        st: SourceTrack
        defaults = _source_defaults(st)
        candidates = _same_title_artist_album(s, st)
        if len(candidates) == 1:
            track = candidates[0]
            stats["joined"] += 1
            stats["updated"] += backfill(track, defaults)
        else:
            track, _created, updated = upsert_track(
                s,
                title=st.title,
                artist=st.artist,
                album=st.album,
                album_artist=None,
                version="",
                defaults=defaults,
            )
            stats["unsure" if candidates else "created"] += 1
            stats["updated"] += updated
        st.track = track
        # Flushed per row: the next row of the same song must see the track this one made.
        s.flush()
    return stats


# ── Source playlists: no stage ─────────────────────────────────────────────────
# `land` makes no playlist: only `playlists import` / `follow` take one from a source (docs/model.md,
# *Taking playlists from a source*), so a re-landed snapshot can never bring back a removed track.


def newest_first(date_modified: AwareDatetime | None) -> tuple[bool, float]:
    """Sort key putting the newest `date_modified` first and undated rows last."""
    return (date_modified is None, -date_modified.timestamp() if date_modified else 0)


# ── Stage 3: orphan files ───────────────────────────────────────────────────────


def _unify_orphan_files(s: Session, progress: Progress, task: TaskID) -> LadderContext:
    """Resolve every TrackFile the filename pass left unbound through the identity ladder.

    Returns the run's ``LadderContext``, whose ``stats`` count created/updated tracks, files left
    ``unbound``, and bindings per method. Files lacking a fingerprint get one first, so ``land`` works
    without a prior ``maint enrich``; a file that cannot be fingerprinted still reaches the tags rung.
    """
    # Insertion order for reproducibility, mirroring the source-track stage. No title filter: a file
    # with junk or missing tags can still resolve by recording id or fingerprint.
    orphans = list(s.scalars(select(TrackFile).where(TrackFile.track_id.is_(None)).order_by(TrackFile.id)))
    # A missing file cannot be fingerprinted; skip it rather than spawn fpcalc just to fail.
    unprinted = [tf for tf in orphans if tf.fingerprint is None and tf.absolute_path.is_file()]
    if unprinted:
        console.print(f"  fingerprinting {len(unprinted)} unbound file(s)")
        fingerprint_files(s, unprinted)

    ctx = LadderContext.build(s)
    pending: list[TrackFile] = []
    for tf in orphans:
        if resolve_file(s, tf, ctx) is None:
            pending.append(tf)
        s.flush()
        progress.update(task, advance=1, created=ctx.stats["created"], updated=ctx.stats["updated"])
    # A title-less file resolved before its tagged sibling found nothing in ctx yet; the sibling's
    # binding may now match it (and that binding may enable another). Retry until a pass binds none,
    # so one land binds what a second land would.
    while pending:
        still = [tf for tf in pending if resolve_file(s, tf, ctx) is None]
        s.flush()
        if len(still) == len(pending):
            break
        pending = still
    ctx.stats["unbound"] = len(pending)
    return ctx


# ── Orchestration ───────────────────────────────────────────────────────────────


def do_unify(s: Session) -> None:
    """Run the unify stages (source tracks, orphan files, key-less source tracks); print a summary each."""
    track_count = s.scalars(
        select(func.count()).select_from(SourceTrack).where(SourceTrack.track_id.is_(None), ~_KEYLESS)
    ).one()

    with _progress(
        "[green]{task.fields[created]} new[/green]  "
        "[yellow]{task.fields[updated]} updated[/yellow]  "
        "[cyan]{task.fields[files_bound]} files bound[/cyan]"
    ) as progress:
        task = progress.add_task("Tracks", total=track_count, created=0, updated=0, files_bound=0)
        created, updated, files_bound = unify_source_tracks(s, progress, task)

    # Counted after stage 1, which binds many of them; whatever is still unbound enters the ladder.
    orphan_count = s.scalars(
        select(func.count()).select_from(TrackFile).where(TrackFile.track_id.is_(None))
    ).one()
    with _progress(
        "[green]{task.fields[created]} new[/green]  [yellow]{task.fields[updated]} updated[/yellow]"
    ) as progress:
        task = progress.add_task("Orphan files", total=orphan_count, created=0, updated=0)
        ladder = _unify_orphan_files(s, progress, task).stats

    console.print(
        f"  Tracks: [green]{created} new[/green]  [yellow]{updated} updated[/yellow]  "
        f"[cyan]{files_bound} files bound[/cyan]\n"
        f"  Orphan files: [green]{ladder['created']} new[/green]  "
        f"[yellow]{ladder['updated']} updated[/yellow]  [red]{ladder['unbound']} left unbound[/red]  "
        f"[cyan]by {_method_summary(ladder)}[/cyan]"
        # Bound beside a file they are not surely the same as: never main until the owner decides.
        + (f"\n  [yellow]{ladder['unsure']} unsure[/yellow] — see `review_pairs`" if ladder["unsure"] else "")
    )
    # No progress bar: one indexed lookup per row, and none at all on a land that adds no key-less source.
    keyless = unify_keyless_source_tracks(s)
    if keyless.total():
        console.print(
            f"  Without album artist: [cyan]{keyless['joined']} joined[/cyan]  "
            f"[green]{keyless['created']} new[/green]  [yellow]{keyless['unsure']} unsure[/yellow] "
            "(several tracks of that title, artist and album)"
        )


def _method_summary(stats: Counter[str]) -> str:
    """``method n`` pairs for the ladder's bindings, in rung order; ``none`` when nothing was bound."""
    parts = [f"{m} {stats[m]}" for m in BindMethod if stats[m]]
    return ", ".join(parts) or "none"
