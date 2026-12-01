"""#58: only the main lives in Library/ (organize evicts a copy), and the owner's main file choice.

The motivating case is Flux Pavilion's *Double Edge*: the album file (256 kbps m4a, 206 s) and a Need for
Speed edit (320 kbps mp3, 186 s, intro cut) share a MusicBrainz recording id, so both tracks are in the
group's core and `file_rank` makes the edit main. The owner wants the long album file to play.
"""

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import ANY

import pytest
from sqlalchemy import select
from typer.testing import CliRunner

from airdrome.conf import settings
from airdrome.enums import BindMethod, DecisionOrigin
from airdrome.library import COPIES_SUBDIR, MAIN_SUBDIR, MUSIC_SUBDIR
from airdrome.library.edits import EditError, choose_main_file, clear_main_choice, mark_different
from airdrome.library.organize import FileOrganizer, pending_canons
from airdrome.library.review import review_pairs
from airdrome.models import AirdromeBase, MainFileChoice, Track, TrackFile
from airdrome.normalize.dedup.auto import auto_deduplicate
from airdrome.normalize.dedup.decisions import MainChoice
from airdrome.normalize.dedup.grouping import RECOMMENDED_SETS
from airdrome.normalize.dedup.mirror import install_mirror, restore_if_empty
from airdrome.normalize.dedup.persistence import recompute_main_files
from airdrome.normalize.dedup.store import carry_file_decisions, import_decisions, upsert_main
from airdrome.terminal.app import app

from factories import make_track


REC = "33333333-3333-3333-3333-333333333333"
T0 = datetime(2026, 1, 1, tzinfo=UTC)


def _rel(subdir: str, track: Track, ext: str, suffix: int = 0) -> Path:
    """The organized path of `track` under `subdir` (Library/ or Copies/)."""
    return Path(subdir) / MUSIC_SUBDIR / track.generate_relative_path(ext=ext, suffix=suffix)


def _file(s, track: Track, name: str, *, bitrate: int, ext: str = "mp3", **kw) -> TrackFile:
    """A file of `track` with a content hash named after it (no file on disk)."""
    tf = TrackFile(
        source_path=Path(f"/src/{name}.{ext}"),
        track_id=track.id,
        bitrate=bitrate,
        content_hash=f"h-{name}",
        **kw,
    )
    s.add(tf)
    s.flush()
    return tf


def _placed(
    s, dst_dir: Path, track: Track, rel: Path, name: str, *, bitrate: int, is_main: bool
) -> TrackFile:
    """A file of `track` already placed at `rel` (its bytes are its name), its source gone."""
    (dst_dir / rel).parent.mkdir(parents=True, exist_ok=True)
    (dst_dir / rel).write_bytes(name.encode())
    tf = _file(s, track, name, bitrate=bitrate, ext=rel.suffix[1:], library_path=rel, is_main=is_main)
    tf.source_path = dst_dir.parent / "gone" / rel
    s.flush()
    return tf


def _double_edge(s) -> tuple[Track, Track, TrackFile, TrackFile]:
    """The album track (canon) and the NFS track (an automatic twin), one file each, same recording id."""
    album = make_track(s, "Double Edge", "Flux Pavilion", album="Blow the Roof", date_added=T0)
    nfs = make_track(
        s, "Double Edge", "Flux Pavilion", album="Need for Speed Most Wanted", date_added=T0 + timedelta(1)
    )
    nfs.canon = album
    nfs.canon_method = BindMethod.MBID
    long = _file(s, album, "album", bitrate=256_000, ext="m4a", recording_mbid=REC, duration=206)
    edit = _file(s, nfs, "edit", bitrate=320_000, recording_mbid=REC, duration=186)
    s.flush()
    return album, nfs, long, edit


# ── B: organize evicts a copy from Library/ ─────────────────────────────────────


@pytest.fixture()
def two_in_library(session, tmp_path: Path) -> tuple[Track, TrackFile, TrackFile, Path]:
    """Two tracks placed apart, then joined by dedup: the main and a copy both sit in Library/."""
    dst_dir = tmp_path / "library"
    canon = make_track(session, "Song", "Artist", album="Album")
    twin = make_track(session, "Song", "Artist", album="Compilation")
    twin.canon = canon
    twin.canon_method = BindMethod.DEDUP_FLAGS
    main = _placed(
        session, dst_dir, canon, _rel(MAIN_SUBDIR, canon, "mp3"), "main", bitrate=320_000, is_main=True
    )
    copy = _placed(
        session, dst_dir, twin, _rel(MAIN_SUBDIR, twin, "mp3"), "copy", bitrate=256_000, is_main=False
    )
    return canon, main, copy, dst_dir


