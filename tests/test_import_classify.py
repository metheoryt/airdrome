"""`import <dirs>` over loose folders: collapse repeats, classify new / have / upgrade, import, swap.

The wavs are synthesized once per module (pure-Python synthesis is slow). A "lower bitrate re-encode"
is the same seeded audio written at 22050 Hz instead of 44100 Hz: no encoder is installed, and
mutagen reports a 16-bit mono wav's bitrate as rate * 16 (352 vs 705 kbps) while chromaprint
fingerprints both as the same recording.
"""

import json
import os
import shutil
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import ANY

import pytest
from mutagen.id3 import TALB, TIT2, TPE1
from mutagen.wave import WAVE
from sqlalchemy import delete, func, select, text

from airdrome.cloud.apple.xml_library import do_import_tracks
from airdrome.cloud.sources import SourceTrack
from airdrome.conf import settings
from airdrome.console import console
from airdrome.enums import BindMethod
from airdrome.ingest.sources import MusicFolderImporter
from airdrome.library import COPIES_SUBDIR, MAIN_SUBDIR, MUSIC_SUBDIR, fingerprint, scan
from airdrome.library.edits import set_version_label
from airdrome.library.organize import FileOrganizer
from airdrome.library.review import review_pairs
from airdrome.library.sameness import Reason
from airdrome.library.scan import Verdict, classify
from airdrome.library.tags import file_md5, read_tags
from airdrome.library.unify import do_unify
from airdrome.models import AirdromeBase, ScanCache, Track, TrackFile, VersionLabel
from airdrome.normalize.dedup.auto import auto_deduplicate
from airdrome.normalize.dedup.grouping import RECOMMENDED_SETS
from airdrome.normalize.dedup.mirror import install_mirror, restore_if_empty
from airdrome.normalize.dedup.persistence import recompute_main_files
from tests.conftest import write_wav
from tests.factories import make_track
from tests.test_apple_ingest import _track_data


SECONDS = 12


@pytest.fixture(scope="module")
def bank(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Path]:
    """Source wavs, built once: song 1 at two bitrates, song 2 at two bitrates."""
    d = tmp_path_factory.mktemp("bank")
    return {
        "one_hi": write_wav(d / "one_hi.wav", seed=1, seconds=SECONDS),
        "one_lo": write_wav(d / "one_lo.wav", seed=1, seconds=SECONDS, rate=22050),
        "two_hi": write_wav(d / "two_hi.wav", seed=2, seconds=SECONDS),
        "two_lo": write_wav(d / "two_lo.wav", seed=2, seconds=SECONDS, rate=22050),
        # Song 1 at the high bitrate, cut 4 s short: the same opening audio, a length gap over 2 s.
        "one_cut": write_wav(d / "one_cut.wav", seed=1, seconds=SECONDS - 4),
    }


@pytest.fixture(scope="module")
def prints(bank: dict[str, Path]) -> dict[str, fingerprint.Fingerprint]:
    """Fingerprints of the bank, computed once for seeding library files."""
    return {k: fingerprint.compute(p) for k, p in bank.items()}


@pytest.fixture()
def lib_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """An empty library root; `settings.library_dir` points at it so no test reads the live one."""
    d = tmp_path / "lib"
    d.mkdir()
    monkeypatch.setattr(settings, "library_dir", d)
    return d


@pytest.fixture()
def seed_library(session, lib_dir: Path, bank: dict[str, Path], prints: dict[str, fingerprint.Fingerprint]):
    """Factory: a library with one track whose main file (a bank wav) is already placed in Library/."""

    def _seed(key: str) -> tuple[Track, TrackFile]:
        track = make_track(session, title="Song", artist="Artist", album="Album")
        rel = Path(MAIN_SUBDIR) / MUSIC_SUBDIR / track.generate_relative_path(ext="wav")
        (lib_dir / rel).parent.mkdir(parents=True)
        shutil.copy(bank[key], lib_dir / rel)
        tf = TrackFile(
            source_path=Path(f"/old/import/{key}.wav"),
            library_path=rel,
            is_main=True,
            track=track,
            bitrate=read_tags(bank[key]).bitrate,
            codec=read_tags(bank[key]).codec,  # pcm, as `enrich` would store it
            content_hash=file_md5(bank[key]),
            fingerprint=prints[key].raw,
            fp_duration=prints[key].duration,
        )
        session.add(tf)
        session.flush()
        return track, tf

    return _seed


