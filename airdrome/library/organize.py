import shutil
from collections.abc import Callable
from datetime import datetime
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session, object_session

from airdrome.console import console, detail, done, make_progress
from airdrome.library import COPIES_SUBDIR, MAIN_SUBDIR, MUSIC_SUBDIR
from airdrome.library.removal import lock
from airdrome.models import Track, TrackFile, TrackGroup
from airdrome.normalize.dedup.store import main_choices


class FileOrganizer:
    """Places bound files under `dst_dir`, one destination per track.

    Under `dry_run` nothing on disk is touched — no directories created, no bytes
    moved or copied — but everything else runs: preconditions are still checked and
    `TrackFile.library_path` is still written, so the reported count and paths are the
    ones a real run would produce. Undoing those DB writes is the caller's job (the CLI
    rolls the session back).

    Every file gets its own `library_path`. The organizer keeps a run-wide set of taken paths
    (`_taken`), seeded by `organize()` from every placed file and added to as soon as a path is
    planned, so two tracks of one run never plan the same destination — even under a dry run, which
    writes nothing to disk. A taken path sends the file to the next free number (`Title 2.mp3`).
    """

    def __init__(self, dst_dir: Path, copy: bool = False, dry_run: bool = False) -> None:
        self.dst_dir = dst_dir
        self.copy = copy
        self.dry_run = dry_run
        # Casefolded relative paths: placed in the DB or planned in this run. Casefolding keeps the
        # library portable to a case-insensitive filesystem, where `Love.mp3` and `love.mp3` are one file.
        # None until seeded: `organize()` reseeds it per run, a bare `transfer_track` seeds it on first use.
        self._taken: set[str] | None = None
        # The owner's main file choices, loaded by `organize()` or the first bare `transfer_track`.
        self._choices: dict[str, datetime] | None = None

    @staticmethod
    def _key(rel: Path) -> str:
        """The `_taken` key of a library-relative path."""
        return str(rel).casefold()

    def _seed_taken(self, s: Session | None) -> set[str]:
        """Reset `_taken` to every `library_path` already recorded in the DB (empty without a session)."""
        self._taken = set()
        if s is not None:
            placed = s.scalars(select(TrackFile).where(TrackFile.library_path.is_not(None)))
            # A quarantined file keeps its old path, so an undo puts it back where it was.
            self._taken = {self._key(p) for f in placed if (p := f.place) is not None}
        return self._taken

    @property
    def taken(self) -> set[str]:
        """The run's taken paths; an unseeded organizer has none (see `transfer_track`)."""
        if self._taken is None:
            self._taken = set()
        return self._taken

    def _claim(self, tf: TrackFile, rel: Path) -> None:
        """Record `rel` as `tf`'s library path, releasing the path it held before."""
        if tf.library_path is not None:
            self.taken.discard(self._key(tf.library_path))
        self.taken.add(self._key(rel))
        tf.library_path = rel

    def _free_rel(self, subdir: str, t: Track, ext: str, start: int) -> Path:
        """The first path for `t` under `subdir` no file holds: the plain name, then `start`, `start+1`, ….

        The plain name is refused (FileExistsError) when a file the DB does not know sits there: a
        crashed run leaves its copies on disk, and numbering past them would quietly duplicate the
        library. A numbered candidate on disk is skipped instead ("Love 2" may be a real song).
        The returned path is added to `_taken` at once, so the next call in this run cannot plan it.
        """
        suffix = 0
        while True:
            rel = Path(subdir) / MUSIC_SUBDIR / t.generate_relative_path(ext=ext, suffix=suffix)
            key = self._key(rel)
            if key not in self.taken:
                if not (self.dst_dir / rel).exists():
                    self.taken.add(key)
                    return rel
                if suffix == 0:
                    raise FileExistsError(f"Destination file already exists: {self.dst_dir / rel}")
            suffix = start if suffix == 0 else suffix + 1

    @property
    def choices(self) -> dict[str, datetime]:
        """The owner's main file choices (content hash -> when chosen); empty until loaded."""
        if self._choices is None:
            self._choices = {}
        return self._choices

    def split_main_copies(
        self, files: list[TrackFile], main_tf: TrackFile
    ) -> tuple[TrackFile, list[TrackFile]]:
        """Split `files` into `main_tf` (the group's `pick_main`) and the copies, setting `is_main` on all."""
        if len(files) > 1:
            copies = [tf for tf in files if tf is not main_tf]
            # Per-file detail is verbose-only: on a large library this fires for many tracks and
            # would bury the progress bar. The chosen main is recorded on disk regardless.
            detail("[dim]multiple files — picking best:[/dim]")
            for tf in files:
                marker = "[green]✓[/green]" if tf.id == main_tf.id else " "
                detail(f"[dim]  {marker} {tf.source_path}[/dim]")
        else:
            copies = []

        # Set the flag authoritatively over the group's files so a re-organize
        # after a dedup change can never leave two files marked main.
        main_tf.is_main = True
        for tf in copies:
            tf.is_main = False
        return main_tf, copies

    def transfer(
        self, src_abs: Path, dst_abs: Path, *, copy: bool | None = None, vacated: bool = False
    ) -> Path:
        """
        Move a file from `src_abs` to `dst_dir_mains/dst_rel`.

        `copy` overrides the organizer's mode for this one file (None keeps it). `vacated` says
        `dst_abs` is freed earlier in the same operation: a real run has already emptied it, while a
        dry run still sees the old file there and must not report that as a collision.

        Return the real absolut path of the moved destination file.

        Both preconditions are checked even under `dry_run` — surfacing a missing source
        or an occupied destination is the point of a dry run. Two tracks of one run never
        reach here with the same destination: the caller plans paths against the run's
        taken set (`_free_rel`), which a dry run fills just as a real run does.
        """

        if not src_abs.exists():
            # source file does not exist, ignore
            raise FileNotFoundError(f"Source file does not exist: {src_abs}")

        if dst_abs.exists() and not (self.dry_run and vacated):
            raise FileExistsError(f"Destination file already exists: {dst_abs}")

        if self.dry_run:
            # Report the path a real run would produce, without creating anything.
            return dst_abs

        dst_abs.parent.mkdir(parents=True, exist_ok=True)

        copy = self.copy if copy is None else copy
        # copy2, not copy: the copy keeps the source's mtime, which is date-added evidence that would
        # otherwise turn into the organize time and be lost once the source folder is gone.
        new = shutil.copy2(src_abs, dst_abs) if copy else shutil.move(src_abs, dst_abs)
        # return a real path, with the correct case
        return new.resolve()

    def transfer_file(self, tf: TrackFile, dst_rel: Path) -> Path | None:
        """
        Transfer a single file to a destination directory.

        Write the relative library path to the TrackFile instance library path.
        Return the relative path of the transferred file if it was transferred, None otherwise.
        """
        if tf.library_path and (self.dst_dir / tf.library_path).exists():
            return None

        dst_abs_real = self.transfer(
            src_abs=tf.source_path,
            dst_abs=self.dst_dir / dst_rel,
        )
        dst_rel_real = dst_abs_real.relative_to(self.dst_dir)
        self._claim(tf, dst_rel_real)
        return dst_rel_real

    def transfer_track(self, t: Track) -> Path | None:
        """
        Transfer track files to destination directories.

        The main track file is transferred to the library directory.
        Other files that also represent the track are transferred to the library copies directory.

        A file the owner removed is no file of the group here: it is never placed, moved or picked.

        :return: The relative path of the transferred main track file. When the main was already placed
            and only manually folded files (outside the main candidates) were placed into Copies/, the
            main's existing path. None, if no transfer happened.
        """
        if t.canon:
            # Do not handle twins, they will be handled together with their canon track
            return self.transfer_track(t.canon)

        if self._taken is None:
            # A bare call outside `organize()`: still plan against every path the DB holds.
            self._seed_taken(object_session(t))
        if self._choices is None and (s := object_session(t)) is not None:
            self._choices = main_choices(s)

        group = TrackGroup.of(t)
        files = group.live_files  # of the whole group; what the owner removed stays out
        if not files:
            return None

        # The owner's chosen file, else the best of the canon's core, so a manually folded file never
        # displaces it (`TrackGroup.pick_main`, the same pick as dedup's main recompute).
        candidates = group.main_candidates()
        best = group.pick_main(self.choices)
        assert best is not None  # `files` is not empty here
        placed = self._placed_main(files)
        if placed is not None and best is not placed and not self._in_library(best):
            # The best file is unplaced (an upgrade arrived) or sits in Copies/ (the player never sees it
            # there): swap it into the group's Library/ path rather than collide (#55).
            self.swap_upgrade(placed, best, t)
            for copy_tf in files:
                if copy_tf.library_path is None:
                    ext = copy_tf.source_path.suffix[1:]
                    self.transfer_file(copy_tf, dst_rel=self._free_copy_rel(t, ext))
            self.evict_copies(best, files, t)
            return best.library_path

        main_tf, copies = self.split_main_copies(files, best)

        # main file: plan a path only when it has none yet, so a placed main never books a phantom number
        new_path = None
        if main_tf.library_path is None or not (self.dst_dir / main_tf.library_path).exists():
            if main_tf.library_path is not None:
                # A recorded path whose file is gone: it is this file's own, so it must not count as taken.
                self.taken.discard(self._key(main_tf.library_path))
            dst_rel = self._free_rel(MAIN_SUBDIR, t, ext=main_tf.source_path.suffix[1:], start=2)
            new_path = self.transfer_file(main_tf, dst_rel=dst_rel)
        elif not self._in_library(main_tf):
            # The main sits in Copies/ and no file of the group holds Library/ (a rebuild carried its old
            # path over): the player cannot see it, so it moves to a free Library/ path (#55).
            new_path = self.relocate_main(main_tf, t)
        if not new_path:
            # The main already sits on disk. Only files folded in manually (outside the main
            # candidates) that have no place yet go to Copies/; any other unplaced file is left alone.
            pending = [
                tf for tf in copies if tf.library_path is None and not any(tf is c for c in candidates)
            ]
            for copy_tf in pending:
                ext = copy_tf.source_path.suffix[1:]
                self.transfer_file(copy_tf, dst_rel=self._free_copy_rel(t, ext))
            evicted = self.evict_copies(main_tf, files, t)
            return main_tf.library_path if pending or evicted else None

        # copies: a copy already on disk keeps its place and books no number
        for copy_tf in copies:
            if copy_tf.library_path is not None and (self.dst_dir / copy_tf.library_path).exists():
                continue
            self.transfer_file(copy_tf, dst_rel=self._free_copy_rel(t, copy_tf.source_path.suffix[1:]))
        self.evict_copies(main_tf, files, t)
        return new_path

    def evict_copies(self, main: TrackFile, files: list[TrackFile], t: Track) -> int:
        """Move every file of the group but `main` out of Library/ to a free Copies/ path; return how many.

        Only the main lives under Library/ (model, *Main file*, #58): a copy there (two tracks placed apart,
        then joined by `dedup`; or a main the owner moved by choice) would show the recording twice in the
        player. Runs only once `main` itself is in Library/. A copy is *moved* out of its place whatever the
        mode (`_origin`); one whose Library/ file is gone is placed again from its source.
        """
        if not self._in_library(main):
            return 0
        n = 0
        for f in files:
            if f is main or not self._in_library(f):
                continue
            src, copy = self._origin(f)
            dst_rel = self._free_copy_rel(t, ext=src.suffix[1:])
            moved = self.transfer(src, self.dst_dir / dst_rel, copy=copy)
            self._claim(f, moved.relative_to(self.dst_dir))
            n += 1
        return n

    @classmethod
    def _placed_main(cls, files: list[TrackFile]) -> TrackFile | None:
        """The group's file already sitting in Library/, preferring the one flagged `is_main`.

        Keyed on placement rather than the flag alone: dedup's main recompute may already have moved
        `is_main` onto an unplaced upgrade, and Library/ is what the swap has to free.
        """
        in_library = [f for f in files if cls._in_library(f)]
        return next((f for f in in_library if f.is_main), in_library[0] if in_library else None)

    def _free_copy_rel(self, t: Track, ext: str) -> Path:
        """The first free Copies/ path for `t`: the plain name, then 1, 2, …."""
        return self._free_rel(COPIES_SUBDIR, t, ext=ext, start=1)

    @staticmethod
    def _in_library(tf: TrackFile) -> bool:
        """Whether `tf` is placed under Library/, the only tree the player mounts."""
        return tf.library_path is not None and tf.library_path.parts[0] == MAIN_SUBDIR

    def _origin(self, tf: TrackFile) -> tuple[Path, bool | None]:
        """Where `tf`'s bytes come from, and the copy mode to take them with.

        A file already placed (in Copies/) is *moved* out of its place whatever the mode: copying would
        leave a stale copy behind under a path no row records. Otherwise its source, in the run's mode.
        """
        if tf.library_path is not None and (placed := self.dst_dir / tf.library_path).exists():
            return placed, False
        return tf.source_path, None

    def relocate_main(self, main: TrackFile, t: Track) -> Path:
        """Move a main placed in Copies/ to the first free Library/ path for `t`; return its new path.

        The caller has checked the group holds no Library/ path. The file keeps its extension; under
        `dry_run` only the planned path is written.
        """
        assert main.library_path is not None  # callers pass a placed main
        src, copy = self._origin(main)
        dst_rel = self._free_rel(MAIN_SUBDIR, t, ext=main.library_path.suffix[1:], start=2)
        moved = self.transfer(src, self.dst_dir / dst_rel, copy=copy)
        new_rel = moved.relative_to(self.dst_dir)
        self._claim(main, new_rel)
        return new_rel

    def swap_upgrade(self, main: TrackFile, new: TrackFile, t: Track) -> None:
        """Put `new` into `main`'s Library/ path and move `main` to the next free Copies/ path.

        `new` is an upgrade with no place yet, or the group's best file left in Copies/ (#55); either
        way it takes the freed path under its own extension.
        The old main is always *moved*, whatever the copy mode: it already lives inside the library, and
        copying would leave it squatting on the path the upgrade needs. So is a `new` taken out of Copies/
        (`_origin`). No library file is ever deleted; a failed transfer removes only its own partial
        upgrade (`_undo_swap`). Under `dry_run` only the planned paths and flags are written (the caller
        rolls the session back).
        """
        files = TrackGroup.of(t).live_files
        freed = main.library_path
        assert freed is not None  # callers pass a placed main
        src, copy = self._origin(new)
        target_rel = freed.with_suffix(src.suffix)
        target = self.dst_dir / target_rel
        vacated = target == self.dst_dir / freed
        # Check the upgrade's side before touching the old main, so a failure leaves Library/ as it was.
        # A new extension needs a path of its own: free on disk and not planned by anyone else this run.
        if not src.exists():
            raise FileNotFoundError(f"Source file does not exist: {src}")
        if not vacated and (target.exists() or self._key(target_rel) in self.taken):
            raise FileExistsError(f"Destination file already exists: {target}")

        copy_rel = self._free_copy_rel(t, ext=freed.suffix[1:])
        moved = self.transfer(self.dst_dir / freed, self.dst_dir / copy_rel, copy=False)
        parked = moved.relative_to(self.dst_dir)
        self._claim(main, parked)
        # library_path is unique: the old row must give up `freed` in the DB before the new one takes it,
        # and the unit of work does not order the two UPDATEs for us.
        if (s := object_session(main)) is not None:
            s.flush()

        # The freed path keeps its name; only the extension follows the upgrade's container.
        try:
            new_abs = self.transfer(src, target, copy=copy, vacated=vacated)
        except Exception:
            # Exception, not BaseException: a Ctrl-C mid-move must not trigger a second move.
            self._undo_swap(main, new, files, freed, parked, target, src, vacated=vacated)
            if s is not None:
                s.flush()
            raise
        self._claim(new, new_abs.relative_to(self.dst_dir))
        for f in files:
            f.is_main = f is new

    def _undo_swap(
        self,
        main: TrackFile,
        new: TrackFile,
        files: list[TrackFile],
        freed: Path,
        parked: Path,
        target: Path,
        src: Path,
        *,
        vacated: bool,
    ) -> None:
        """After a failed upgrade transfer, make disk and DB agree again without overwriting any file.

        `src` is where the upgrade's bytes were taken from (its source, or its Copies/ place).
        The upgrade already landed at `target` and `src` is gone (a move that failed late):
        moving the old main back would overwrite the only copy, so both files stay put and the DB
        records the upgrade as the placed main. Otherwise a partial upgrade at a `target` other than
        `freed` (new extension) is removed first, since `src` is intact. Then, when `freed` is
        empty or `src` still exists (so nothing unique sits at `freed`), the old main
        goes back; anything else is left where it is, with the old main recorded at its parked path.
        """
        if self.dry_run:
            self._claim(main, freed)  # nothing moved on disk; only the plan is undone
            return
        if target.exists() and not src.exists():
            self._claim(new, target.relative_to(self.dst_dir))
            for f in files:
                f.is_main = f is new
            return
        if not vacated and target.exists():
            # A partial upgrade (a copy, or a cross-filesystem move, that died midway) under its own
            # extension. Safe to drop: `src` is intact (else the branch above), and `swap_upgrade`
            # refused to start when `target` already existed, so it is nobody else's file.
            target.unlink()
        if not (self.dst_dir / freed).exists() or src.exists():
            shutil.move(self.dst_dir / parked, self.dst_dir / freed)
            self._claim(main, freed)

    def organize(self, s: Session, _on_item: Callable[[int], None] | None = None) -> int:
        """
        Core organize logic. Returns number of tracks transferred.

        Testable directly — no session creation, no progress output.

        Groups are processed by canon id, so on a collision the lower id keeps the plain path whatever
        order the tracks were listed in; a path already placed is seeded as taken and never given away.
        """
        self._seed_taken(s)
        self._choices = main_choices(s)
        i = 0
        for track in pending_canons(s):
            new_path = self.transfer_track(track)
            if new_path:
                i += 1
                if i % 100 == 0:
                    s.flush()
            if _on_item:
                _on_item(i)

        s.flush()
        return i