@pytest.mark.parametrize("copy_mode", [False, True])
def test_organize_moves_a_copy_out_of_library(session, two_in_library, copy_mode) -> None:
    """The copy moves (in either mode) to the group's Copies/ path; a second run moves nothing."""
    canon, main, copy, dst_dir = two_in_library
    old = dst_dir / copy.library_path
    assert pending_canons(session) == [canon]

    assert FileOrganizer(dst_dir=dst_dir, copy=copy_mode).organize(session) == 1

    assert copy.library_path == _rel(COPIES_SUBDIR, canon, "mp3")
    assert (dst_dir / copy.library_path).read_bytes() == b"copy"
    assert not old.exists()  # moved, never copied: no stale file left in the player's tree
    assert main.library_path == _rel(MAIN_SUBDIR, canon, "mp3") and main.is_main and not copy.is_main
    assert pending_canons(session) == []
    assert FileOrganizer(dst_dir=dst_dir, copy=copy_mode).organize(session) == 0


def test_dry_run_reports_the_eviction_and_touches_no_file(session, two_in_library) -> None:
    """A dry run counts the eviction and plans the Copies/ path a real run takes, moving nothing."""
    canon, _main, copy, dst_dir = two_in_library
    before = sorted(dst_dir.rglob("*"))

    assert FileOrganizer(dst_dir=dst_dir, dry_run=True).organize(session) == 1

    assert copy.library_path == _rel(COPIES_SUBDIR, canon, "mp3")
    assert sorted(dst_dir.rglob("*")) == before


def test_a_copy_whose_library_file_is_gone_is_placed_again_from_its_source(session, two_in_library) -> None:
    """A recorded Library/ path with no file behind it: the copy comes back from its source, into Copies/."""
    canon, _main, copy, dst_dir = two_in_library
    (dst_dir / copy.library_path).unlink()
    source = dst_dir.parent / "src" / "copy.mp3"
    source.parent.mkdir()
    source.write_bytes(b"from source")
    copy.source_path = source
    session.flush()

    FileOrganizer(dst_dir=dst_dir, copy=True).organize(session)

    assert copy.library_path == _rel(COPIES_SUBDIR, canon, "mp3")
    assert (dst_dir / copy.library_path).read_bytes() == b"from source"
    assert source.exists()  # copy mode keeps the source


# ── the owner's main file choice ────────────────────────────────────────────────


def test_file_rank_alone_plays_the_edit(session) -> None:
    """The bug in the ticket: both tracks in the core, so the 320 kbps edit wins on rank."""
    _album, _nfs, long, edit = _double_edge(session)
    recompute_main_files(session)
    assert edit.is_main and not long.is_main


def test_the_chosen_file_plays_and_clearing_gives_the_rank_back(session) -> None:
    """`choose_main_file` makes the album file main at once; clearing hands it back to `file_rank`."""
    _album, _nfs, long, edit = _double_edge(session)
    recompute_main_files(session)

    choose_main_file(session, long.id)
    assert long.is_main and not edit.is_main
    recompute_main_files(session)  # a later dedup run keeps it
    assert long.is_main and not edit.is_main

    clear_main_choice(session, edit.id)  # any file of the group clears the group's choice
    assert edit.is_main and not long.is_main
    assert session.scalars(select(MainFileChoice)).all() == []


def test_a_chosen_unsure_or_folded_file_still_plays(session) -> None:
    """The choice beats the unsure flag and the core boundary (a manually folded twin)."""
    canon = make_track(session, "Song", "Artist", album="Album")
    folded = make_track(session, "Song (Edit)", "Artist", album="Single")
    folded.canon, folded.canon_folded = canon, True
    best = _file(session, canon, "best", bitrate=320_000)
    unsure = _file(session, canon, "unsure", bitrate=128_000, unsure=True)
    other = _file(session, folded, "folded", bitrate=96_000)

    for chosen in (unsure, other):
        choose_main_file(session, chosen.id)
        assert [f for f in (best, unsure, other) if f.is_main] == [chosen]


def test_choosing_drops_the_other_choices_of_the_group(session) -> None:
    """One choice per group: the newest choice replaces the old one, so clearing has nothing to reveal."""
    _album, _nfs, long, edit = _double_edge(session)
    choose_main_file(session, long.id)
    choose_main_file(session, edit.id)

    assert session.scalars(select(MainFileChoice.content_hash)).all() == ["h-edit"]
    assert edit.is_main