@pytest.fixture()
def loose_root(tmp_path: Path) -> Path:
    """The folder of loose files a test imports."""
    return tmp_path / "loose"


@pytest.fixture()
def loose(loose_root: Path, bank: dict[str, Path]):
    """Factory copying a bank wav into the loose folder (optionally tagged); returns the new path."""

    def _drop(
        key: str, rel: str, title: str | None = None, artist: str | None = None, album: str | None = None
    ) -> Path:
        dst = loose_root / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(bank[key], dst)
        if title:
            # Tags change the bytes (a distinct content_hash) but not the audio, so not the fingerprint.
            w = WAVE(dst)
            w.add_tags()
            assert w.tags is not None
            w.tags.add(TIT2(encoding=3, text=title))
            w.tags.add(TPE1(encoding=3, text=artist or "Someone"))
            if album:
                w.tags.add(TALB(encoding=3, text=album))
            w.save()
        return dst

    return _drop


@pytest.fixture()
def compute_calls(monkeypatch: pytest.MonkeyPatch) -> list[Path]:
    """Wrap `fingerprint.compute`, recording every path it is called with."""
    calls: list[Path] = []
    real = fingerprint.compute

    def counting(path: Path) -> fingerprint.Fingerprint:
        calls.append(path)
        return real(path)

    monkeypatch.setattr(fingerprint, "compute", counting)
    return calls


def _n_files(session) -> int:
    """How many TrackFile rows exist."""
    return session.scalar(select(func.count()).select_from(TrackFile))


def _land(session) -> None:
    """`land`'s binding step: import only records files, this binds them."""
    do_unify(session)
    session.flush()


def _file_at(session, path: Path) -> TrackFile:
    """The TrackFile imported from `path`."""
    return session.scalars(select(TrackFile).where(TrackFile.source_path == path)).one()


# ── classify ────────────────────────────────────────────────────────────────────


def test_repeats_collapse(session, seed_library, loose, loose_root) -> None:
    """The same bytes in two folders are one recording with two paths."""
    seed_library("one_hi")
    a = loose("two_hi", "a/x.wav")
    b = loose("two_hi", "b/y.wav")

    (cand,) = classify(session, [loose_root])

    assert sorted(cand.paths) == sorted([a, b])
    assert cand.verdict is Verdict.NEW


def test_same_audio_different_bytes_collapses_to_best(session, seed_library, loose, loose_root) -> None:
    """Identical audio at two bitrates collapses by fingerprint; the best copy is the higher bitrate."""
    seed_library("one_hi")
    hi = loose("two_hi", "a/x.wav")
    lo = loose("two_lo", "c/z.wav")

    (cand,) = classify(session, [loose_root])

    assert sorted(cand.paths) == sorted([hi, lo])
    assert cand.best == hi


def test_reencoded_copy_is_have(session, seed_library, loose, loose_root) -> None:
    """A lower-bitrate copy of a library recording is `have`, and importing it writes no TrackFile."""
    track, _main = seed_library("one_hi")
    loose("one_lo", "cd1/01.wav")

    (cand,) = classify(session, [loose_root])
    assert cand.verdict is Verdict.HAVE
    assert cand.group_canon is track

    MusicFolderImporter(loose_root).import_tracks(session)
    assert _n_files(session) == 1
    assert session.scalar(select(func.count()).select_from(ScanCache)) == 1  # only the cache is written


