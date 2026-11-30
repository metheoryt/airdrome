"""The Picard round-trip (#52, docs/model.md *File*): list untagged files, pick up a re-tagged source.

The owner tags the source; `maint enrich` reads it, refreshes the library copy, and moves the owner's
decisions keyed by the old content hash to the new one when the audio is the same. Files are re-tagged
here with mutagen as Picard does it: an ID3 title and the MusicBrainz recording id in a UFID frame.
"""

import json
import shlex
import shutil
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path

import pytest
from mutagen.id3 import TIT2, UFID
from mutagen.wave import WAVE
from sqlalchemy import select
from sqlalchemy.orm import Session
from typer.testing import CliRunner

from airdrome.conf import settings
from airdrome.enums import BindMethod, DecisionKind, DecisionOrigin, Source
from airdrome.library.enrich import reenrich
from airdrome.library.tags import file_md5
from airdrome.library.untagged import UntaggedFolder, picard_commands, untagged_folders
from airdrome.models import FilePairDecision, TrackFile, TrackPlay, VersionLabel
from airdrome.normalize.dedup.decisions import Label, file_pair
from airdrome.normalize.dedup.store import upsert_file_pair, upsert_label
from airdrome.terminal.app import app
from tests.conftest import write_wav
from tests.factories import make_track


MBID = "2f4a2c3e-1111-4222-8333-944455556666"
AT = datetime(2026, 11, 1, tzinfo=UTC)
OTHER = "f" * 32  # the content hash of another file, the far end of a file pair


def picard_retag(path: Path, title: str, mbid: str | None = MBID) -> None:
    """Rewrite `path`'s tags in place as Picard does: a title, and the recording id in a UFID frame."""
    w = WAVE(path)
    if w.tags is None:
        w.add_tags()
    assert w.tags is not None
    w.tags.add(TIT2(encoding=3, text=[title]))
    if mbid:
        w.tags.add(UFID(owner="http://musicbrainz.org", data=mbid.encode()))
    w.save()


