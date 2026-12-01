from pathlib import Path

import pytest

from airdrome.library import COPIES_SUBDIR, MAIN_SUBDIR, MUSIC_SUBDIR
from airdrome.library.organize import FileOrganizer, pending_canons
from airdrome.models import Track, TrackFile


def _make_track_with_file(s, tmp_path: Path, title: str, ext: str = "mp3") -> tuple[Track, TrackFile]:
    src = tmp_path / f"{title}.{ext}"
    src.write_bytes(b"\x00" * 100)

    track = Track(title=title, artist="Test Artist", album="Test Album")
    s.add(track)
    s.flush()

    tf = TrackFile(source_path=src, track_id=track.id, bitrate=320000)
    s.add(tf)
    s.flush()

    return track, tf


def test_organize_moves_main_file(session, tmp_path):
    src_dir = tmp_path / "source"
    dst_dir = tmp_path / "library"
    src_dir.mkdir()
    dst_dir.mkdir()

    _track, tf = _make_track_with_file(session, src_dir, "Test Song")
    organizer = FileOrganizer(dst_dir=dst_dir)

    n = organizer.organize(session)

    assert n == 1
    session.refresh(tf)
    assert tf.library_path is not None
    assert tf.is_main is True
    assert (dst_dir / tf.library_path).exists()
    assert not tf.source_path.exists()  # source was moved


def test_organize_copy_mode_keeps_source(session, tmp_path):
    src_dir = tmp_path / "source"
    dst_dir = tmp_path / "library"
    src_dir.mkdir()
    dst_dir.mkdir()

    _track, tf = _make_track_with_file(session, src_dir, "Test Song")
    organizer = FileOrganizer(dst_dir=dst_dir, copy=True)

    organizer.organize(session)

    assert tf.source_path.exists()  # source preserved in copy mode


def test_organize_skips_already_organized(session, tmp_path):
    src_dir = tmp_path / "source"
    dst_dir = tmp_path / "library"
    src_dir.mkdir()
    dst_dir.mkdir()

    _track, _tf = _make_track_with_file(session, src_dir, "Test Song")
    organizer = FileOrganizer(dst_dir=dst_dir)

    n_first = organizer.organize(session)
    n_second = organizer.organize(session)

    assert n_first == 1
    assert n_second == 0  # already organized, nothing to do


def test_dry_run_touches_no_files_but_still_reports(session, tmp_path):
    """A dry run must plan, not act: nothing moves, and the count is still real."""
    src_dir = tmp_path / "source"
    dst_dir = tmp_path / "library"
    src_dir.mkdir()
    dst_dir.mkdir()

    _track, tf = _make_track_with_file(session, src_dir, "Test Song")
    src_before = tf.source_path
    organizer = FileOrganizer(dst_dir=dst_dir, dry_run=True)

    n = organizer.organize(session)

    assert n == 1  # reported as it would have happened
    assert src_before.exists()  # source untouched...
    assert tf.library_path is not None
    assert not (dst_dir / tf.library_path).exists()  # ...and nothing written
    assert list(dst_dir.iterdir()) == []  # not even the destination directories


def test_dry_run_still_raises_on_a_missing_source(session, tmp_path):
    """Preconditions are the point of a dry run — it must not swallow them."""
    src_dir = tmp_path / "source"
    dst_dir = tmp_path / "library"
    src_dir.mkdir()
    dst_dir.mkdir()

    _track, tf = _make_track_with_file(session, src_dir, "Test Song")
    tf.source_path.unlink()
    organizer = FileOrganizer(dst_dir=dst_dir, dry_run=True)

    with pytest.raises(FileNotFoundError):
        organizer.organize(session)


def test_dry_run_detects_a_destination_collision(session, tmp_path):
    """A file already sitting at the destination is reported, not silently ignored."""
    src_dir = tmp_path / "source"
    dst_dir = tmp_path / "library"
    src_dir.mkdir()
    dst_dir.mkdir()

    track, tf = _make_track_with_file(session, src_dir, "Test Song")
    dst_rel = Path(MAIN_SUBDIR) / MUSIC_SUBDIR / track.generate_relative_path(ext="mp3")
    (dst_dir / dst_rel).parent.mkdir(parents=True)
    (dst_dir / dst_rel).write_bytes(b"squatter")
    organizer = FileOrganizer(dst_dir=dst_dir, dry_run=True)

    with pytest.raises(FileExistsError):
        organizer.organize(session)

    assert tf.source_path.exists()