def test_a_choice_on_a_file_that_left_the_group_is_ignored_there(session) -> None:
    """The chosen file's track leaves the group: the group falls back to its best copy."""
    album, nfs, long, edit = _double_edge(session)
    third = make_track(session, "Double Edge", "Flux Pavilion", album="Remixes")
    third.canon, third.canon_method = album, BindMethod.MBID
    hi = _file(session, third, "hi", bitrate=192_000, recording_mbid=REC)
    choose_main_file(session, long.id)
    assert long.is_main

    # The album track leaves: nfs becomes the root of what remains, the album stands alone.
    nfs.canon, third.canon = None, nfs
    session.flush()
    recompute_main_files(session)

    assert edit.is_main and not hi.is_main  # the rest of the group: back to file_rank
    assert long.is_main  # the chosen file still plays where it went


def test_when_two_chosen_groups_are_joined_the_newest_choice_wins(session) -> None:
    """Each group had a choice; joined, the newer one plays."""
    album, nfs, long, edit = _double_edge(session)
    nfs.canon = None
    session.flush()
    upsert_main(session, MainChoice("h-album", T0 + timedelta(hours=2), DecisionOrigin.MCP))
    upsert_main(session, MainChoice("h-edit", T0 + timedelta(hours=1), DecisionOrigin.MCP))
    nfs.canon = album
    session.flush()

    recompute_main_files(session)

    assert long.is_main and not edit.is_main


def test_organize_puts_the_chosen_file_in_library_and_the_old_main_in_copies(session, tmp_path) -> None:
    """Acceptance: after the choice, organize swaps the album file into Library/, the edit into Copies/."""
    dst_dir = tmp_path / "library"
    album, nfs, long, edit = _double_edge(session)
    for tf, name, track, ext in ((long, "album", album, "m4a"), (edit, "edit", nfs, "mp3")):
        rel = _rel(MAIN_SUBDIR, track, ext)
        (dst_dir / rel).parent.mkdir(parents=True, exist_ok=True)
        (dst_dir / rel).write_bytes(name.encode())
        tf.library_path = rel
    recompute_main_files(session)  # the edit is main by rank, both files sit in Library/
    session.flush()

    choose_main_file(session, long.id)
    FileOrganizer(dst_dir=dst_dir).organize(session)

    assert long.is_main and long.library_path is not None and long.library_path.parts[0] == MAIN_SUBDIR
    assert edit.library_path == _rel(COPIES_SUBDIR, album, "mp3")
    assert (dst_dir / edit.library_path).read_bytes() == b"edit"
    assert FileOrganizer(dst_dir=dst_dir).organize(session) == 0


def test_organize_alone_honours_the_choice(session, tmp_path) -> None:
    """A stale flag (no recompute since the choice) does not make organize pick by rank."""
    dst_dir = tmp_path / "library"
    _album, _nfs, long, edit = _double_edge(session)
    for tf in (long, edit):
        tf.source_path = tmp_path / tf.source_path.name
        tf.source_path.write_bytes(str(tf.content_hash).encode())
    upsert_main(session, MainChoice("h-album", T0, DecisionOrigin.MCP))  # stored, no recompute

    FileOrganizer(dst_dir=dst_dir, copy=True).organize(session)

    assert long.library_path is not None and edit.library_path is not None
    assert long.is_main and long.library_path.parts[0] == MAIN_SUBDIR
    assert edit.library_path.parts[0] == COPIES_SUBDIR


def test_edits_refuse_a_file_they_cannot_name(session) -> None:
    """Unknown id, no content hash, or bound to no track."""
    t = make_track(session, "Song", "Artist")
    no_hash = TrackFile(source_path=Path("/src/x.mp3"), track_id=t.id)
    unbound = TrackFile(source_path=Path("/src/y.mp3"), content_hash="h-y")
    session.add_all([no_hash, unbound])
    session.flush()
    for file_id, message in (
        (10**9, "unknown file"),
        (no_hash.id, "no content hash"),
        (unbound.id, "no track"),
    ):
        with pytest.raises(EditError, match=message):
            choose_main_file(session, file_id)


# ── the choice survives: mirror, rebuild, re-tag ───────────────────────────────