@pytest.fixture()
def library(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """An empty `LIBRARY_DIR` for this test."""
    lib = tmp_path / "lib"
    lib.mkdir()
    monkeypatch.setattr(settings, "library_dir", lib)
    return lib


@pytest.fixture(scope="module")
def wavs(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Path]:
    """Two 30 s wavs of different audio, synthesized once (a fingerprint match needs ~20 s of overlap)."""
    d = tmp_path_factory.mktemp("wavs")
    return {"song": write_wav(d / "song.wav", seed=1), "other": write_wav(d / "other.wav", seed=7)}


@pytest.fixture()
def organized(session: Session, tmp_path: Path, library: Path, wavs: dict[str, Path]) -> TrackFile:
    """An enriched, organized main file: a source wav and its library copy (same bytes), no recording id."""
    src = tmp_path / "src" / "Album" / "song.wav"
    src.parent.mkdir(parents=True)
    shutil.copy2(wavs["song"], src)
    rel = Path("Library/Artist/Album/song.wav")
    (library / rel).parent.mkdir(parents=True)
    shutil.copy2(src, library / rel)
    tf = TrackFile(source_path=src, library_path=rel, track=make_track(session, title="song"), is_main=True)
    session.add(tf)
    session.flush()
    reenrich(session)
    assert tf.recording_mbid is None
    return tf


def _decide(session: Session, content_hash: str) -> None:
    """Store a version label and a file pair on `content_hash`, as the owner's MCP edits do."""
    upsert_label(session, Label(content_hash, "live", AT, DecisionOrigin.MCP))
    upsert_file_pair(session, file_pair(content_hash, OTHER, DecisionKind.SAME, AT, DecisionOrigin.MCP))


def _labels(session: Session) -> dict[str, str]:
    """content hash -> label, as stored."""
    return dict(session.execute(select(VersionLabel.content_hash, VersionLabel.label)).all())


def _pairs(session: Session) -> set[tuple[str, str]]:
    """Every stored file pair as (a, b)."""
    return set(session.execute(select(FilePairDecision.hash_a, FilePairDecision.hash_b)).tuples())


def test_retagged_source_is_picked_up(session: Session, organized: TrackFile, library: Path) -> None:
    """A source re-tagged in Picard keeps its file, track and flags, gains its id, and refreshes the copy."""
    old = organized.content_hash
    assert old
    _decide(session, old)
    track_id, file_id = organized.track_id, organized.id
    picard_retag(organized.source_path, "Song (Picard)")

    stats = reenrich(session)

    new = organized.content_hash
    assert new and new != old
    assert (organized.id, organized.track_id, organized.is_main, organized.unsure) == (
        file_id,
        track_id,
        True,
        False,
    )
    assert (organized.recording_mbid, organized.mbid_source, organized.title) == (
        MBID,
        BindMethod.MBID,
        "Song (Picard)",
    )
    assert organized.fingerprint is not None
    assert file_md5(library / organized.library_path) == new  # Navidrome's copy has the new tags
    assert _labels(session) == {new: "live"}
    assert _pairs(session) == {tuple(sorted((new, OTHER)))}
    assert (stats.tags_changed, stats.ids_gained, stats.copies_refreshed, stats.decisions_moved) == (
        1,
        1,
        1,
        2,
    )
    assert stats.audio_changed == 0


def test_second_enrich_changes_nothing(session: Session, organized: TrackFile) -> None:
    """Once a re-tag is picked up, another pass finds nothing to do."""
    assert organized.content_hash
    _decide(session, organized.content_hash)
    picard_retag(organized.source_path, "Song (Picard)")
    reenrich(session)
    labels, pairs = _labels(session), _pairs(session)

    stats = reenrich(session)

    assert (stats.updated, stats.tags_changed, stats.ids_gained, stats.copies_refreshed) == (0, 0, 0, 0)
    assert (stats.decisions_moved, stats.audio_changed) == (0, 0)
    assert (_labels(session), _pairs(session)) == (labels, pairs)


def test_decision_stays_on_old_bytes_another_file_holds(
    session: Session, organized: TrackFile, tmp_path: Path
) -> None:
    """When another file still has the old bytes, its decision stays; the re-tagged one gets a copy."""
    old = organized.content_hash
    assert old
    twin_path = tmp_path / "twin.wav"
    shutil.copy2(organized.source_path, twin_path)
    twin = TrackFile(source_path=twin_path, track=organized.track)
    session.add(twin)
    session.flush()
    reenrich(session)
    assert twin.content_hash == old
    _decide(session, old)
    picard_retag(organized.source_path, "Song (Picard)")

    reenrich(session)

    new = organized.content_hash
    assert _labels(session) == {old: "live", new: "live"}
    assert _pairs(session) == {tuple(sorted((old, OTHER))), tuple(sorted((new, OTHER)))}


def test_new_audio_keeps_decisions_on_old_bytes(
    session: Session, organized: TrackFile, wavs: dict[str, Path]
) -> None:
    """Other audio under the same path is not a re-tag: the decisions stay where they were."""
    old = organized.content_hash
    assert old
    _decide(session, old)
    shutil.copy2(wavs["other"], organized.source_path)

    stats = reenrich(session)

    assert (stats.audio_changed, stats.decisions_moved) == (1, 0)
    assert _labels(session) == {old: "live"}


def test_dry_run_leaves_the_library_copy(session: Session, organized: TrackFile, library: Path) -> None:
    """Under a dry run the library copy keeps its bytes (a rollback cannot undo a file write)."""
    assert organized.library_path
    copy = library / organized.library_path
    before = file_md5(copy)
    picard_retag(organized.source_path, "Song (Picard)")

    stats = reenrich(session, dry_run=True)

    assert stats.copies_refreshed == 1  # counted as "would refresh"
    assert file_md5(copy) == before
    assert organized.recording_mbid == MBID  # read from the source, as a real run would


def test_moved_file_is_tagged_in_the_library(session: Session, organized: TrackFile, library: Path) -> None:
    """A file moved into the library has no source left: its library copy is the one tagged and read."""
    assert organized.library_path
    organized.source_path.unlink()
    copy = library / organized.library_path
    assert organized.tag_path == copy
    picard_retag(copy, "Song (Picard)")

    stats = reenrich(session)

    assert (organized.recording_mbid, stats.ids_gained, stats.copies_refreshed) == (MBID, 1, 0)
    assert stats.source_gone == 1  # shown, so a source Picard moved does not vanish silently


def test_picard_command_file_round_trips_odd_paths(tmp_path: Path) -> None:
    """Picard reads its command file with `shlex`: a path with spaces and quotes comes back whole."""
    odd = tmp_path / "Guns N' Roses" / 'Use Your "Illusion" I' / "01 Right Next Door.mp3"
    folder = UntaggedFolder(odd.parent, [odd])

    line = picard_commands([folder]).splitlines()[0]

    assert shlex.split(line) == ["LOAD", str(odd)]


def test_library_copy_edit_is_not_picked_up(session: Session, organized: TrackFile, library: Path) -> None:
    """The source is the truth: a tag edit in the library copy alone is not read (and is lost on rebuild)."""
    assert organized.library_path
    picard_retag(library / organized.library_path, "edited in the copy")

    assert reenrich(session).tags_changed == 0
    assert organized.recording_mbid is None


def test_untagged_lists_source_paths_by_folder_most_played_first(
    session: Session, organized: TrackFile, tmp_path: Path
) -> None:
    """Untagged files are listed by the folder of their source, most played folder first; ids count."""
    quiet_dir = tmp_path / "src" / "Quiet Album"
    quiet_dir.mkdir()
    quiet = TrackFile(source_path=quiet_dir / "q.wav", track=make_track(session))  # never read: no wav
    found = TrackFile(source_path=quiet_dir / "a.wav", recording_mbid="x", mbid_source=BindMethod.ACOUSTID)
    session.add_all([quiet, found])
    assert organized.track
    twin = make_track(session, title="twin", canon_id=organized.track.id)
    session.add(
        TrackPlay(track=twin, played_at=AT, platform=Source.LASTFM)
    )  # plays on a twin count for its group's folder
    session.flush()

    folders = untagged_folders(session)

    assert [(f.folder, f.files, f.plays) for f in folders] == [
        (organized.source_path.parent, [organized.source_path], 1),
        (quiet_dir, [quiet.source_path], 0),
    ]
    assert picard_commands(folders).splitlines()[1] == f"LOAD '{quiet.source_path}'"


@pytest.fixture()
def cli(session: Session, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Callable[..., str]:
    """Run the CLI on the test session; return its output, failing on a non-zero exit."""
    monkeypatch.setattr("airdrome.terminal.app.upgrade_to_head", lambda: None)
    monkeypatch.setattr("airdrome.terminal.app.Session", lambda *a, **k: session)
    monkeypatch.setattr(settings, "decisions_filepath", tmp_path / "mirror" / "decisions.json")

    def run(*args: str) -> str:
        result = CliRunner().invoke(app, list(args))
        assert result.exit_code == 0, result.output
        return result.output

    return run


def test_enrich_on_rebuilt_db_restores_then_moves(
    cli: Callable[..., str], session: Session, organized: TrackFile
) -> None:
    """On empty decision tables `maint enrich` restores the mirror first, so moving one never wipes it."""
    old = organized.content_hash
    assert old
    mirror = settings.decisions_file
    mirror.parent.mkdir(parents=True)
    mirror.write_text(
        json.dumps({
            "version": 3,
            "labels": [{"content_hash": old, "label": "live", "decided_at": AT.isoformat(), "origin": "mcp"}],
            "pairs": [{"a": '["a",null,null,null]', "b": '["b",null,null,null]', "kind": "different",
                       "decided_at": AT.isoformat(), "origin": "mcp"}],
        })
    )  # fmt: skip
    picard_retag(organized.source_path, "Song (Picard)")
    file_id = organized.id
    session.commit()

    out = cli("maint", "enrich")

    assert "recording ids gained 1" in out
    new = session.scalar(select(TrackFile.content_hash).where(TrackFile.id == file_id))
    assert new and new != old
    doc = json.loads(mirror.read_text())
    assert [lb["content_hash"] for lb in doc["labels"]] == [new]
    assert len(doc["pairs"]) == 1  # the restored decision the enrich did not touch survives


def test_untagged_cli_writes_picard_file(
    cli: Callable[..., str], session: Session, organized: TrackFile, tmp_path: Path
) -> None:
    """`maint untagged --picard F --files G` prints the folders and writes both lists."""
    picard, files = tmp_path / "picard.txt", tmp_path / "files.txt"
    src = organized.source_path

    out = cli("maint", "untagged", "--picard", str(picard), "--files", str(files))

    assert "1 files without a recording id in 1 folders" in out
    assert picard.read_text() == f"LOAD {src}\n"  # no space in the path: shlex leaves it bare
    assert files.read_text() == f"{src}\n"