def test_dry_run_plans_the_same_path_a_real_run_would_write(session, tmp_path):
    """The planned `library_path` is the real one, so the preview is worth reading."""
    src_dir = tmp_path / "source"
    dst_dir = tmp_path / "library"
    src_dir.mkdir()
    dst_dir.mkdir()

    _track, tf = _make_track_with_file(session, src_dir, "Test Song")
    FileOrganizer(dst_dir=dst_dir, dry_run=True).organize(session)
    planned = tf.library_path

    tf.library_path = None  # same track, same organizer settings, for real this time
    FileOrganizer(dst_dir=dst_dir).organize(session)

    assert tf.library_path == planned
    assert (dst_dir / planned).exists()


def test_on_item_callback_called(session, tmp_path):
    src_dir = tmp_path / "source"
    dst_dir = tmp_path / "library"
    src_dir.mkdir()
    dst_dir.mkdir()

    _make_track_with_file(session, src_dir, "Song A")
    _make_track_with_file(session, src_dir, "Song B")

    calls = []
    organizer = FileOrganizer(dst_dir=dst_dir)
    organizer.organize(session, _on_item=lambda i: calls.append(i))

    assert len(calls) == 2


# ── upgrade swap ────────────────────────────────────────────────────────────────


@pytest.fixture()
def placed_main(session, tmp_path: Path) -> tuple[Track, TrackFile, Path]:
    """A track whose 128 kbps mp3 main already sits in Library/, plus one copy already in Copies/."""
    dst_dir = tmp_path / "library"
    track = Track(title="Song", artist="Artist", album="Album")
    session.add(track)
    session.flush()
    rel = Path(MAIN_SUBDIR) / MUSIC_SUBDIR / track.generate_relative_path(ext="mp3")
    copy_rel = Path(COPIES_SUBDIR) / MUSIC_SUBDIR / track.generate_relative_path(ext="mp3")
    for r, payload in ((rel, b"old main"), (copy_rel, b"old copy")):
        (dst_dir / r).parent.mkdir(parents=True, exist_ok=True)
        (dst_dir / r).write_bytes(payload)
    main = TrackFile(source_path=tmp_path / "gone/a.mp3", library_path=rel, is_main=True, bitrate=128_000)
    copy = TrackFile(source_path=tmp_path / "gone/b.mp3", library_path=copy_rel, bitrate=96_000)
    main.track = copy.track = track
    session.add_all([main, copy])
    session.flush()
    return track, main, dst_dir


def _add_upgrade(session, tmp_path: Path, track: Track, ext: str = "flac") -> TrackFile:
    """An unplaced, higher-bitrate file of `track`, as `import` leaves an upgrade."""
    src = tmp_path / "loose" / f"song.{ext}"
    src.parent.mkdir(parents=True, exist_ok=True)
    src.write_bytes(b"better")
    tf = TrackFile(source_path=src, bitrate=900_000)
    tf.track = track
    session.add(tf)
    session.flush()
    return tf


def test_swap_upgrade_relocates_old_main_to_next_free_copy(session, tmp_path, placed_main) -> None:
    """The upgrade takes the freed Library/ path (its own extension); the old main moves to Copies/."""
    track, main, dst_dir = placed_main
    freed = main.library_path
    new = _add_upgrade(session, tmp_path, track)

    n = FileOrganizer(dst_dir=dst_dir).organize(session)

    assert n == 1
    assert new.library_path == freed.with_suffix(".flac")
    assert (dst_dir / new.library_path).read_bytes() == b"better"
    assert not (dst_dir / freed).exists()
    # Suffix 0 is the existing copy's, so the old main takes the next free one.
    assert main.library_path == Path(COPIES_SUBDIR) / MUSIC_SUBDIR / track.generate_relative_path(
        ext="mp3", suffix=1
    )
    assert (dst_dir / main.library_path).read_bytes() == b"old main"
    assert new.is_main and not main.is_main


