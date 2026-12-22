"""`--dry-run`/`-n` writes nothing, on every write command, run through the real CLI callback.

Each case runs the command twice on the same seed: with `-n` the DB (and the dedup mirror) must be
unchanged, and without it the same command must change it — so a case cannot pass because the
command had nothing to do. The callback's session is the test's savepoint session, so a commit the
command makes on its own would survive the dry run here exactly as it would in production.
"""

import json
import socket
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from pathlib import Path

import pytest
from pydantic import SecretStr
from sqlalchemy import Engine, create_engine, func, select
from sqlalchemy.orm import Session
from typer.testing import CliRunner

from airdrome.cloud.acoustid import IdentifyStats
from airdrome.cloud.apple.xml_library import do_import_playlists, do_import_tracks
from airdrome.conf import settings
from airdrome.enums import Source
from airdrome.library.unify import unify_source_tracks
from airdrome.models import (
    PairDecision,
    Playlist,
    PlaylistLink,
    PlaylistMirror,
    PlaylistTrack,
    Track,
    TrackFile,
)
from airdrome.navidrome import models as nv_models
from airdrome.navidrome.models import NavidromeBase, Playlist as NVPlaylist, PlaylistTracks
from airdrome.playlists.mirrors import add_mirrors
from airdrome.terminal.app import app
from tests.factories import make_track
from tests.subsonic_fake import PASSWORD, ROOT, FakeSubsonic, NavidromeStore
from tests.test_apple_ingest import _playlist_data, _track_data
from tests.test_navidrome_sync import LIB_PATH, _seed_navidrome


runner = CliRunner()