def test_older_have_copy_lowers_the_canon_date(session, seed_library, loose, loose_root) -> None:
    """A skipped `have` copy older than its group moves the canon's date earlier; no file is imported."""
    track, _main = seed_library("one_hi")
    track.date_added = datetime(2020, 1, 1, tzinfo=UTC)
    old = datetime(2012, 5, 1, tzinfo=UTC)
    path = loose("one_lo", "cd1/01.wav")
    os.utime(path, (old.timestamp(), old.timestamp()))

    MusicFolderImporter(loose_root).import_tracks(session)

    assert _n_files(session) == 1
    assert track.date_added == old


def test_older_unimported_copy_of_a_new_recording_dates_it(session, seed_library, loose, loose_root) -> None:
    """Of two copies of a new recording only the best is imported; the older other one dates the track."""
    seed_library("one_hi")  # a non-empty library, so the import classifies instead of bulk-scanning
    loose("two_hi", "a/track.wav", title="Other", artist="Band")
    lo = loose("two_lo", "b/track.wav", title="Other", artist="Band")
    old = datetime(2012, 5, 1, tzinfo=UTC)
    os.utime(lo, (old.timestamp(), old.timestamp()))

    MusicFolderImporter(loose_root).import_tracks(session)

    tf = _file_at(session, loose_root / "a/track.wav")
    assert _n_files(session) == 2  # the seeded main and the imported best; the low copy is not stored
    assert (tf.track, tf.copies_date) == (None, old)  # import binds nothing; the date rides on the file
    _land(session)
    assert tf.track.date_added == old


def test_better_copy_is_upgrade_and_swaps(
    session, seed_library, loose, loose_root, lib_dir: Path, bank
) -> None:
    """A higher-bitrate copy is `upgrade`; after import + organize it holds Library/, the old one Copies/."""
    track, old = seed_library("one_lo")
    old_rel = old.library_path
    loose("one_hi", "dvd/song.wav")

    (cand,) = classify(session, [loose_root])
    assert cand.verdict is Verdict.UPGRADE

    MusicFolderImporter(loose_root).import_tracks(session)
    new = session.scalars(select(TrackFile).where(TrackFile.id != old.id)).one()
    assert new.track is None  # import binds nothing
    assert new.fingerprint is not None  # carried from the scan cache, so `land` need not recompute
    _land(session)
    assert (new.track, new.unsure) == (track, False)

    FileOrganizer(dst_dir=lib_dir).organize(session)

    assert new.library_path == old_rel
    assert new.is_main and not old.is_main
    assert old.library_path.parts[0] == COPIES_SUBDIR
    assert file_md5(lib_dir / new.library_path) == file_md5(bank["one_hi"])
    assert file_md5(lib_dir / old.library_path) == file_md5(bank["one_lo"])


def test_classify_upgrade_compares_core_files(session, seed_library, loose, loose_root) -> None:
    """Only the core sets the bar: beating it is `upgrade`; beating just a folded file is `have`."""
    track, core_file = seed_library("one_hi")
    folded = make_track(session, "Other", "Band", canon_id=track.id, canon_folded=True)
    fold_file = TrackFile(source_path=Path("/old/fold.wav"), track=folded, bitrate=900_000)
    session.add(fold_file)
    loose("one_lo", "cd1/01.wav")  # 352 kbps
    core_file.bitrate = 100_000
    session.flush()

    (cand,) = classify(session, [loose_root])
    assert cand.verdict is Verdict.UPGRADE  # beats the core (100), though not the folded 900

    core_file.bitrate = 500_000
    fold_file.bitrate = 100_000
    session.flush()
    (cand,) = classify(session, [loose_root])
    assert cand.verdict is Verdict.HAVE  # beats only the folded file


def test_unknown_is_new(session, seed_library, loose, loose_root) -> None:
    """Unmatched audio is `new`; importing creates its TrackFile and the ladder gives it a Track."""
    seed_library("one_hi")
    loose("two_hi", "misc/track.wav", title="Other", artist="Band")

    (cand,) = classify(session, [loose_root])
    assert cand.verdict is Verdict.NEW
    assert cand.group_canon is None

    MusicFolderImporter(loose_root).import_tracks(session)
    _land(session)
    tf = _file_at(session, cand.best)
    assert tf.track is not None
    assert (tf.track.title, tf.track.artist) == ("Other", "Band")