def test_swap_in_copy_mode_still_moves_the_old_main(session, tmp_path, placed_main) -> None:
    """Copy mode copies the upgrade in from its folder, but the old main is moved inside the library."""
    track, main, dst_dir = placed_main
    new = _add_upgrade(session, tmp_path, track, ext="mp3")
    freed = main.library_path

    FileOrganizer(dst_dir=dst_dir, copy=True).organize(session)

    assert new.source_path.exists()
    assert new.library_path == freed
    assert (dst_dir / freed).read_bytes() == b"better"
    assert (dst_dir / main.library_path).read_bytes() == b"old main"


def test_dry_run_swap_plans_without_touching_disk(session, tmp_path, placed_main) -> None:
    """Under dry run the swap only plans paths, even when the upgrade wants the very path it frees."""
    track, main, dst_dir = placed_main
    new = _add_upgrade(session, tmp_path, track, ext="mp3")
    freed = main.library_path
    before = sorted(p for p in dst_dir.rglob("*"))

    FileOrganizer(dst_dir=dst_dir, dry_run=True).organize(session)

    assert new.library_path == freed
    assert main.library_path.parts[0] == COPIES_SUBDIR
    assert sorted(p for p in dst_dir.rglob("*")) == before
    assert (dst_dir / freed).read_bytes() == b"old main"
    assert new.source_path.exists()


def test_failed_swap_puts_the_old_main_back(session, tmp_path, placed_main, monkeypatch) -> None:
    """If the upgrade's transfer fails, the old main returns to Library/ on disk and in the DB."""
    track, main, dst_dir = placed_main
    new = _add_upgrade(session, tmp_path, track, ext="mp3")
    freed = main.library_path
    real = FileOrganizer.transfer

    def failing(self, src_abs, dst_abs, **kw):
        if src_abs == new.source_path:
            raise OSError("disk full")
        return real(self, src_abs, dst_abs, **kw)

    monkeypatch.setattr(FileOrganizer, "transfer", failing)

    with pytest.raises(OSError, match="disk full"):
        FileOrganizer(dst_dir=dst_dir).organize(session)

    session.expire_all()
    assert main.library_path == freed and main.is_main
    assert (dst_dir / freed).read_bytes() == b"old main"
    assert new.library_path is None and new.source_path.read_bytes() == b"better"
    assert sorted(p.name for p in (dst_dir / COPIES_SUBDIR).rglob("*.mp3")) == [
        "Song.mp3"
    ]  # only the old copy


def test_failed_swap_never_overwrites_an_upgrade_that_already_landed(
    session, tmp_path, placed_main, monkeypatch
) -> None:
    """A failure after the upgrade was moved into Library/ leaves it there; the old main stays in Copies/."""
    track, main, dst_dir = placed_main
    new = _add_upgrade(session, tmp_path, track, ext="mp3")
    freed = main.library_path
    real = FileOrganizer.transfer

    def lands_then_fails(self, src_abs, dst_abs, **kw):
        result = real(self, src_abs, dst_abs, **kw)
        if src_abs == new.source_path:
            raise OSError("fsync failed")  # the move completed: the source is gone, the file is at freed
        return result

    monkeypatch.setattr(FileOrganizer, "transfer", lands_then_fails)

    with pytest.raises(OSError, match="fsync failed"):
        FileOrganizer(dst_dir=dst_dir).organize(session)

    assert (dst_dir / freed).read_bytes() == b"better"
    assert not new.source_path.exists()
    # The DB follows the disk: the upgrade is the placed main, the old main is parked in Copies/.
    assert new.library_path == freed and new.is_main
    assert main.library_path.parts[0] == COPIES_SUBDIR and not main.is_main
    assert (dst_dir / main.library_path).read_bytes() == b"old main"