def pending_canons(s: Session) -> list[Track]:
    """The canons of every group with an unplaced file, a main in Copies/ or a copy in Library/, by id.

    That is `organize`'s order. A copy in Library/ is any file not flagged main there (#58); a group
    whose flags are stale is visited once and leaves the list when `organize` re-flags it. A removed file is
    none of them: with no place left after a purge it would be copied back from its source.
    """
    in_copies = TrackFile.is_main.is_(True) & TrackFile.library_path.startswith(f"{COPIES_SUBDIR}/")
    copy_in_library = TrackFile.is_main.is_(False) & TrackFile.library_path.startswith(f"{MAIN_SUBDIR}/")
    pending = s.scalars(
        select(Track).where(
            Track.files.any(
                ~TrackFile.removed & (TrackFile.library_path.is_(None) | in_copies | copy_in_library)
            )
        )
    )
    canons = {(c := TrackGroup.of(t).canon).id: c for t in pending}
    return [canons[k] for k in sorted(canons)]


def organize_library(
    s: Session,
    dst_dir: Path,
    copy: bool = False,
    dry_run: bool = False,
) -> None:
    mover = FileOrganizer(dst_dir=dst_dir, copy=copy, dry_run=dry_run)
    # Under a dry run nothing is written, so the summary must not claim it was.
    label = ("copying" if copy else "moving") if dry_run else ("copied" if copy else "moved")
    outcome = f"would be {'copied' if copy else 'moved'}" if dry_run else label

    lock(s)  # the server's schedule moves library files too (#126)
    # Counted the way `organize` walks them (one item per group), so the progress bar ends at its total.
    total = len(pending_canons(s))
    if not total:
        console.print("[dim]Nothing to do.[/dim]")
        return

    scope = f"dry run, {label}" if dry_run else label
    with make_progress() as progress:
        task = progress.add_task(f"Organizing library ({scope})", total=total)
        i = mover.organize(s, _on_item=lambda _: progress.advance(task))

    done(f"{i} tracks {outcome}")