@pytest.fixture()
def cli(session: Session, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Callable[..., str]:
    """Run the CLI on the test session; return its output, failing on a non-zero exit."""
    monkeypatch.setattr("airdrome.terminal.app.upgrade_to_head", lambda: None)
    monkeypatch.setattr("airdrome.terminal.app.Session", lambda *a, **k: session)
    monkeypatch.setattr(settings, "decisions_filepath", tmp_path / "mirror" / "decisions.json")

    def run(*args: str) -> str:
        result = runner.invoke(app, list(args))
        assert result.exit_code == 0, result.output
        return result.output

    return run


def _count(session: Session, model: type) -> int:
    """Rows of `model` as the DB holds them now."""
    return session.scalar(select(func.count()).select_from(model))


def _assert_dry_then_real(
    cli: Callable[..., str], session: Session, args: list[str], probe: Callable[[], object]
):
    """`args -n` leaves `probe()` and the mirror as they were; `args` alone changes `probe()`."""
    # Release the seed into the outer test transaction: the dry run's rollback would undo it otherwise.
    session.commit()
    before = probe()
    out = cli(*args, "-n")
    assert "nothing was committed" in out
    assert probe() == before
    assert not settings.decisions_file.exists()

    cli(*args)
    assert probe() != before


def test_import_dry_run(cli, session, tmp_path, make_wav) -> None:
    """`import <folder> -n` stores no file."""
    folder = tmp_path / "music"
    folder.mkdir()
    make_wav(folder / "a.wav", seed=1, seconds=3)

    _assert_dry_then_real(cli, session, ["import", str(folder)], lambda: _count(session, TrackFile))


def test_land_dry_run(cli, session) -> None:
    """`land -n` creates no canonical track from an imported source track."""
    data = _track_data(name="Dry Song")
    do_import_tracks(session, {str(data["Track ID"]): data})
    session.flush()

    _assert_dry_then_real(cli, session, ["land"], lambda: _count(session, Track))


@pytest.fixture()
def nv_engine(tmp_path: Path) -> Iterator[Engine]:
    """A Navidrome file of the owner's, with the media file of `LIB_PATH` and no playlist."""
    engine = create_engine(f"sqlite:///{tmp_path / 'navidrome.db'}")
    NavidromeBase.metadata.create_all(engine)
    with Session(engine) as nvs:
        _seed_navidrome(nvs, username="owner")
        nvs.commit()
    yield engine
    engine.dispose()


@pytest.fixture()
def fake_player(nv_engine: Engine, monkeypatch: pytest.MonkeyPatch) -> Iterator[FakeSubsonic]:
    """A running player over that file, configured as the live one: through its API."""
    with FakeSubsonic(NavidromeStore(nv_engine)).serve() as fake:
        monkeypatch.setattr(settings, "navidrome_playlists", "subsonic")
        monkeypatch.setattr(settings, "navidrome_url", fake.url)
        monkeypatch.setattr(settings, "navidrome_user", "owner")
        monkeypatch.setattr(settings, "navidrome_password", SecretStr(PASSWORD))
        monkeypatch.setattr(settings, "navidrome_music_root", ROOT)
        yield fake


def _nv_names(engine: Engine) -> list[str]:
    """The names of the player's playlists."""
    with Session(engine) as nvs:
        return list(nvs.scalars(select(NVPlaylist.name).order_by(NVPlaylist.name)))


def _landed_apple_playlist(session: Session, name: str = "Chill") -> Track:
    """An imported and landed Apple XML playlist `name` holding one track, whose file the player has."""
    data = _track_data(name="Listed")
    tracks = {str(data["Track ID"]): data}
    do_import_tracks(session, tracks)
    do_import_playlists(session, [_playlist_data(name=name, track_ids=[data["Track ID"]])], tracks)
    unify_source_tracks(session)
    session.flush()
    track = session.scalars(select(Track)).one()
    session.add(
        TrackFile(source_path=Path("/src/song.mp3"), library_path=LIB_PATH, is_main=True, track=track)
    )
    session.flush()
    return track


# Every command that builds playlists: what is mirrored before it, and the player's names after it.
BUILDS = {
    "import": (["playlists", "import", "apple", "Chill"], False, ["Chill"]),
    "mirror": (["playlists", "mirror", "apple", "Chill"], False, ["🛬 Chill"]),
    "sync service": (["sync", "apple"], True, ["🛬 Chill"]),
    "sync all": (["sync", "all"], True, ["🛬 Chill"]),
}


@pytest.mark.parametrize("name", BUILDS)
def test_building_commands_dry_run(cli, session, nv_engine, fake_player, name) -> None:
    """`-n` calls no write of the player and stores nothing (a mirror never built yet included); without it
    the player has the playlist, and airdrome its copy."""
    args, mirrored, after = BUILDS[name]
    _landed_apple_playlist(session)
    if mirrored:
        add_mirrors(session, "apple", ["Chill"])

    def probe() -> tuple:
        """The player's playlists and every row a build writes."""
        ids = list(session.scalars(select(PlaylistMirror.player_id)))
        return _nv_names(nv_engine), ids, _count(session, Playlist), _count(session, PlaylistTrack)

    session.commit()
    before = probe()
    out = cli(*args, "-n")
    assert "nothing was committed" in out
    assert after[0] in out
    assert fake_player.writes == []
    assert probe() == before

    cli(*args)
    names, _, hubs, tracks = probe()
    assert (names, hubs, tracks) == (after, 1, 1)


def test_playlists_unmirror_dry_run(cli, session) -> None:
    """`playlists unmirror apple Chill -n` keeps the mirror."""
    _landed_apple_playlist(session)
    add_mirrors(session, "apple", ["Chill"])
    _assert_dry_then_real(
        cli, session, ["playlists", "unmirror", "apple", "Chill"], lambda: _count(session, PlaylistMirror)
    )


@pytest.mark.parametrize("command", ["import", "mirror"])
def test_playlists_unknown_name_writes_nothing(cli, session, nv_engine, fake_player, command) -> None:
    """An unknown name fails the whole command, exit 1, before anything is written."""
    _landed_apple_playlist(session)
    session.commit()
    result = runner.invoke(app, ["playlists", command, "apple", "Chill", "Nope"])
    assert result.exit_code == 1
    assert "Nope" in result.output
    assert (_count(session, PlaylistMirror), fake_player.writes) == (0, [])


def test_an_import_into_a_taken_name_exits_1(cli, session, nv_engine, fake_player) -> None:
    """The second import of a name is refused with the reason, and the player keeps its one playlist."""
    _landed_apple_playlist(session)
    session.commit()
    cli("playlists", "import", "apple", "Chill")
    result = runner.invoke(app, ["playlists", "import", "apple", "Chill"])
    assert result.exit_code == 1
    assert "already has a playlist named 'Chill'" in " ".join(result.output.split())
    assert _nv_names(nv_engine) == ["Chill"]


def test_a_mirror_stays_when_the_player_is_unreachable(cli, session, monkeypatch) -> None:
    """Nothing is half done: exit 1 with the reason, and the mirror picked in that call is not stored."""
    _landed_apple_playlist(session)
    session.commit()
    for key, value in {
        "navidrome_playlists": "subsonic",
        "navidrome_url": "http://127.0.0.1:1",
        "navidrome_user": "owner",
        "navidrome_password": SecretStr(PASSWORD),
    }.items():
        monkeypatch.setattr(settings, key, value)
    result = runner.invoke(app, ["playlists", "mirror", "apple", "Chill"])
    assert result.exit_code == 1
    assert "cannot reach" in result.output and PASSWORD not in result.output
    assert _count(session, PlaylistMirror) == 0


def test_playlists_list_shows_mirrors(cli, session) -> None:
    """`playlists list` names each source playlist with its service, size and whether it is mirrored."""
    _landed_apple_playlist(session)
    add_mirrors(session, "apple", ["Chill"])
    session.commit()
    out = cli("playlists", "list")
    assert "Chill" in out
    assert "yes" in out
    assert "1 source playlist(s), 1 mirrored" in out


def test_dedup_import_stores_mirrors(cli, session, tmp_path) -> None:
    """A v3 file's `follows` come in as mirrors; an old file's seen sets are ignored (#95)."""
    src = tmp_path / "decisions.json"
    follow = {
        "service": "spotify",
        "playlist": "Inbox",
        "mode": "mirror",
        "decided_at": "2026-01-01T00:00:00+00:00",
        "origin": "cli",
    }
    seen = {"service": "spotify", "playlist": "inbox", "tracks": [["spotify", "spotify:track:1"]]}
    src.write_text(json.dumps({"version": 3, "follows": [follow], "seen": [seen]}))
    session.commit()

    cli("dedup-import", str(src))

    [mirror] = session.scalars(select(PlaylistMirror)).all()
    assert (mirror.service, mirror.name, mirror.player_id) == ("spotify", "Inbox", None)


def test_dedup_import_dry_run(cli, session, tmp_path) -> None:
    """`dedup-import FILE -n` stores no decision and writes no mirror."""
    src = tmp_path / "decisions.json"
    pair = {
        "a": ["one", "x", None, None],
        "b": ["two", "x", None, None],
        "kind": "same",
        "decided_at": "2026-01-01T00:00:00+00:00",
        "origin": "mcp",
    }
    src.write_text(json.dumps({"version": 2, "pairs": [pair], "canons": []}))

    _assert_dry_then_real(cli, session, ["dedup-import", str(src)], lambda: _count(session, PairDecision))


def test_renormalize_dry_run(cli, session) -> None:
    """`maint renormalize -n` leaves a stale `_norm` field stale."""
    track = make_track(session, title="Café")
    track.title_norm = "stale"
    session.flush()
    track_id = track.id  # the CLI closes the session, which detaches `track`

    def probe() -> str:
        return session.scalar(select(Track.title_norm).where(Track.id == track_id))

    _assert_dry_then_real(cli, session, ["maint", "renormalize"], probe)


def test_enrich_dry_run(cli, session, tmp_path, make_wav) -> None:
    """`maint enrich -n` stores no content hash."""
    tf = TrackFile(source_path=make_wav(tmp_path / "a.wav", seed=2, seconds=3), track=make_track(session))
    session.add(tf)
    session.flush()
    file_id = tf.id

    def probe() -> str | None:
        return session.scalar(select(TrackFile.content_hash).where(TrackFile.id == file_id))

    _assert_dry_then_real(cli, session, ["maint", "enrich"], probe)


def test_acoustid_dry_run(cli, session, monkeypatch) -> None:
    """`maint acoustid -n` keeps no recording id the lookup stored (the network call is stubbed)."""
    track_id = make_track(session, title="Looked up").id
    monkeypatch.setattr(settings, "acoustid_client_key", SecretStr("k"))

    def identify(s: Session, key: SecretStr, limit: int | None = None) -> IdentifyStats:
        s.get(Track, track_id).title = "renamed by the lookup"
        return IdentifyStats()

    monkeypatch.setattr("airdrome.terminal.maint.identify", identify)

    def probe() -> str:
        return session.scalar(select(Track.title).where(Track.id == track_id))

    _assert_dry_then_real(cli, session, ["maint", "acoustid"], probe)


def test_sync_navidrome_dry_run_leaves_navidrome_alone(cli, session, tmp_path, monkeypatch) -> None:
    """`sync navidrome -n` creates no playlist in Navidrome's own DB (outside the Airdrome session)."""
    db = tmp_path / "navidrome.db"
    engine = create_engine(f"sqlite:///{db}")
    NavidromeBase.metadata.create_all(engine)
    with Session(engine) as nvs:
        _seed_navidrome(nvs, username="owner")
        nvs.commit()
    monkeypatch.setattr(settings, "navidrome_db_dsn", f"sqlite:///{db}")
    monkeypatch.setattr(settings, "navidrome_user", "owner")
    monkeypatch.setattr(nv_models, "_engine", None)
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:  # a port nothing listens on
        probe.bind(("127.0.0.1", 0))
        monkeypatch.setattr(settings, "navidrome_port", probe.getsockname()[1])

    track = make_track(session, title="Song")
    session.add(
        TrackFile(source_path=tmp_path / "song.mp3", library_path=LIB_PATH, is_main=True, track=track)
    )
    playlist = Playlist(name="Mix")
    session.add(playlist)
    session.flush()
    session.add(PlaylistTrack(playlist_id=playlist.id, track_id=track.id, position=1))
    session.flush()

    def probe_nv() -> int:
        with Session(engine) as nvs:
            return nvs.scalar(select(func.count()).select_from(NVPlaylist))

    try:
        _assert_dry_then_real(cli, session, ["sync", "navidrome", "-y"], probe_nv)
    finally:
        if nv_models._engine is not None:
            nv_models._engine.dispose()
        engine.dispose()


def test_sync_navidrome_dry_run_pulls_and_deletes_nothing(cli, session, tmp_path, monkeypatch) -> None:
    """`sync navidrome -n` with two same-name NV playlists and a deleted one: no NV or hub row goes."""
    db = tmp_path / "navidrome.db"
    engine = create_engine(f"sqlite:///{db}")
    NavidromeBase.metadata.create_all(engine)
    with Session(engine) as nvs:
        user = _seed_navidrome(nvs, username="owner")
        nvs.add_all(
            [
                NVPlaylist(id="p1", name="Untitled", owner_id=user.id),
                NVPlaylist(id="p2", name="untitled", owner_id=user.id),
                PlaylistTracks(id=1, playlist_id="p2", media_file_id="mf1"),
            ]
        )
        nvs.commit()
    monkeypatch.setattr(settings, "navidrome_db_dsn", f"sqlite:///{db}")
    monkeypatch.setattr(settings, "navidrome_user", "owner")
    monkeypatch.setattr(nv_models, "_engine", None)
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:  # a port nothing listens on
        probe.bind(("127.0.0.1", 0))
        monkeypatch.setattr(settings, "navidrome_port", probe.getsockname()[1])
    track = make_track(session, title="Song")  # NV's mf1, so its playlist's track resolves
    session.add(
        TrackFile(source_path=tmp_path / "song.mp3", library_path=LIB_PATH, is_main=True, track=track)
    )
    gone = Playlist(name="Gone")
    session.add(gone)
    session.flush()
    session.add(
        PlaylistLink(
            playlist_id=gone.id,
            remote=Source.NAVIDROME,
            external_id="missing",
            synced_track_ids=[],
            synced_at=datetime.now(UTC),
        )
    )
    session.flush()

    def probe_all() -> tuple[int, int, int]:
        with Session(engine) as nvs:
            nv_counts = (
                nvs.scalar(select(func.count()).select_from(NVPlaylist)),
                nvs.scalar(select(func.count()).select_from(PlaylistTracks)),
            )
        return (*nv_counts, _count(session, Playlist))

    try:
        _assert_dry_then_real(cli, session, ["sync", "navidrome", "-y"], probe_all)
        assert probe_all() == (2, 1, 2)  # both NV playlists stay and are pulled; "Gone" is deleted
    finally:
        if nv_models._engine is not None:
            nv_models._engine.dispose()
        engine.dispose()


def test_sync_navidrome_through_subsonic_dry_run_calls_no_write(cli, session, tmp_path, monkeypatch) -> None:
    """`NAVIDROME_PLAYLISTS=subsonic`: `sync navidrome -n` reaches a running player and writes nothing.

    The fake player listens on `NAVIDROME_PORT`, so the stopped-server guard of the SQLite path would
    refuse; the Subsonic path must not ask for it. Without `-n` the same run creates the playlist.
    """
    db = tmp_path / "navidrome.db"
    engine = create_engine(f"sqlite:///{db}")
    NavidromeBase.metadata.create_all(engine)
    with Session(engine) as nvs:
        _seed_navidrome(nvs, username="owner")
        nvs.commit()
    track = make_track(session, title="Song")
    session.add(
        TrackFile(source_path=tmp_path / "song.mp3", library_path=LIB_PATH, is_main=True, track=track)
    )
    playlist = Playlist(name="Mix")
    session.add(playlist)
    session.flush()
    session.add(PlaylistTrack(playlist_id=playlist.id, track_id=track.id, position=1))
    session.flush()

    def probe_nv() -> list[str]:
        with Session(engine) as nvs:
            return list(nvs.scalars(select(NVPlaylist.name)))

    try:
        with FakeSubsonic(NavidromeStore(engine)).serve() as fake:
            monkeypatch.setattr(settings, "navidrome_playlists", "subsonic")
            monkeypatch.setattr(settings, "navidrome_url", fake.url)
            monkeypatch.setattr(settings, "navidrome_user", "owner")
            monkeypatch.setattr(settings, "navidrome_password", SecretStr(PASSWORD))
            monkeypatch.setattr(settings, "navidrome_music_root", ROOT)
            monkeypatch.setattr(settings, "navidrome_port", int(fake.url.rsplit(":", 1)[1]))
            monkeypatch.setattr(settings, "navidrome_db_dsn", None)  # the API path never opens the file

            session.commit()
            cli("sync", "navidrome", "-n")
            assert fake.writes == []
            assert probe_nv() == []
            cli("sync", "navidrome")
            assert probe_nv() == ["Mix"]
    finally:
        engine.dispose()


def test_land_merge_playlists_flag_is_gone(cli) -> None:
    """A playlist is its name, so `land -m` (merge same-name playlists) is an unknown option."""
    result = runner.invoke(app, ["land", "-m"])
    assert result.exit_code == 2
    assert "No such option" in result.output


def test_dedup_dry_run(cli, session) -> None:
    """`dedup -n` links no twin."""
    make_track(session, title="Twice", artist="Same", duration=200)
    make_track(session, title="Twice", artist="Same", album="Other", duration=200)
    session.flush()

    def probe() -> int:
        return session.scalar(select(func.count()).select_from(Track).where(Track.canon_id.is_not(None)))

    _assert_dry_then_real(cli, session, ["dedup"], probe)


def test_gaps_playlist_dry_run(cli, session, tmp_path, monkeypatch, nv_engine, fake_player) -> None:
    """`gaps playlist -n` makes no playlist; the canned MusicBrainz is kept under tmp_path (#56)."""
    from airdrome.cloud.musicbrainz.api import MusicBrainz
    from tests.test_gaps import ALBUM, G_ALBUM, REC1, fetch

    monkeypatch.setattr(settings, "musicbrainz_cache_dir", tmp_path / "mb")
    monkeypatch.setattr(
        "airdrome.terminal.gaps._client",
        lambda refresh=False: MusicBrainz(tmp_path / "mb", fetch=fetch, sleep=lambda _s: None),
    )
    t = make_track(session, "Song 11")
    session.add(
        TrackFile(
            source_path=Path("/m/1.mp3"),
            library_path=LIB_PATH,
            is_main=True,
            track=t,
            recording_mbid=REC1,
            release_mbid=ALBUM,
            release_group_mbid=G_ALBUM,
        )
    )
    session.flush()

    _assert_dry_then_real(cli, session, ["gaps", "playlist", ALBUM], lambda: _nv_names(nv_engine))
    assert _nv_names(nv_engine) == ["Meteora"]
    out = cli("gaps", "release")
    assert "Meteora" not in out and "1 with one track owned hidden" in out  # one of three owned (#63)
    out = cli("gaps", "release", "--one-track")
    assert "Meteora" in out and "2 tracks missing" in out