def test_failed_cross_extension_swap_removes_the_partial_upgrade(
    session, tmp_path, placed_main, monkeypatch
) -> None:
    """M-3: a copy of a .flac upgrade that dies midway leaves no partial .flac beside the restored mp3."""
    track, main, dst_dir = placed_main
    new = _add_upgrade(session, tmp_path, track, ext="flac")
    freed = main.library_path
    target = dst_dir / freed.with_suffix(".flac")
    real = FileOrganizer.transfer

    def partial_then_fails(self, src_abs, dst_abs, **kw):
        if src_abs == new.source_path:
            dst_abs.write_bytes(b"bet")  # half-written, source untouched
            raise OSError("disk full")
        return real(self, src_abs, dst_abs, **kw)

    monkeypatch.setattr(FileOrganizer, "transfer", partial_then_fails)

    with pytest.raises(OSError, match="disk full"):
        FileOrganizer(dst_dir=dst_dir, copy=True).organize(session)

    assert not target.exists()
    assert main.library_path == freed and (dst_dir / freed).read_bytes() == b"old main"
    assert new.library_path is None and new.source_path.read_bytes() == b"better"


def test_organize_does_not_swap_in_folded_upgrade(session, tmp_path, placed_main) -> None:
    """A better file on a manually folded twin never takes Library/ from the core's main."""
    track, main, dst_dir = placed_main
    folded = Track(title="Other", artist="Band", album="Album", canon_id=track.id, canon_folded=True)
    session.add(folded)
    session.flush()
    new = _add_upgrade(session, tmp_path, folded)
    old_rel = main.library_path
    session.refresh(track)  # load the new twin

    FileOrganizer(dst_dir=dst_dir).transfer_track(track)

    assert main.library_path == old_rel and main.is_main
    assert not new.is_main
    assert new.library_path is not None and new.library_path.parts[0] == COPIES_SUBDIR
    assert (dst_dir / new.library_path).read_bytes() == b"better"
    assert (dst_dir / old_rel).read_bytes() == b"old main"


def test_organize_leaves_unplaced_core_copy_alone(session, tmp_path, placed_main) -> None:
    """A non-folded group with a placed main keeps the old behaviour: a lower unplaced copy stays unplaced."""
    track, _main, dst_dir = placed_main
    src = tmp_path / "loose" / "low.mp3"
    src.parent.mkdir()
    src.write_bytes(b"low")
    low = TrackFile(source_path=src, bitrate=64_000)
    low.track = track
    session.add(low)
    session.flush()
    before = sorted(p.relative_to(dst_dir) for p in dst_dir.rglob("*"))

    assert FileOrganizer(dst_dir=dst_dir).transfer_track(track) is None

    assert low.library_path is None and src.exists()
    assert sorted(p.relative_to(dst_dir) for p in dst_dir.rglob("*")) == before


def test_dry_run_folded_copy_plans_without_touching_disk(session, tmp_path, placed_main) -> None:
    """Dry run of the folded branch reports the planned Copies/ path and writes nothing."""
    track, _main, dst_dir = placed_main
    folded = Track(title="Other", artist="Band", album="Album", canon_id=track.id, canon_folded=True)
    session.add(folded)
    session.flush()
    new = _add_upgrade(session, tmp_path, folded)
    session.refresh(track)
    before = sorted(p.relative_to(dst_dir) for p in dst_dir.rglob("*"))

    FileOrganizer(dst_dir=dst_dir, dry_run=True).transfer_track(track)

    assert new.library_path is not None and new.library_path.parts[0] == COPIES_SUBDIR
    assert not (dst_dir / new.library_path).exists() and new.source_path.exists()
    assert sorted(p.relative_to(dst_dir) for p in dst_dir.rglob("*")) == before


# ── every file its own library path (airdrome-15) ───────────────────────────────

LONG = "L" * 31  # the filename budget for a plain `.mp3`: two titles sharing it collide


def _track(
    s, src_dir: Path, title: str, artist: str = "Test Artist", album_artist: str | None = None
) -> Track:
    """A track with one 320 kbps mp3 under `src_dir`, its source named after its id so none clash."""
    track = Track(title=title, artist=artist, album="Test Album", album_artist=album_artist)
    s.add(track)
    s.flush()
    src = src_dir / f"{track.id}.mp3"
    src.parent.mkdir(parents=True, exist_ok=True)
    src.write_bytes(b"\x00" * 100)
    s.add(TrackFile(source_path=src, track_id=track.id, bitrate=320000))
    s.flush()
    s.refresh(track)
    return track