def test_rerun_uses_cache_and_adds_nothing(session, seed_library, loose, loose_root, compute_calls) -> None:
    """Review Focus #5: a second run over the same folders fingerprints nothing and imports nothing."""
    seed_library("one_lo")
    loose("one_hi", "a/up.wav")
    loose("two_hi", "b/new.wav", title="Other", artist="Band")

    first = classify(session, [loose_root])
    assert sorted(c.verdict for c in first) == sorted([Verdict.UPGRADE, Verdict.NEW])
    MusicFolderImporter(loose_root).import_tracks(session)
    n_files = _n_files(session)
    assert n_files == 3
    computed = len(compute_calls)
    _land(session)

    compute_calls.clear()
    # Drop the identity map so run 2 reads the cache rows back from Postgres, not from memory.
    session.expire_all()
    MusicFolderImporter(loose_root).import_tracks(session)
    second = classify(session, [loose_root])

    assert compute_calls == []
    assert computed == 2
    assert _n_files(session) == n_files
    # The same recordings are listed again; what run 1 imported is now in the library.
    assert sorted(c.best for c in second) == sorted(c.best for c in first)
    assert {c.verdict for c in second} == {Verdict.HAVE}


def test_rerun_never_reimports_an_unbound_new_file(session, seed_library, loose, loose_root) -> None:
    """An untagged, unmatched file stays unbound after run 1; run 2 still reports it but adds nothing."""
    seed_library("one_hi")
    loose("two_hi", "x/untitled.wav")
    MusicFolderImporter(loose_root).import_tracks(session)
    assert _n_files(session) == 2

    (cand,) = classify(session, [loose_root])
    assert (cand.verdict, cand.in_library) == (Verdict.NEW, True)
    MusicFolderImporter(loose_root).import_tracks(session)
    assert _n_files(session) == 2


def test_upgrade_beside_an_imported_copy_is_imported(
    session, seed_library, loose, loose_root, prints
) -> None:
    """A folder holding both a copy the library imported and a better one: the better one is imported."""
    track, main = seed_library("one_lo")
    imported = loose("one_lo", "a/old.wav")
    main.source_path = imported  # the library's main came from this very folder (copy-mode organize)
    better = loose("one_hi", "b/new.wav")

    (cand,) = classify(session, [loose_root])
    assert cand.verdict is Verdict.UPGRADE
    assert (cand.best, cand.in_library) == (better, False)

    MusicFolderImporter(loose_root).import_tracks(session)
    _land(session)
    assert _file_at(session, better).track is track


def test_unfingerprinted_library_file_is_fingerprinted_first(
    session, seed_library, loose, loose_root
) -> None:
    """R13: a bound library file without a fingerprint gets one, so an untagged copy reads `have`."""
    track, main = seed_library("one_hi")
    main.fingerprint = main.fp_duration = None
    session.flush()
    loose("one_lo", "cd/01.wav")

    (cand,) = classify(session, [loose_root])

    assert (cand.verdict, cand.group_canon) == (Verdict.HAVE, track)
    assert main.fingerprint is not None


def test_corrupt_file_is_reported_and_skipped(session, seed_library, loose, loose_root) -> None:
    """An unreadable file never aborts the import; the readable ones are still classified."""
    seed_library("one_hi")
    loose("two_hi", "a/fine.wav")
    bad = loose_root / "a" / "broken.mp3"
    bad.write_bytes(b"not audio at all")

    (cand,) = classify(session, [loose_root])

    assert bad not in cand.paths
    MusicFolderImporter(loose_root).import_tracks(session)  # does not raise