def test_the_choice_survives_a_rebuilt_database(session, tmp_path, monkeypatch) -> None:
    """Choose → mirror → every table emptied → the same rows back → restore → dedup: the album file plays."""
    mirror = tmp_path / ".airdrome" / "decisions.json"
    monkeypatch.setattr(settings, "decisions_filepath", mirror)
    install_mirror(session, mirror)
    _album, _nfs, long, _edit = _double_edge(session)
    choose_main_file(session, long.id)
    session.commit()
    assert json.loads(mirror.read_text())["mains"] == [
        {"content_hash": "h-album", "decided_at": ANY, "origin": "mcp"}
    ]

    for table in reversed(AirdromeBase.metadata.sorted_tables):
        session.execute(table.delete())
    session.expunge_all()
    # What import + land give back: the two tracks, unlinked, each with its file.
    album = make_track(session, "Double Edge", "Flux Pavilion", album="Blow the Roof", date_added=T0)
    nfs = make_track(session, "Double Edge", "Flux Pavilion", album="Need for Speed Most Wanted")
    long = _file(session, album, "album", bitrate=256_000, ext="m4a", recording_mbid=REC, duration=206)
    edit = _file(session, nfs, "edit", bitrate=320_000, recording_mbid=REC, duration=186)
    assert restore_if_empty(session, mirror) == 1

    auto_deduplicate(session, RECOMMENDED_SETS)

    assert (nfs.canon or nfs) is (album.canon or album)  # one group, by the recording id
    assert long.is_main and not edit.is_main


def test_dedup_import_carries_the_main_choices(session, tmp_path, monkeypatch) -> None:
    """`dedup-import` of a decisions file brings its `mains` section in, like every other section."""
    monkeypatch.setattr("airdrome.terminal.app.upgrade_to_head", lambda: None)
    monkeypatch.setattr("airdrome.terminal.app.Session", lambda *a, **k: session)
    monkeypatch.setattr(settings, "decisions_filepath", tmp_path / ".airdrome" / "decisions.json")
    src = tmp_path / "archived.json"
    entry = {"content_hash": "h-album", "decided_at": T0.isoformat(), "origin": "mcp"}
    src.write_text(json.dumps({"version": 3, "mains": [entry]}))

    result = CliRunner().invoke(app, ["dedup-import", str(src)])

    assert result.exit_code == 0, result.output
    assert session.scalars(select(MainFileChoice.content_hash)).all() == ["h-album"]


def test_import_refuses_a_file_chosen_twice(session) -> None:
    """Like every other decision: one row per file in an import."""
    m = MainChoice("h", T0, DecisionOrigin.IMPORT)
    with pytest.raises(ValueError, match="main file choice"):
        import_decisions(session, [], [], mains=[m, m])


def test_the_choice_follows_a_re_tagged_file(session) -> None:
    """`maint enrich` moves the choice to the new hash, like a version label."""
    upsert_main(session, MainChoice("old", T0, DecisionOrigin.MCP))

    assert carry_file_decisions(session, {"old": "new"}) == 1

    assert session.scalars(select(MainFileChoice.content_hash)).all() == ["new"]


# ── the review list ─────────────────────────────────────────────────────────────


def test_choosing_the_main_settles_the_review_row(session) -> None:
    """The edit is unsure beside the album file; choosing either side drops the row, the flag stays."""
    album = make_track(session, "Double Edge", "Flux Pavilion", album="Blow the Roof")
    long = _file(session, album, "album", bitrate=256_000, ext="m4a", is_main=True)
    edit = _file(session, album, "edit", bitrate=320_000, unsure=True)
    assert [r["unsure"]["file_id"] for r in review_pairs(session)["rows"]] == [edit.id]

    choose_main_file(session, long.id)

    assert review_pairs(session)["rows"] == []
    assert edit.unsure and long.is_main


def test_a_choice_in_another_group_leaves_the_row(session) -> None:
    """Only a choice on one of the row's two files settles it."""
    album = make_track(session, "Song", "Artist", album="Album")
    _file(session, album, "main", bitrate=256_000, is_main=True)
    _file(session, album, "unsure", bitrate=320_000, unsure=True)
    elsewhere = make_track(session, "Other", "Artist")
    chosen = _file(session, elsewhere, "elsewhere", bitrate=128_000)
    choose_main_file(session, chosen.id)

    assert len(review_pairs(session)["rows"]) == 1


def test_mark_different_moves_the_chosen_file_with_its_track(session) -> None:
    """A "different" splits the group: the chosen file plays in its own half, the rest by rank."""
    album, nfs, long, edit = _double_edge(session)
    choose_main_file(session, edit.id)
    mark_different(session, album.id, nfs.id)
    assert edit.is_main and long.is_main  # two groups now, one main each