def _main_rel(track: Track, suffix: int = 0) -> Path:
    """The Library/ path `track` gets with number `suffix` (0 = plain)."""
    return Path(MAIN_SUBDIR) / MUSIC_SUBDIR / track.generate_relative_path(ext="mp3", suffix=suffix)


def _paths(tracks: list[Track]) -> list[Path | None]:
    """Each track's single file's `library_path`."""
    return [t.files[0].library_path for t in tracks]


@pytest.mark.parametrize("dry_run", [True, False], ids=["dry", "real"])
@pytest.mark.parametrize("titles", [(LONG + "a", LONG + "b"), (LONG + "b", LONG + "a")], ids=["fwd", "rev"])
def test_colliding_tracks_get_distinct_paths_lower_id_plain(session, tmp_path, titles, dry_run) -> None:
    """Equal-after-truncation titles: the lower id keeps the plain path, the other is numbered.

    In "rev" the lower id has the later title, so the old artist/album/title order would get it wrong.
    """
    first, second = (_track(session, tmp_path / "src", t) for t in titles)
    assert _main_rel(first) == _main_rel(second)  # the premise: one generated path

    n = FileOrganizer(dst_dir=tmp_path / "lib", dry_run=dry_run).organize(session)
    session.flush()  # no IntegrityError on the unique library_path

    assert n == 2
    assert _paths([first, second]) == [_main_rel(first), _main_rel(second, suffix=2)]
    assert _main_rel(second, suffix=2).name == "L" * 29 + " 2.mp3"


def test_dry_run_plans_the_paths_a_real_run_writes_on_a_collision(session, tmp_path) -> None:
    """The dry run's plan for a colliding pair is exactly what the real run then writes."""
    tracks = [_track(session, tmp_path / "src", LONG + c) for c in "ab"]
    FileOrganizer(dst_dir=tmp_path / "lib", dry_run=True).organize(session)
    planned = _paths(tracks)
    for t in tracks:
        t.files[0].library_path = None

    FileOrganizer(dst_dir=tmp_path / "lib").organize(session)

    assert _paths(tracks) == planned
    assert all((tmp_path / "lib" / p).exists() for p in planned)


def test_more_than_a_hundred_collisions_pass_the_periodic_flush(session, tmp_path) -> None:
    """The flush every 100 tracks sees only distinct paths, so a large colliding batch goes through."""
    tracks = [_track(session, tmp_path / "src", f"{LONG}{i:03}") for i in range(105)]

    n = FileOrganizer(dst_dir=tmp_path / "lib", dry_run=True).organize(session)
    session.flush()

    assert n == 105
    paths = _paths(tracks)
    assert len(set(paths)) == 105
    assert paths[0] == _main_rel(tracks[0])
    assert paths[-1] == _main_rel(tracks[-1], suffix=105)


def test_numbering_skips_a_placed_path_and_a_numbered_file_on_disk(session, tmp_path) -> None:
    """ "Love" is placed and "Love 2" sits on disk: the newcomer takes "Love 3"."""
    dst_dir = tmp_path / "lib"
    placed = _track(session, tmp_path / "src", "Love", artist="One", album_artist="Band")
    FileOrganizer(dst_dir=dst_dir).organize(session)
    (dst_dir / _main_rel(placed, suffix=2)).write_bytes(b"a real Love 2")
    newcomer = _track(session, tmp_path / "src", "Love", artist="Two", album_artist="Band")

    FileOrganizer(dst_dir=dst_dir).organize(session)

    assert placed.files[0].library_path == _main_rel(placed)
    assert newcomer.files[0].library_path == _main_rel(newcomer, suffix=3)
    assert (dst_dir / _main_rel(placed, suffix=2)).read_bytes() == b"a real Love 2"


