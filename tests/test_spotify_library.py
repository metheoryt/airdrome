"""The Spotify account-data export as a source: saved tracks and playlists (airdrome-20).

`tests/data/spotify_export.zip` is a made-up export with the real export's keys: two saved tracks in
`YourLibrary.json`, two playlists in `Playlist1.json` (one with a `localTrack` item), and a
`StreamingHistory_music_0.json` the importer must ignore.
"""

import io
import json
import zipfile
from pathlib import Path

import pytest
import typer
from sqlalchemy import select

from airdrome.cloud.sources import SourcePlaylist, SourceTrack, current_copies
from airdrome.cloud.spotify import library as spotify
from airdrome.enums import Source
from airdrome.ingest import DataKind
from airdrome.ingest.sources import SpotifyImporter
from airdrome.terminal.app import _resolve_importer


EXPORT = Path(__file__).parent / "data" / "spotify_export.zip"


def _playlists(session) -> dict[str, list[str]]:
    """Every Spotify source playlist's current copy by name, with its tracks' uris in order."""
    rows = current_copies(
        session.scalars(select(SourcePlaylist).where(SourcePlaylist.provider == Source.SPOTIFY))
    )
    return {pl.name: [m.track.source_id for m in sorted(pl.members, key=lambda m: m.position)] for pl in rows}


def _uri(n: int) -> str:
    """The fixture's n-th track uri."""
    return f"spotify:track:{n:022d}"


def test_export_imports_liked_songs_and_every_playlist(session):
    """1 liked + 2 playlists; tracks from both files become Spotify source tracks, once each."""
    SpotifyImporter(EXPORT).ingest(session, DataKind.TRACKS | DataKind.PLAYLISTS)

    tracks = {st.source_id: st for st in session.scalars(select(SourceTrack))}
    assert set(tracks) == {_uri(1), _uri(2), _uri(3), _uri(4)}
    assert (tracks[_uri(3)].title, tracks[_uri(3)].artist, tracks[_uri(3)].album) == (
        "Glide",
        "Copper Kites",
        "Wind Tunnel",
    )
    assert tracks[_uri(1)].date_added.date().isoformat() == "2024-04-01"  # from its playlist item
    assert _playlists(session) == {
        "Liked Songs": [_uri(1), _uri(2)],
        "Road Trip": [_uri(1), _uri(3)],
        "Morning": [_uri(2), _uri(4)],
    }
    liked = session.scalars(select(SourcePlaylist).filter_by(source_id=spotify.LIKED_ID)).one()
    assert liked.name == "Liked Songs"
    road = session.scalars(select(SourcePlaylist).filter_by(source_id="road trip")).one()
    assert road.date_modified.date().isoformat() == "2024-05-01"


def test_local_tracks_are_skipped_and_counted():
    """A `localTrack` item names a file, not a Spotify track: skipped, and counted for the summary."""
    export = spotify.load_export(EXPORT)
    assert (export.local_skipped, export.other_skipped) == (1, 0)
    assert len(export.liked) == 2
    assert [p.name for p in export.playlists] == ["Road Trip", "Morning"]


def test_reimport_is_idempotent(session):
    """The same export twice creates nothing new."""
    SpotifyImporter(EXPORT).ingest(session, DataKind.TRACKS | DataKind.PLAYLISTS)
    assert spotify.import_tracks(session, spotify.load_export(EXPORT)) == 0
    again = spotify.import_playlists(session, spotify.load_export(EXPORT))
    assert (again.created, again.copies) == (0, 0)
    assert len(session.scalars(select(SourcePlaylist)).all()) == 3


def _zip(tmp_path: Path, name: str, playlists: list[dict]) -> Path:
    """A one-file export holding `playlists`."""
    path = tmp_path / name
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("Spotify Account Data/Playlist1.json", json.dumps({"playlists": playlists}))
    return path


def _pl(name: str, modified: str, uris: list[int]) -> dict:
    """A playlist entry of `uris` (fixture numbers), each a track titled after its number."""
    items = [
        {
            "track": {"trackName": f"T{n}", "artistName": "A", "albumName": "B", "trackUri": _uri(n)},
            "addedDate": "2024-01-01",
        }
        for n in uris
    ]
    return {"name": name, "lastModifiedDate": modified, "collaborators": [], "items": items}


def _ingest(session, path: Path) -> None:
    """Import the export at `path` and drop the session's cached rows."""
    SpotifyImporter(path).ingest(session, DataKind.TRACKS | DataKind.PLAYLISTS)
    session.flush()
    session.expire_all()


def test_a_newer_export_adds_a_copy(session, tmp_path):
    """The export is the playlist's whole state: its copy is the current one, the older kept beside it."""
    _ingest(session, _zip(tmp_path, "old.zip", [_pl("Mix", "2024-01-01", [1, 2, 3])]))
    _ingest(session, _zip(tmp_path, "new.zip", [_pl("Mix", "2024-02-01", [3, 1])]))

    assert _playlists(session) == {"Mix": [_uri(3), _uri(1)]}
    copies = session.scalars(select(SourcePlaylist).order_by(SourcePlaylist.id))
    assert [len(pl.members) for pl in copies] == [3, 2]


def test_an_older_export_does_not_roll_a_playlist_back(session, tmp_path):
    """Imported after a newer one, an older export adds its copy; the newer one stays current."""
    _ingest(session, _zip(tmp_path, "new.zip", [_pl("Mix", "2024-02-01", [3, 1])]))
    _ingest(session, _zip(tmp_path, "old.zip", [_pl("Mix", "2024-01-01", [1, 2, 3])]))

    assert _playlists(session) == {"Mix": [_uri(3), _uri(1)]}


def test_same_name_playlists_are_one_row(session, tmp_path):
    """Two playlists named "Mix" and " mix" are one copy: the newest leads, the other's tracks follow once."""
    _ingest(
        session,
        _zip(tmp_path, "e.zip", [_pl("Mix", "2024-01-01", [1, 2]), _pl(" mix", "2024-03-01", [2, 3])]),
    )

    assert _playlists(session) == {" mix": [_uri(2), _uri(3), _uri(1)]}


def test_detect_keys_on_the_library_files(tmp_path):
    """The zip, its unpacked folder, or a folder holding only a Playlist file are a Spotify export."""
    assert SpotifyImporter.detect(EXPORT)
    folder = tmp_path / "unpacked"
    with zipfile.ZipFile(EXPORT) as z:
        z.extractall(folder)
    assert SpotifyImporter.detect(folder)
    (folder / "Spotify Account Data" / "YourLibrary.json").unlink()
    assert SpotifyImporter.detect(folder)  # Playlist1.json alone


def test_as_spotify_on_a_streaming_history_fails_detection(tmp_path):
    """`--as spotify` on a streaming-history export is refused before anything is written."""
    history = tmp_path / "history.zip"
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("StreamingHistory_music_0.json", json.dumps([{"trackName": "x", "msPlayed": 1}]))
    history.write_bytes(buf.getvalue())

    assert not SpotifyImporter.detect(history)
    with pytest.raises(typer.Exit):
        _resolve_importer(history, "spotify")
    assert _resolve_importer(EXPORT, "spotify") is SpotifyImporter
