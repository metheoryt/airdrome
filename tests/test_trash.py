"""The "remove" mark (#126): the 🛫 Trash inbox, the quarantine, undo and purge.

docs/model.md *Removal*, *Quarantine* are the spec. The player is a fake Navidrome over the test's file; the
library is a real folder under `tmp_path`, so every move is a real one. A crash is a step raising.
"""

import os
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest
from pydantic import SecretStr
from sqlalchemy import select, text, update
from sqlalchemy.orm import Session
from typer.testing import CliRunner

from airdrome.cloud.apple.xml_library import do_import_playlists, do_import_tracks
from airdrome.cloud.sources import SourceTrack
from airdrome.conf import settings
from airdrome.enums import DecisionOrigin, Source, Verdict
from airdrome.library import QUARANTINE_SUBDIR
from airdrome.library.edits import EditError, choose_main_file
from airdrome.library.enrich import reenrich
from airdrome.library.organize import organize_library
from airdrome.library.removal import RemovalError, purge, remove, removed_groups, settle, undo
from airdrome.library.unify import do_unify
from airdrome.library.untagged import untagged_folders
from airdrome.models import Playlist, Removal, Track, TrackFile, TrackPlay
from airdrome.normalize.dedup.auto import auto_deduplicate
from airdrome.normalize.dedup.persistence import recompute_main_files
from airdrome.playlists import inbox
from airdrome.playlists.inbox import TRASH, InboxRun, run_trash
from airdrome.subsonic.adapter import SubsonicAdapter
from airdrome.subsonic.client import SubsonicClient, SubsonicError
from airdrome.terminal.app import app
from airdrome.wanted.gaps import release_gaps
from airdrome.wanted.lists import wanted_library, wanted_scrobbled
from airdrome.wanted.verdicts import set_track_verdict
from tests.factories import make_track, wipe_all_but_decisions
from tests.subsonic_fake import PASSWORD, ROOT, FakeSubsonic, NavidromeStore
from tests.test_apple_ingest import _playlist_data, _track_data
from tests.test_gaps import ALBUM, G_ALBUM, G_SINGLE, REC1, REC2, SINGLE, _file as tagged, _online, _row
from tests.test_import_classify import (  # noqa: F401 (fixtures)
    bank,
    lib_dir,
    loose,
    loose_root,
    prints,
    seed_library,
)
from tests.test_playlist_names import _copies, _nv_playlist, _nv_state, _track
from tests.test_wanted_lists import _source


HELD = Path(QUARANTINE_SUBDIR)