def test_a_placed_track_keeps_its_path_against_a_lower_id_newcomer(session, tmp_path) -> None:
    """A path already placed is never taken away: the newcomer is numbered even with the lower id."""
    dst_dir = tmp_path / "lib"
    newcomer = _track(session, tmp_path / "src", LONG + "a")
    placed = _track(session, tmp_path / "src", LONG + "b")
    placed_file = placed.files[0]
    rel = _main_rel(placed)
    (dst_dir / rel).parent.mkdir(parents=True)
    (dst_dir / rel).write_bytes(b"placed")
    placed_file.library_path, placed_file.is_main = rel, True
    session.flush()
    assert newcomer.id < placed.id

    FileOrganizer(dst_dir=dst_dir).organize(session)

    assert placed_file.library_path == rel and (dst_dir / rel).read_bytes() == b"placed"
    assert newcomer.files[0].library_path == _main_rel(newcomer, suffix=2)


def test_titles_differing_only_in_case_get_distinct_paths(session, tmp_path) -> None:
    """`Love.mp3` and `love.mp3` are one file on a case-insensitive filesystem, so the second is numbered."""
    upper = _track(session, tmp_path / "src", "Love")
    lower = _track(session, tmp_path / "src", "love")

    FileOrganizer(dst_dir=tmp_path / "lib").organize(session)

    assert _paths([upper, lower]) == [_main_rel(upper), _main_rel(lower, suffix=2)]


def test_copies_of_two_tracks_get_distinct_copy_paths(session, tmp_path) -> None:
    """Two colliding tracks with one copy each: four files, four distinct paths, two in Copies/."""
    tracks = [_track(session, tmp_path / "src", LONG + c) for c in "ab"]
    for t in tracks:
        src = tmp_path / "src" / f"{t.id}-low.mp3"
        src.write_bytes(b"low")
        session.add(TrackFile(source_path=src, track_id=t.id, bitrate=96000))
    session.flush()
    for t in tracks:
        session.refresh(t)

    FileOrganizer(dst_dir=tmp_path / "lib").organize(session)

    paths = [tf.library_path for t in tracks for tf in t.files]
    assert None not in paths and len({str(p).casefold() for p in paths}) == 4
    assert sorted(p.parts[0] for p in paths) == [COPIES_SUBDIR, COPIES_SUBDIR, MAIN_SUBDIR, MAIN_SUBDIR]


def test_a_second_organize_places_and_moves_nothing(session, tmp_path) -> None:
    """After a run with collisions, a rerun finds nothing to do and leaves the disk as it is."""
    dst_dir = tmp_path / "lib"
    tracks = [_track(session, tmp_path / "src", LONG + c) for c in "abc"]
    FileOrganizer(dst_dir=dst_dir).organize(session)
    before, disk = _paths(tracks), sorted(dst_dir.rglob("*"))

    assert FileOrganizer(dst_dir=dst_dir).organize(session) == 0

    assert _paths(tracks) == before
    assert sorted(dst_dir.rglob("*")) == disk


def test_cross_extension_swap_refuses_a_target_planned_this_run(session, tmp_path, placed_main) -> None:
    """The upgrade's new-extension path is checked against the run's plan, not only the disk."""
    track, main, dst_dir = placed_main
    _add_upgrade(session, tmp_path, track, ext="flac")
    organizer = FileOrganizer(dst_dir=dst_dir, dry_run=True)
    organizer._seed_taken(session)
    organizer.taken.add(organizer._key(main.library_path.with_suffix(".flac")))

    with pytest.raises(FileExistsError):
        organizer.transfer_track(track)

    assert main.library_path.parts[0] == MAIN_SUBDIR


# ── a main left in Copies/ (#55) ──────────────────────────────────────────────────


def _rel(subdir: str, track: Track, ext: str, suffix: int = 0) -> Path:
    """The organized path of `track` under `subdir` (Library/ or Copies/)."""
    return Path(subdir) / MUSIC_SUBDIR / track.generate_relative_path(ext=ext, suffix=suffix)


def _placed_file(
    session, dst_dir: Path, track: Track, rel: Path, payload: bytes, *, is_main: bool, bitrate: int
) -> TrackFile:
    """A file of `track` already placed at `rel`, its source folder gone (as after a rebuild)."""
    (dst_dir / rel).parent.mkdir(parents=True, exist_ok=True)
    (dst_dir / rel).write_bytes(payload)
    tf = TrackFile(
        source_path=dst_dir.parent / "gone" / rel, library_path=rel, is_main=is_main, bitrate=bitrate
    )
    tf.track = track
    session.add(tf)
    session.flush()
    return tf