def test_dry_run_swap_touches_nothing(session, seed_library, loose, loose_root, lib_dir: Path, bank) -> None:
    """A dry-run organize of an imported upgrade plans the swap but leaves every byte where it was."""
    _track, old = seed_library("one_lo")
    old_rel = old.library_path
    src = loose("one_hi", "dvd/song.wav")
    MusicFolderImporter(loose_root).import_tracks(session)
    _land(session)
    new = session.scalars(select(TrackFile).where(TrackFile.id != old.id)).one()

    FileOrganizer(dst_dir=lib_dir, dry_run=True).organize(session)

    assert new.library_path == old_rel  # planned
    assert old.library_path.parts[0] == COPIES_SUBDIR
    assert src.exists()
    assert file_md5(lib_dir / old_rel) == file_md5(bank["one_lo"])
    assert not (lib_dir / COPIES_SUBDIR).exists()


def test_report_names_untagged_copies_after_the_library_track(
    session, seed_library, loose, loose_root
) -> None:
    """An untagged copy's report line borrows the matched track's artist and title, then the totals."""
    seed_library("one_hi")
    loose("one_lo", "cd/01.wav")
    loose("one_lo", "cd2/01.wav")

    with console.capture() as cap:
        MusicFolderImporter(loose_root).import_tracks(session)

    out = cap.get()
    assert "have     Artist — Song  [2 copies]" in out
    assert "0 new, 0 upgrade, 0 unsure, 1 have — 0 file(s) to import" in out


def test_import_onto_cloud_only_track_binds_and_backfills(session, seed_library, loose, loose_root) -> None:
    """I-1: a file whose tags hit a cloud-only track is `new` there; `land` binds it and fills empty fields.

    The backfill never touches the natural key (title, artist, album, album artist), so the pair
    decisions naming the track stay live.
    """
    seed_library("one_hi")
    member = make_track(session, title="Other", artist="X")  # cloud-only: no file, no duration
    key = (member.title, member.artist, member.album, member.album_artist)
    tagged = loose("two_hi", "a/other.wav", title="Other", artist="X")

    (cand,) = classify(session, [loose_root])
    assert (cand.verdict, cand.group_canon) == (Verdict.NEW, member)  # its first file, nothing to be same as
    MusicFolderImporter(loose_root).import_tracks(session)
    _land(session)

    tf = _file_at(session, tagged)
    assert (tf.track, tf.unsure) == (member, False)
    assert member.duration == SECONDS
    assert (member.title, member.artist, member.album, member.album_artist) == key


def test_untagged_new_files_are_reported_unbound(session, seed_library, loose, loose_root) -> None:
    """I-3: a new file with no tags that matches nothing is imported unbound, and the summary says so."""
    seed_library("one_hi")
    untitled = loose("two_hi", "x/untitled.wav")

    with console.capture() as cap:
        MusicFolderImporter(loose_root).import_tracks(session)

    out = cap.get()
    assert "1 new, 0 upgrade, 0 unsure, 0 have — 1 file(s) to import" in out
    assert "1 new file(s) have no tags: `land` cannot bind them" in out
    _land(session)
    assert _file_at(session, untitled).track is None


def test_tagged_new_file_has_no_unbound_line(session, seed_library, loose, loose_root) -> None:
    """A new file with a title gets a Track from its tags, so no unbound line is printed."""
    seed_library("one_hi")
    loose("two_hi", "x/named.wav", title="Named")

    with console.capture() as cap:
        MusicFolderImporter(loose_root).import_tracks(session)

    assert "have no tags" not in cap.get()


def test_empty_library_skips_an_unreadable_file(session, loose, loose_root) -> None:
    """M-4: an empty library is classified like any other; one corrupt file is reported and skipped."""
    fine = loose("one_hi", "a/fine.wav")
    bad = loose_root / "a" / "broken.mp3"
    bad.write_bytes(b"not audio at all")

    with console.capture() as cap:
        MusicFolderImporter(loose_root).import_tracks(session)

    assert "skipped" in cap.get() and "broken.mp3" in cap.get()
    assert [tf.source_path for tf in session.scalars(select(TrackFile))] == [fine]