@pytest.fixture()
def lib(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """An empty library folder with its `Library/` tree."""
    root = tmp_path / "lib"
    (root / "Library").mkdir(parents=True)
    monkeypatch.setattr(settings, "library_dir", root)
    return root


@pytest.fixture()
def song(session: Session, nv: Session, lib: Path) -> Callable[[str], Track]:
    """Factory: a placed track the player indexes as `mf-<title>`, its file holding the title's bytes."""

    def _song(title: str) -> Track:
        track = _track(session, nv, title)
        path = lib / track.files[0].library_path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(title.encode())
        return track

    return _song


@pytest.fixture()
def api(nv: Session, monkeypatch: pytest.MonkeyPatch) -> Iterator[FakeSubsonic]:
    """The fake player, set up as the live one for a command."""
    with FakeSubsonic(NavidromeStore(nv.get_bind())).serve() as fake:
        for key, value in {
            "navidrome_url": fake.url,
            "navidrome_user": "owner",
            "navidrome_password": SecretStr(PASSWORD),
            "navidrome_music_root": ROOT,
        }.items():
            monkeypatch.setattr(settings, key, value)
        yield fake


@pytest.fixture()
def run(session: Session, api: FakeSubsonic) -> Callable[..., InboxRun]:
    """One pass over the inbox, through the real adapter."""

    def _run(**kw: bool) -> InboxRun:
        client = SubsonicClient(api.url, "owner", SecretStr(PASSWORD))
        with SubsonicAdapter(session, client, ROOT, dry_run=kw.get("dry_run", False)) as adapter:
            return run_trash(session, adapter, **kw)

    return _run


@pytest.fixture()
def cli(session: Session, monkeypatch: pytest.MonkeyPatch) -> Callable[..., tuple[int, str]]:
    """Run a command on the test session; its exit code and output on one line.

    The command closes the session, so an object read before it is detached after: compare ids.
    """
    monkeypatch.setattr("airdrome.terminal.app.upgrade_to_head", lambda: None)
    monkeypatch.setattr("airdrome.terminal.app.Session", lambda *a, **k: session)

    def _cli(*args: str, stdin: str | None = None) -> tuple[int, str]:
        session.commit()
        result = CliRunner().invoke(app, list(args), input=stdin)
        if result.exception is not None and not isinstance(result.exception, SystemExit):
            raise result.exception
        return result.exit_code, " ".join(result.output.split())

    return _cli


def _on_disk(lib: Path) -> set[str]:
    """Every file under the library folder, relative."""
    return {p.relative_to(lib).as_posix() for p in lib.rglob("*") if p.is_file()}


def _removed(session: Session, *tracks: Track) -> None:
    """The owner removes these tracks, and the files move."""
    remove(session, tracks, DecisionOrigin.PLAYER)
    settle(session)


def _file(track: Track) -> TrackFile:
    """The track's one file."""
    [f] = track.files
    return f


# ── the pass ──────────────────────────────────────────────────────────────────────


def test_a_marked_track_leaves_the_library_and_the_inbox(session, nv, lib, song, run):
    """The file goes to the quarantine under its old path, the inbox is emptied, the rest is untouched."""
    a, b = song("A"), song("B")
    session.add(TrackPlay(track_id=a.id, played_at="2020-01-01T00:00:00+00:00", platform=Source.LASTFM))
    _nv_playlist(nv, "in", TRASH, ["A"])
    _nv_playlist(nv, "mix", "Mix", ["B", "A"])

    result = run()

    assert [t.id for t in result.marked] == [a.id]
    assert _on_disk(lib) == {
        f"{QUARANTINE_SUBDIR}/Library/Artist/Album/A.mp3",
        "Library/Artist/Album/B.mp3",
    }
    assert _nv_state(nv) == {TRASH: [], "Mix": ["mf-B", "mf-A"]}
    assert _copies(session)["in"] == (TRASH, [])
    assert (_file(a).removed, _file(a).is_main) == (True, False)
    assert (_file(b).removed, _file(b).is_main) == (False, True)
    assert session.scalars(select(TrackPlay.track_id)).all() == [a.id]


def test_the_whole_group_goes(session, nv, lib, song, run):
    """A mark on the main takes the twin's copy too, and each member is on record as removed."""
    a, twin = song("A"), make_track(session, title="A", album="Other")
    twin.canon = a
    copy = lib / "Copies/A.mp3"
    copy.parent.mkdir()
    copy.write_bytes(b"copy")
    session.add(TrackFile(source_path=Path("/src/copy.mp3"), library_path=Path("Copies/A.mp3"), track=twin))
    session.flush()
    _nv_playlist(nv, "in", TRASH, ["A"])

    run()

    assert _on_disk(lib) == {
        f"{QUARANTINE_SUBDIR}/Library/Artist/Album/A.mp3",
        f"{QUARANTINE_SUBDIR}/Copies/A.mp3",
    }
    assert len(session.scalars(select(Removal)).all()) == 2


def test_an_entry_added_meanwhile_stays(session, nv, lib, song, run, monkeypatch):
    """Songs put in after the read, before or after the marked ones, are left for the next pass."""
    for title in "ABC":
        song(title)
    _nv_playlist(nv, "in", TRASH, ["A", "B", "A"])
    real = inbox.remove

    def slow(*args: object) -> None:
        """The owner changes the list while the removals are recorded."""
        real(*args)
        store = NavidromeStore(nv.get_bind())
        pl = store.get("in")
        pl.songs = ["mf-C", *pl.songs, "mf-C"]
        store.put(pl)

    monkeypatch.setattr(inbox, "remove", slow)
    run()

    assert _nv_state(nv)[TRASH] == ["mf-C", "mf-C"]
    assert "Library/Artist/Album/C.mp3" in _on_disk(lib)


def test_a_song_airdrome_does_not_know_stays_and_is_named(session, nv, lib, song, run):
    song("A")
    song("Stranger")
    session.delete(session.scalars(select(Track).where(Track.title == "Stranger")).one())
    session.flush()
    _nv_playlist(nv, "in", TRASH, ["Stranger", "A"])

    result = run()

    assert result.unknown == ["Artist — Stranger"]
    assert _nv_state(nv)[TRASH] == ["mf-Stranger"]
    assert "Library/Artist/Album/Stranger.mp3" in _on_disk(lib)


def test_a_read_only_inbox_removes_nothing(session, nv, lib, song, run):
    """A smart playlist of that name is not a list of marks."""
    song("A")
    _nv_playlist(nv, "in", TRASH, ["A"], rules='{"all": []}')

    result = run()

    assert result.read_only and not result.marked
    assert _on_disk(lib) == {"Library/Artist/Album/A.mp3"}


def test_a_dry_run_lists_each_file_and_changes_nothing(session, nv, lib, song, cli, api):
    song("A")
    _nv_playlist(nv, "in", TRASH, ["A"])

    code, out = cli("trash", "run", "-n")

    assert code == 0
    assert "Library/Artist/Album/A.mp3" in out and QUARANTINE_SUBDIR in out
    assert api.writes == []
    assert _on_disk(lib) == {"Library/Artist/Album/A.mp3"}
    assert session.scalars(select(Removal)).all() == []


def test_only_the_owners_command_makes_the_inbox(session, nv, lib, song, cli, api):
    """`sync` never makes it, so nothing is acted on before `trash run`; a dry run does not either."""
    song("A")
    assert cli("sync", "navidrome")[0] == 0
    assert cli("trash", "run", "-n")[0] == 0
    assert _nv_state(nv) == {}
    assert cli("trash", "run")[0] == 0
    assert cli("trash", "run")[0] == 0
    assert _nv_state(nv) == {TRASH: []}
    assert session.scalars(select(Playlist.name)).all() == [TRASH]


@pytest.mark.parametrize("command", [("sync", "navidrome"), ("sync", "all")])
def test_sync_acts_on_the_inbox(session, nv, lib, song, cli, api, monkeypatch, command):
    monkeypatch.setattr(settings, "listenbrainz_user", None)
    song("A")
    _nv_playlist(nv, "in", TRASH, ["A"])

    assert cli(*command, "-n")[0] == 0
    assert _on_disk(lib) == {"Library/Artist/Album/A.mp3"}

    assert cli(*command)[0] == 0
    assert _on_disk(lib) == {f"{QUARANTINE_SUBDIR}/Library/Artist/Album/A.mp3"}
    assert _nv_state(nv) == {TRASH: []}


# ── a pass cut short ──────────────────────────────────────────────────────────────


def _dies(*_args: object, **_kw: object) -> None:
    """A step the process never gets through."""
    raise SubsonicError("cut")


def test_cut_after_the_record_the_next_pass_finishes(session, nv, lib, song, run, monkeypatch):
    """The player fails while the inbox is being emptied: the mark is on record, no file moved yet."""
    a = song("A")
    _nv_playlist(nv, "in", TRASH, ["A"])
    with monkeypatch.context() as m:
        m.setattr(SubsonicAdapter, "take_out", _dies)
        with pytest.raises(SubsonicError):
            run()
    session.rollback()
    assert len(session.scalars(select(Removal)).all()) == 1
    assert _on_disk(lib) == {"Library/Artist/Album/A.mp3"}

    run()

    assert _nv_state(nv)[TRASH] == []
    assert _file(a).library_path == HELD / "Library/Artist/Album/A.mp3"


def test_cut_after_the_inbox_the_next_pass_moves_the_file(session, nv, lib, song, run, monkeypatch):
    """Nothing is left in the inbox to say so, and still the file moves."""
    song("A")
    _nv_playlist(nv, "in", TRASH, ["A"])
    with monkeypatch.context() as m:
        m.setattr(inbox, "settle", _dies)
        with pytest.raises(SubsonicError):
            run()
    session.rollback()
    assert (_nv_state(nv)[TRASH], _on_disk(lib)) == ([], {"Library/Artist/Album/A.mp3"})
    assert run(dry_run=True).waiting

    run()

    assert _on_disk(lib) == {f"{QUARANTINE_SUBDIR}/Library/Artist/Album/A.mp3"}


@pytest.mark.parametrize("back", [False, True], ids=["remove", "undo"])
def test_a_move_not_saved_is_found_at_the_other_end(session, lib, song, back):
    """Killed between the rename and the commit: the path is only recorded, both ways."""
    a = song("A")
    old, new = Path("Library/Artist/Album/A.mp3"), HELD / "Library/Artist/Album/A.mp3"
    if back:
        _removed(session, a)
        session.delete(session.scalars(select(Removal)).one())
        old, new = new, old
    else:
        remove(session, [a], DecisionOrigin.PLAYER)
    (lib / new).parent.mkdir(parents=True, exist_ok=True)
    os.rename(lib / old, lib / new)

    settle(session)

    assert _file(a).library_path == new
    assert _on_disk(lib) == {new.as_posix()}


def test_a_song_the_player_still_lists_after_the_move_is_cleared(session, nv, lib, song, run):
    """The player has not rescanned: a second mark on the moved song only leaves the inbox."""
    a = song("A")
    _removed(session, a)
    _nv_playlist(nv, "in", TRASH, ["A"])

    run()

    assert _nv_state(nv)[TRASH] == []
    assert len(session.scalars(select(Removal)).all()) == 1


# ── nothing is lost ───────────────────────────────────────────────────────────────


@pytest.mark.parametrize("back", [False, True], ids=["remove", "undo"])
def test_an_occupied_place_is_never_overwritten(session, lib, song, back):
    """A file already where this one belongs stays, and so does this one."""
    a = song("A")
    if back:
        _removed(session, a)
    target = lib / ("" if back else QUARANTINE_SUBDIR) / "Library/Artist/Album/A.mp3"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(b"other")
    before = _file(a).library_path

    settled = undo(session, removed_groups(session)) if back else None
    if not back:
        remove(session, [a], DecisionOrigin.PLAYER)
        settled = settle(session)

    assert settled.blocked == [before]
    assert target.read_bytes() == b"other"
    assert (lib / before).read_bytes() == b"A"
    assert _file(a).library_path == before


def test_an_unmounted_library_loses_no_path(session, lib, song):
    """With the disk away no file is taken for gone: the paths stay as they were."""
    a = song("A")
    remove(session, [a], DecisionOrigin.PLAYER)
    lib.rename(lib.with_name("away"))

    with pytest.raises(RemovalError, match="mounted"):
        settle(session)
    with pytest.raises(RemovalError, match="mounted"):
        undo(session, removed_groups(session))

    assert _file(a).library_path == Path("Library/Artist/Album/A.mp3")
    assert len(session.scalars(select(Removal)).all()) == 1


# ── undo ──────────────────────────────────────────────────────────────────────────


def test_undo_puts_every_file_back_where_it_was(session, nv, lib, song, run, cli):
    """The same path, main again, no removal left; the empty quarantine folders go."""
    track_id = str(song("A").id)
    _nv_playlist(nv, "in", TRASH, ["A"])
    run()

    code, _ = cli("trash", "undo", track_id, "-n")
    assert code == 0 and session.scalars(select(TrackFile.removed)).all() == [True]
    code, _ = cli("trash", "undo", track_id)

    assert code == 0
    assert _on_disk(lib) == {"Library/Artist/Album/A.mp3"}
    [f] = session.scalars(select(TrackFile)).all()
    assert (f.removed, f.is_main) == (False, True)
    assert session.scalars(select(Removal)).all() == []
    assert not (lib / QUARANTINE_SUBDIR / "Library").exists()


def test_undo_of_a_track_not_removed_is_refused(session, lib, song, cli):
    a, b = song("A"), song("B")
    _removed(session, a)
    ids = (str(a.id), str(b.id))

    code, out = cli("trash", "undo", *ids)

    assert code == 1 and f"not removed: track(s) {ids[1]}" in out
    assert len(session.scalars(select(Removal)).all()) == 1


def test_the_old_path_is_kept_free_for_an_undo(session, lib, song, tmp_path):
    """Another song of the same names is numbered past the path of the one in quarantine."""
    a = make_track(session, title="Song", artist="X", album="Y")
    src = tmp_path / "a.mp3"
    src.write_bytes(b"A")
    session.add(TrackFile(source_path=src, track=a))
    session.flush()
    organize_library(session, settings.library_dir, copy=True)
    place = _file(a).library_path
    _removed(session, a)
    other = make_track(session, title="Song", artist="X", album="Y", album_artist="X")
    src2 = tmp_path / "b.mp3"
    src2.write_bytes(b"B")
    session.add(TrackFile(source_path=src2, track=other))
    session.flush()

    organize_library(session, settings.library_dir, copy=True)
    undo(session, removed_groups(session))

    assert _file(a).library_path == place
    assert (lib / place).read_bytes() == b"A"
    assert _file(other).library_path != place


# ── purge ─────────────────────────────────────────────────────────────────────────


def test_purge_deletes_only_from_the_quarantine_after_a_yes(session, lib, song, cli, tmp_path):
    """A no and a dry run delete nothing; a yes deletes the quarantined file, never the source."""
    a, b = song("A"), song("B")
    source = tmp_path / "source.mp3"
    source.write_bytes(b"A")
    _file(a).source_path = source
    _removed(session, a)
    not_removed = str(b.id)
    held, kept = f"{QUARANTINE_SUBDIR}/Library/Artist/Album/A.mp3", "Library/Artist/Album/B.mp3"

    assert cli("trash", "purge")[0] == 1  # neither a track nor --all
    assert cli("trash", "purge", not_removed, "-y")[0] == 1
    code, out = cli("trash", "purge", "--all", "-n")
    assert code == 0 and held in out
    assert cli("trash", "purge", "--all", stdin="n\n")[0] == 1
    assert _on_disk(lib) == {held, kept}

    assert cli("trash", "purge", "--all", stdin="y\n")[0] == 0

    assert _on_disk(lib) == {kept}
    assert source.read_bytes() == b"A"


def test_a_file_that_could_not_move_is_not_purged(session, lib, song):
    """Purge deletes nothing outside the quarantine, nor the stranger holding the file's place there."""
    a = song("A")
    stranger = lib / QUARANTINE_SUBDIR / "Library/Artist/Album/A.mp3"
    stranger.parent.mkdir(parents=True)
    stranger.write_bytes(b"other")
    remove(session, [a], DecisionOrigin.PLAYER)

    assert purge(session, removed_groups(session)) == 0

    assert (lib / "Library/Artist/Album/A.mp3").read_bytes() == b"A"
    assert stranger.read_bytes() == b"other"


@pytest.mark.parametrize("source_left", [True, False])
def test_undo_after_a_purge(session, lib, song, tmp_path, source_left):
    """The source is placed again by `organize`; with none, the track is one the owner may want again."""
    a = song("A")
    _source(session, a, Source.SPOTIFY)
    if source_left:
        _file(a).source_path = tmp_path / "source.mp3"
        _file(a).source_path.write_bytes(b"A")
    _removed(session, a)
    purge(session, removed_groups(session))
    assert wanted_library(session).total == 0

    undo(session, removed_groups(session))
    session.expire_all()
    organize_library(session, settings.library_dir, copy=True)

    assert len(_on_disk(lib)) == len(a.files) == int(source_left)
    assert wanted_library(session).total == int(not source_left)


def test_undo_reads_where_a_file_is_only_once_nothing_else_moves_it(session, lib, song):
    """A pass of the server moved the file after this command read its row: the file still comes back."""
    session.expire_on_commit = False  # as a command's session
    a = song("A")
    remove(session, [a], DecisionOrigin.PLAYER)
    groups = removed_groups(session)
    assert _file(a).library_path == Path("Library/Artist/Album/A.mp3")
    held = HELD / "Library/Artist/Album/A.mp3"
    (lib / held).parent.mkdir(parents=True)
    os.rename(lib / "Library/Artist/Album/A.mp3", lib / held)
    other = update(TrackFile).values(library_path=held).execution_options(synchronize_session=False)
    session.execute(other)  # not seen by the rows this session holds, as another process's commit is not

    undo(session, groups)

    session.expire_all()
    assert _file(a).library_path == Path("Library/Artist/Album/A.mp3")
    assert _on_disk(lib) == {"Library/Artist/Album/A.mp3"}


def test_organize_and_a_removal_wait_for_each_other(session, lib, song):
    """Both move library files, in two processes: `organize` holds the lock every removal step takes."""
    song("A")
    held = text("select count(*) from pg_locks where locktype = 'advisory' and pid = pg_backend_pid()")
    session.commit()
    before = session.scalar(held)

    organize_library(session, settings.library_dir, copy=True)

    assert session.scalar(held) == before + 1


def test_undo_of_a_file_deleted_without_a_purge_leaves_no_row_of_nothing(session, lib, song):
    """A purge cut before its commit, or a hand: the row names a file that is gone, and so is its source."""
    a = song("A")
    _source(session, a, Source.SPOTIFY)
    _removed(session, a)
    (lib / HELD / "Library/Artist/Album/A.mp3").unlink()

    undo(session, removed_groups(session))
    session.expire_all()
    organize_library(session, settings.library_dir, copy=True)

    assert a.files == []
    assert wanted_library(session).total == 1


# ── nothing brings it back ────────────────────────────────────────────────────────


@pytest.mark.parametrize("purged", [False, True])
def test_the_pipeline_leaves_a_removed_track_out(session, lib, song, tmp_path, purged):
    """`land`, `dedup`, `organize` and `maint enrich` after it, its source still there: no file returns."""
    a = song("A")
    _file(a).source_path = tmp_path / "source.mp3"
    _file(a).source_path.write_bytes(b"A")
    _removed(session, a)
    if purged:
        purge(session, removed_groups(session))
    before = _on_disk(lib)

    do_unify(session)
    auto_deduplicate(session)
    organize_library(session, settings.library_dir, copy=True)
    assert reenrich(session, force=True).seen == 0

    assert _on_disk(lib) == before
    assert (_file(a).removed, _file(a).is_main) == (True, False)
    assert untagged_folders(session) == []


@pytest.mark.parametrize("purged", [False, True])
@pytest.mark.parametrize(
    ("key", "tags"),
    [("one_hi", {}), ("one_lo", {}), ("two_hi", {"title": "Song", "artist": "Artist", "album": "Album"})],
    ids=["same bytes", "re-encoded", "tags only"],
)
def test_an_import_never_brings_it_back(
    session,
    lib_dir,  # noqa: F811
    seed_library,  # noqa: F811
    loose,  # noqa: F811
    loose_root,  # noqa: F811
    cli,
    purged,
    key,
    tags,
):
    """A copy from any folder, better or not, matched by whatever rung, is reported and not imported."""
    (lib_dir / "Library").mkdir(exist_ok=True)
    track, _ = seed_library("one_hi")
    _removed(session, track)
    if purged:
        purge(session, removed_groups(session))
    loose(key, "x.wav", **tags)

    code, out = cli("import", str(loose_root))

    assert code == 0 and "1 removed by you" in out
    assert len(session.scalars(select(TrackFile)).all()) == 1


def test_a_copy_imported_before_the_mark_and_landed_after_stays_out(session, lib, song, tmp_path):
    """It binds to the removed track, or `dedup` groups it there before it is placed: removed with it."""
    a = song("A")
    a.artist = "Artist"
    src = tmp_path / "late.mp3"
    src.write_bytes(b"late")
    session.add(TrackFile(source_path=src, title="A", artist="Artist"))
    session.flush()
    _removed(session, a)

    do_unify(session)
    auto_deduplicate(session)
    organize_library(session, settings.library_dir, copy=True)

    assert [f.removed for f in session.scalars(select(TrackFile))] == [True, True]
    assert _on_disk(lib) == {f"{QUARANTINE_SUBDIR}/Library/Artist/Album/A.mp3"}


def test_a_track_placed_before_dedup_joins_it_to_a_removed_one_stays(session, lib, song):
    """A file in the library leaves it by its own mark only; the removed one stays out."""
    a, b = song("A"), song("B")
    _removed(session, a)
    b.canon = a
    session.flush()

    recompute_main_files(session)
    settle(session)

    assert (_file(a).removed, _file(b).removed, _file(b).is_main) == (True, False, True)
    assert _on_disk(lib) == {f"{QUARANTINE_SUBDIR}/Library/Artist/Album/A.mp3", "Library/Artist/Album/B.mp3"}


def test_a_removal_outlives_a_rebuild_of_everything_computed(session, lib, song):
    """The decision is by the track's key: the same track made again is removed from the start."""
    _removed(session, song("A"))
    wipe_all_but_decisions(session)
    session.expunge_all()
    again = make_track(session, title="A")
    session.add(TrackFile(source_path=Path("/src/A.mp3"), track=again))
    session.flush()

    do_unify(session)

    assert _file(again).removed


# ── nothing offers it again ───────────────────────────────────────────────────────


def test_wanted_lists_never_offer_it(session, lib, song):
    """Neither list, even for a member left with no file by a later regrouping; its plays stay."""
    a = song("A")
    twin = make_track(session, title="A", album="Other")
    twin.canon = a
    session.flush()
    _source(session, twin, Source.SPOTIFY)
    session.add(TrackPlay(track_id=twin.id, played_at="2020-01-01T00:00:00+00:00", platform=Source.LASTFM))
    _removed(session, a)
    twin.canon = None
    session.flush()
    session.expire_all()

    assert wanted_library(session).total == 0
    assert wanted_scrobbled(session).total == 0


def test_a_want_and_a_file_edit_are_refused_until_the_undo(session, lib, song):
    a = song("A")
    _file(a).content_hash = "h"
    _removed(session, a)

    with pytest.raises(EditError, match="trash undo"):
        set_track_verdict(session, a.id, Verdict.WANTED)
    with pytest.raises(EditError, match="trash undo"):
        choose_main_file(session, _file(a).id)


def test_gaps_never_offer_it(session, lib, tmp_path):
    """Its entry is "removed", not missing; a release with nothing else of it is not checked at all."""
    t1, t2 = make_track(session, "Song 11", "Band", "Meteora"), make_track(session, "Song 12", "Band", "Numb")
    tagged(session, t1, 1, REC1, ALBUM, G_ALBUM)
    tagged(session, t2, 2, REC2, SINGLE, G_SINGLE)
    _removed(session, t2)

    report = release_gaps(session, _online(tmp_path), one_track=True)
    [album] = release_gaps(session, _online(tmp_path), release_mbids=[ALBUM]).releases

    assert _row(report, SINGLE) is None
    assert [e.recording_mbid for e in _row(report, ALBUM).entries if e.recording_mbid == REC2] == []
    assert {e.recording_mbid: e.state for e in album.entries}[REC2] == "removed"


def test_a_mirror_leaves_it_out(session, nv, lib, song, run, cli, api):
    """The mirror of a source playlist holding it is rebuilt without it in the same `sync all`."""
    data = [_track_data(name="A"), _track_data(name="B")]
    tracks = {str(d["Track ID"]): d for d in data}
    do_import_tracks(session, tracks)
    do_import_playlists(
        session, [_playlist_data(name="Road", track_ids=[d["Track ID"] for d in data])], tracks
    )
    for st in session.scalars(select(SourceTrack)):
        st.track_id = song(st.title).id
    session.flush()
    assert cli("playlists", "mirror", "apple", "Road")[0] == 0
    assert _nv_state(nv)["🛬 Road"] == ["mf-A", "mf-B"]
    _nv_playlist(nv, "in", TRASH, ["A"])

    assert cli("sync", "all")[0] == 0

    assert _nv_state(nv)["🛬 Road"] == ["mf-B"]