@pytest.fixture()
def main_in_copies(session, tmp_path: Path) -> tuple[Track, TrackFile, Path]:
    """A group whose only file, its main, sits in Copies/ — the player never sees it."""
    dst_dir = tmp_path / "library"
    track = Track(title="Song", artist="Artist", album="Album")
    session.add(track)
    session.flush()
    main = _placed_file(
        session, dst_dir, track, _rel(COPIES_SUBDIR, track, "m4a"), b"main", is_main=True, bitrate=256_000
    )
    return track, main, dst_dir


@pytest.mark.parametrize("copy", [False, True])
def test_a_main_alone_in_copies_moves_into_library(session, main_in_copies, copy) -> None:
    """The main moves to the plain Library/ path, in either mode; a second run does nothing."""
    track, main, dst_dir = main_in_copies
    old = dst_dir / main.library_path

    assert pending_canons(session) == [track]
    assert FileOrganizer(dst_dir=dst_dir, copy=copy).organize(session) == 1

    assert main.library_path == _rel(MAIN_SUBDIR, track, "m4a")
    assert (dst_dir / main.library_path).read_bytes() == b"main"
    assert not old.exists()  # moved even in copy mode: no stale copy left under an unrecorded path
    assert main.is_main
    assert pending_canons(session) == []
    assert FileOrganizer(dst_dir=dst_dir, copy=copy).organize(session) == 0


def test_dry_run_plans_the_relocation_without_touching_disk(session, main_in_copies) -> None:
    """A dry run reports the Library/ path a real run takes and moves nothing."""
    track, main, dst_dir = main_in_copies
    before = sorted(dst_dir.rglob("*"))

    assert FileOrganizer(dst_dir=dst_dir, dry_run=True).organize(session) == 1

    assert main.library_path == _rel(MAIN_SUBDIR, track, "m4a")
    assert sorted(dst_dir.rglob("*")) == before


def test_a_relocated_main_numbers_past_a_path_another_group_holds(session, main_in_copies) -> None:
    """The plain Library/ path is another track's: the relocated main takes the next free number."""
    track, main, dst_dir = main_in_copies
    other = Track(title="Song", artist="Artist", album="Album", version="live")
    session.add(other)
    session.flush()
    _placed_file(session, dst_dir, other, _rel(MAIN_SUBDIR, track, "m4a"), b"other", is_main=True, bitrate=1)

    FileOrganizer(dst_dir=dst_dir).organize(session)

    assert main.library_path == _rel(MAIN_SUBDIR, track, "m4a", suffix=2)


@pytest.fixture()
def swapped_slot(session, tmp_path: Path) -> tuple[Track, TrackFile, TrackFile, Path]:
    """The main (m4a) in Copies/, a worse non-main mp3 holding the group's Library/ path (Section.80)."""
    dst_dir = tmp_path / "library"
    track = Track(title="Song", artist="Artist", album="Album")
    session.add(track)
    session.flush()
    main = _placed_file(
        session, dst_dir, track, _rel(COPIES_SUBDIR, track, "m4a"), b"main", is_main=True, bitrate=256_000
    )
    worse = _placed_file(
        session, dst_dir, track, _rel(MAIN_SUBDIR, track, "mp3"), b"worse", is_main=False, bitrate=128_000
    )
    return track, main, worse, dst_dir


@pytest.mark.parametrize("copy", [False, True])
def test_a_main_in_copies_swaps_with_the_copy_holding_library(session, swapped_slot, copy) -> None:
    """The main takes the Library/ path under its own extension; the mp3 goes to Copies/."""
    track, main, worse, dst_dir = swapped_slot
    old_main = dst_dir / main.library_path

    assert FileOrganizer(dst_dir=dst_dir, copy=copy).organize(session) == 1

    assert main.library_path == _rel(MAIN_SUBDIR, track, "m4a")
    assert (dst_dir / main.library_path).read_bytes() == b"main"
    assert not old_main.exists()
    assert worse.library_path == _rel(COPIES_SUBDIR, track, "mp3")
    assert (dst_dir / worse.library_path).read_bytes() == b"worse"
    assert not (dst_dir / _rel(MAIN_SUBDIR, track, "mp3")).exists()
    assert main.is_main and not worse.is_main
    assert FileOrganizer(dst_dir=dst_dir, copy=copy).organize(session) == 0