# ── the one rule: surely same / surely different / unsure (#18) ──────────────────


def test_truncated_better_copy_is_unsure_and_never_main(
    session, seed_library, loose, loose_root, lib_dir: Path
) -> None:
    """A same-tag copy at a higher bitrate but cut short is `unsure`: kept on the track, never main."""
    track, old = seed_library("one_lo")
    cut = loose("one_cut", "radio/song.wav", title="Song", artist="Artist", album="Album")

    (cand,) = classify(session, [loose_root])
    assert (cand.verdict, cand.reason, cand.group_canon) == (Verdict.UNSURE, Reason.DURATION_GAP, track)

    MusicFolderImporter(loose_root).import_tracks(session)
    _land(session)
    new = _file_at(session, cut)
    assert (new.track, new.unsure, new.bind_method) == (track, True, BindMethod.TAGS_EXACT)

    recompute_main_files(session)
    FileOrganizer(dst_dir=lib_dir).organize(session)
    assert old.is_main and not new.is_main
    assert new.library_path.parts[0] == COPIES_SUBDIR

    [row] = review_pairs(session)["rows"]
    assert (row["unsure"]["file_id"], row["other"]["file_id"]) == (new.id, old.id)
    assert row["reason"] == "duration_gap"


def test_same_tag_arrangement_is_unsure_on_the_same_track(session, seed_library, loose, loose_root) -> None:
    """Another arrangement under the same tags matches by tags only: one track, the newcomer unsure."""
    track, old = seed_library("one_hi")
    other = loose("two_hi", "live/song.wav", title="Song", artist="Artist", album="Album")

    (cand,) = classify(session, [loose_root])
    assert (cand.verdict, cand.reason) == (Verdict.UNSURE, Reason.TAGS_ONLY)

    MusicFolderImporter(loose_root).import_tracks(session)
    _land(session)
    new = _file_at(session, other)
    assert (new.track, new.unsure, old.unsure) == (track, True, False)
    [row] = review_pairs(session)["rows"]
    assert (row["unsure"]["file_id"], row["other"]["file_id"]) == (new.id, old.id)
    assert row["reason"] == "tags_only"


def test_identical_bytes_are_have_and_write_nothing(session, seed_library, loose, loose_root) -> None:
    """A byte-identical copy of a library file is `have`: no TrackFile is written."""
    track, _old = seed_library("one_hi")
    loose("one_hi", "backup/song.wav")

    (cand,) = classify(session, [loose_root])
    assert (cand.verdict, cand.group_canon) == (Verdict.HAVE, track)
    MusicFolderImporter(loose_root).import_tracks(session)
    assert _n_files(session) == 1


def test_same_audio_marked_clean_is_unsure_not_upgrade(session, seed_library, loose, loose_root) -> None:
    """Same audio, better bitrate, but marked clean against an unmarked library file: `unsure`."""
    seed_library("one_lo")
    loose("one_hi", "clean/song.wav", title="Song (Clean)", artist="Artist", album="Album")

    (cand,) = classify(session, [loose_root])
    assert (cand.verdict, cand.reason) == (Verdict.UNSURE, Reason.ADVISORY)


def test_empty_library_two_imports_follow_the_same_rule(
    session, lib_dir, loose, loose_root, tmp_path
) -> None:
    """Two folders imported one after the other into an empty library, before any `land`.

    The second import sees the first one's (unbound) files: a repeat is `have`, a same-tag arrangement is
    `unsure`. `land` then puts both kept files on one track, the arrangement unsure.
    """
    assert not hasattr(scan, "MusicScanner")
    first_root = tmp_path / "first"
    loose("one_hi", "first/a.wav", title="Song", artist="Artist", album="Album")
    shutil.move(loose_root / "first", first_root)
    loose("one_lo", "second/a.wav", title="Song", artist="Artist", album="Album")
    arrangement = loose("two_hi", "second/b.wav", title="Song", artist="Artist", album="Album")

    MusicFolderImporter(first_root).import_tracks(session)
    verdicts = {c.best.name: c.verdict for c in classify(session, [loose_root])}
    assert verdicts == {"a.wav": Verdict.HAVE, "b.wav": Verdict.UNSURE}
    MusicFolderImporter(loose_root).import_tracks(session)
    assert _n_files(session) == 2

    _land(session)
    (track,) = session.scalars(select(Track))
    assert sorted(f.unsure for f in track.files) == [False, True]
    assert _file_at(session, arrangement).unsure


def test_one_batch_same_tags_twice_is_unsure(session, lib_dir, loose, loose_root) -> None:
    """Within one batch, a second recording under an earlier one's tags is `unsure`."""
    loose("one_hi", "a/x.wav", title="Song", artist="Artist", album="Album")
    loose("two_hi", "b/y.wav", title="Song", artist="Artist", album="Album")

    assert sorted(c.verdict for c in classify(session, [loose_root])) == [Verdict.NEW, Verdict.UNSURE]


def test_apple_export_and_folder_into_empty_db_bind_by_path(session, lib_dir, loose, loose_root) -> None:
    """A folder imported before the Apple export it belongs to: `land` binds its file by the export's path.

    Binding at import would have made a Track from the file's own tags beside the export's track.
    """
    data = _track_data(name="Path Song", artist="Path Artist", album="Path Album", album_artist="Path Artist")
    do_import_tracks(session, {str(data["Track ID"]): data})
    st = session.scalars(select(SourceTrack)).one()
    rel = st.possible_locations(max_suffix=2)[0]
    path = loose("one_hi", str(rel), title="Tagged Song", artist="Tag Artist", album="Tag Album")
    session.execute(delete(SourceTrack))  # the export lands after the folder: start from the folder alone

    MusicFolderImporter(loose_root).import_tracks(session)
    do_import_tracks(session, {str(data["Track ID"]): data})
    _land(session)

    tf = _file_at(session, path)
    assert (tf.bind_method, tf.track.title) == (BindMethod.APPLE_PATH, "Path Song")
    assert session.scalars(select(Track).where(Track.title == "Tagged Song")).all() == []


# ── version labels (#18, part 2) ─────────────────────────────────────────────────


def test_version_label_splits_a_track_and_survives_a_rebuild(session, lib_dir, loose, loose_root) -> None:
    """Label the unsure file "acoustic": two tracks, the pair leaves the review list, and a rebuilt DB
    (restore the mirror, import, land) comes back to the same two tracks."""
    tags = {"title": "Song", "artist": "Artist", "album": "Album"}
    loose("one_hi", "a/studio.wav", **tags)
    acoustic = loose("two_hi", "b/acoustic.wav", **tags)
    mirror = settings.decisions_file
    install_mirror(session, mirror)
    MusicFolderImporter(loose_root).import_tracks(session)
    _land(session)
    tf = _file_at(session, acoustic)
    assert tf.unsure and len(review_pairs(session)["rows"]) == 1

    set_version_label(session, tf.id, "acoustic")
    session.commit()

    def versions() -> dict[str, str]:
        """version -> the file name its track holds."""
        return {t.version: t.files[0].source_path.name for t in session.scalars(select(Track))}

    assert versions() == {"": "studio.wav", "acoustic": "acoustic.wav"}
    assert review_pairs(session)["rows"] == []
    assert json.loads(mirror.read_text())["labels"] == [
        {"content_hash": tf.content_hash, "label": "acoustic", "decided_at": ANY, "origin": "mcp"}
    ]

    # The rebuild: every table emptied, then the owner's decisions restored, import, land.
    names = ", ".join(f'"{t.name}"' for t in AirdromeBase.metadata.sorted_tables)
    session.execute(text(f"TRUNCATE {names} RESTART IDENTITY CASCADE"))
    session.expunge_all()
    assert restore_if_empty(session, mirror) >= 1
    MusicFolderImporter(loose_root).import_tracks(session)
    _land(session)
    auto_deduplicate(session, RECOMMENDED_SETS)
    assert versions() == {"": "studio.wav", "acoustic": "acoustic.wav"}
    assert not any(f.unsure for f in session.scalars(select(TrackFile)))
    assert all(t.canon_id is None for t in session.scalars(select(Track)))  # `dedup` keeps them apart
    assert all(f.is_main for f in session.scalars(select(TrackFile)))