def test_a_same_extension_swap_parks_the_copy_at_the_next_number(session, tmp_path) -> None:
    """Both mp3: the main's Copies/ name is still on disk when the copy is parked, so it is numbered."""
    dst_dir = tmp_path / "library"
    track = Track(title="Song", artist="Artist", album="Album")
    session.add(track)
    session.flush()
    main = _placed_file(
        session, dst_dir, track, _rel(COPIES_SUBDIR, track, "mp3"), b"main", is_main=True, bitrate=320_000
    )
    worse = _placed_file(
        session, dst_dir, track, _rel(MAIN_SUBDIR, track, "mp3"), b"worse", is_main=False, bitrate=128_000
    )

    FileOrganizer(dst_dir=dst_dir).organize(session)

    assert main.library_path == _rel(MAIN_SUBDIR, track, "mp3")
    assert (dst_dir / main.library_path).read_bytes() == b"main"
    assert worse.library_path == _rel(COPIES_SUBDIR, track, "mp3", suffix=1)
    assert (dst_dir / worse.library_path).read_bytes() == b"worse"
    assert not (dst_dir / _rel(COPIES_SUBDIR, track, "mp3")).exists()


def test_dry_run_swap_out_of_copies_touches_no_file(session, swapped_slot) -> None:
    """A dry run plans the same swap and leaves both files where they are."""
    track, main, worse, dst_dir = swapped_slot
    before = sorted(dst_dir.rglob("*"))

    FileOrganizer(dst_dir=dst_dir, dry_run=True).organize(session)

    assert main.library_path == _rel(MAIN_SUBDIR, track, "m4a")
    assert worse.library_path == _rel(COPIES_SUBDIR, track, "mp3")
    assert sorted(dst_dir.rglob("*")) == before


def test_failed_swap_out_of_copies_puts_both_back(session, swapped_slot, monkeypatch) -> None:
    """The main's move fails before landing: the mp3 returns to Library/, the main stays in Copies/."""
    track, main, worse, dst_dir = swapped_slot
    src = dst_dir / main.library_path
    freed = worse.library_path
    real = FileOrganizer.transfer

    def failing(self, src_abs, dst_abs, **kw):
        if src_abs == src:
            raise OSError("disk full")
        return real(self, src_abs, dst_abs, **kw)

    monkeypatch.setattr(FileOrganizer, "transfer", failing)

    with pytest.raises(OSError, match="disk full"):
        FileOrganizer(dst_dir=dst_dir).organize(session)

    assert worse.library_path == freed and (dst_dir / freed).read_bytes() == b"worse"
    assert main.library_path == _rel(COPIES_SUBDIR, track, "m4a") and src.read_bytes() == b"main"


def test_failed_swap_out_of_copies_keeps_a_main_that_already_landed(
    session, swapped_slot, monkeypatch
) -> None:
    """The move landed, then failed: the main's Copies/ file is gone, so the landed one is kept."""
    track, main, worse, dst_dir = swapped_slot
    src = dst_dir / main.library_path
    real = FileOrganizer.transfer

    def lands_then_fails(self, src_abs, dst_abs, **kw):
        result = real(self, src_abs, dst_abs, **kw)
        if src_abs == src:
            raise OSError("fsync failed")
        return result

    monkeypatch.setattr(FileOrganizer, "transfer", lands_then_fails)

    with pytest.raises(OSError, match="fsync failed"):
        FileOrganizer(dst_dir=dst_dir).organize(session)

    assert main.library_path == _rel(MAIN_SUBDIR, track, "m4a") and main.is_main
    assert (dst_dir / main.library_path).read_bytes() == b"main"
    assert worse.library_path.parts[0] == COPIES_SUBDIR and not worse.is_main
    assert (dst_dir / worse.library_path).read_bytes() == b"worse"