def test_relabel_keeps_the_version_apart_from_the_unversioned_track(session, lib_dir, loose, loose_root):
    """Relabel "live" → "acoustic": `dedup` still never groups it with the unversioned track."""
    tags = {"title": "Song", "artist": "Artist", "album": "Album"}
    loose("one_hi", "a/studio.wav", **tags)
    other = loose("two_hi", "b/other.wav", **tags)
    MusicFolderImporter(loose_root).import_tracks(session)
    _land(session)
    tf = _file_at(session, other)
    set_version_label(session, tf.id, "live")
    set_version_label(session, tf.id, "acoustic")

    auto_deduplicate(session, RECOMMENDED_SETS)

    by_version = {t.version: t for t in session.scalars(select(Track))}
    plain, acoustic = by_version[""], by_version["acoustic"]
    assert (plain.canon or plain) is not (acoustic.canon or acoustic)
    assert acoustic.files == [tf] and tf.is_main


def test_labeling_a_path_bound_file_lands_the_same_after_a_rebuild(session, lib_dir, loose, loose_root):
    """A file bound by an export's path (its tags name another track) splits off by its own tags, and a
    rebuilt DB lands exactly the same set of tracks."""
    data = _track_data(name="Path Song", artist="Path Artist", album="Path Album", album_artist="Path Artist")
    do_import_tracks(session, {str(data["Track ID"]): data})
    rel = session.scalars(select(SourceTrack)).one().possible_locations(max_suffix=2)[0]
    path = loose("one_hi", str(rel), title="Tagged Song", artist="Tag Artist", album="Tag Album")
    mirror = settings.decisions_file
    install_mirror(session, mirror)
    MusicFolderImporter(loose_root).import_tracks(session)
    _land(session)
    tf = _file_at(session, path)
    assert tf.bind_method is BindMethod.APPLE_PATH

    set_version_label(session, tf.id, "demo")
    session.commit()

    def tracks() -> set[tuple]:
        """(title, version, files) of every track."""
        return {(t.title, t.version, len(t.files)) for t in session.scalars(select(Track))}

    before = tracks()
    assert ("Tagged Song", "demo", 1) in before and tf.bind_method is BindMethod.TAGS_EXACT

    names = ", ".join(f'"{t.name}"' for t in AirdromeBase.metadata.sorted_tables)
    session.execute(text(f"TRUNCATE {names} RESTART IDENTITY CASCADE"))
    session.expunge_all()
    restore_if_empty(session, mirror)
    do_import_tracks(session, {str(data["Track ID"]): data})
    MusicFolderImporter(loose_root).import_tracks(session)
    _land(session)
    assert tracks() == before


def test_removing_the_label_moves_the_file_back(session, lib_dir, loose, loose_root) -> None:
    """`set_version_label(file, None)` drops the label and the file returns to the unversioned track."""
    tags = {"title": "Song", "artist": "Artist", "album": "Album"}
    loose("one_hi", "a/studio.wav", **tags)
    other = loose("two_hi", "b/other.wav", **tags)
    MusicFolderImporter(loose_root).import_tracks(session)
    _land(session)
    tf = _file_at(session, other)
    plain = tf.track

    set_version_label(session, tf.id, "live")
    assert (tf.track.version, tf.unsure) == ("live", False)
    set_version_label(session, tf.id, None)
    assert (tf.track, tf.unsure) == (plain, True)  # back beside the studio file, unsure again
    assert session.scalars(select(VersionLabel)).all() == []
