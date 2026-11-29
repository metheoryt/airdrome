from datetime import UTC, datetime
from pathlib import Path

from sqlalchemy import select

from airdrome.cloud.apple.media_services import import_ms_playlist, import_ms_track
from airdrome.cloud.apple.xml_library import do_import_playlists, do_import_tracks
from airdrome.cloud.sources import SourcePlaylist, SourcePlaylistTrack, SourceTrack
from airdrome.enums import Source
from airdrome.library.unify import do_unify, unify_source_tracks
from airdrome.models import Playlist, Track, TrackFile
from tests.factories import make_track


def _xml_track(session, track_id):
    """The stored rows of the `_track_data` song numbered `track_id`: keyed by its persistent id (#42)."""
    return session.scalars(
        select(SourceTrack).where(
            SourceTrack.provider == Source.APPLE_XML, SourceTrack.source_id == f"PERSIST{track_id:05d}"
        )
    )


# ── helpers ──────────────────────────────────────────────────────────────────

_DATE = datetime(2020, 1, 1, tzinfo=UTC)
_COUNTER = iter(range(1, 10_000))


def _track_data(
    name: str = "Test Track",
    artist: str = "Test Artist",
    album: str = "Test Album",
    album_artist: str = "Test Artist",
    apple_music: bool = True,
) -> dict:
    uid = next(_COUNTER)
    return {
        "Track ID": uid,
        "Name": name,
        "Artist": artist,
        "Album": album,
        "Album Artist": album_artist,
        "Apple Music": apple_music,
        "Date Added": _DATE,
        "Date Modified": _DATE,
        "Size": 1_000_000,
        "Track Type": "Remote",
        "Persistent ID": f"PERSIST{uid:05d}",
    }


def _playlist_data(
    name: str = "Test Playlist",
    track_ids: list[int] = (),
) -> dict:
    uid = next(_COUNTER)
    return {
        "Playlist ID": uid,
        "Name": name,
        "Playlist Persistent ID": f"PL{uid:05d}",
        "Description": "",
        "All Items": True,
        "Playlist Items": [{"Track ID": tid} for tid in track_ids],
    }


# ── track import tests ────────────────────────────────────────────────────────


def test_import_tracks_creates_apple_track(session):
    data = _track_data(name="My Song")
    track_id = data["Track ID"]

    do_import_tracks(session, {str(track_id): data})

    apple_track = _xml_track(session, track_id).one()
    assert apple_track.title == "My Song"


def test_import_tracks_idempotent(session):
    data = _track_data()
    track_id = data["Track ID"]
    tracks = {str(track_id): data}

    first = do_import_tracks(session, tracks)
    second = do_import_tracks(session, tracks)

    assert (first.created, first.updated) == (1, 0)
    assert (second.created, second.updated) == (0, 1)
    assert len(_xml_track(session, track_id).all()) == 1


def test_import_tracks_no_track_id_before_unify(session):
    data = _track_data()
    do_import_tracks(session, {str(data["Track ID"]): data})

    apple_track = _xml_track(session, data["Track ID"]).one()
    assert apple_track.track_id is None


# ── unify tests ───────────────────────────────────────────────────────────────


def test_unify_creates_track(session):
    data = _track_data(name="My Song", artist="My Artist")
    do_import_tracks(session, {str(data["Track ID"]): data})

    unify_source_tracks(session)

    track = session.scalars(select(Track).where(Track.title == "My Song")).one()
    assert track.artist == "My Artist"


def test_unify_links_apple_track(session):
    data = _track_data(name="My Song")
    do_import_tracks(session, {str(data["Track ID"]): data})
    unify_source_tracks(session)

    apple_track = _xml_track(session, data["Track ID"]).one()
    assert apple_track.track_id is not None


def test_unify_reuses_existing_track(session):
    """Two Apple tracks with same title/artist should link to the same canonical Track."""
    d1 = _track_data(name="Same Song", artist="Same Artist")
    d2 = _track_data(name="Same Song", artist="Same Artist")
    do_import_tracks(session, {str(d1["Track ID"]): d1, str(d2["Track ID"]): d2})

    unify_source_tracks(session)

    tracks_in_db = session.scalars(select(Track).where(Track.title == "Same Song")).all()
    assert len(tracks_in_db) == 1


def test_unify_binds_multiple_files_for_one_path(session):
    """One rel_path matching files under two roots binds both (no MultipleResultsFound, no dup)."""
    data = _track_data(name="Dup Song", artist="Dup Artist")
    do_import_tracks(session, {str(data["Track ID"]): data})

    st = _xml_track(session, data["Track ID"]).one()
    rel = st.possible_locations(max_suffix=2)[0]

    # Same relative tail under two distinct roots — both contain `rel` as a substring.
    f1 = TrackFile(source_path=Path("/rootA") / rel)
    f2 = TrackFile(source_path=Path("/rootB") / rel)
    session.add_all([f1, f2])
    session.flush()

    _, _, files_bound = unify_source_tracks(session)

    assert files_bound == 2
    track = session.scalars(select(Track).where(Track.title == "Dup Song")).one()
    assert {tf.id for tf in track.files} == {f1.id, f2.id}


def test_unify_binds_file_with_differing_case(session):
    """A file whose on-disk path differs only in case still binds (icontains, not contains)."""
    data = _track_data(name="Case Song", artist="Case Artist")
    do_import_tracks(session, {str(data["Track ID"]): data})

    st = _xml_track(session, data["Track ID"]).one()
    rel = st.possible_locations(max_suffix=2)[0]

    # Store the file with an upper-cased path; a case-sensitive LIKE would miss it.
    tf = TrackFile(source_path=Path("/root") / rel.upper())
    session.add(tf)
    session.flush()

    _, _, files_bound = unify_source_tracks(session)

    assert files_bound == 1
    track = session.scalars(select(Track).where(Track.title == "Case Song")).one()
    assert {f.id for f in track.files} == {tf.id}


def test_unify_no_not_found_when_sibling_already_bound(session, monkeypatch):
    """A local-file-expecting XML track must not warn 'not found' when a sibling already bound the file.

    The same physical file commonly has both an Apple XML and an Apple MS source row resolving to one
    canonical track; whichever is processed first binds the file. The other must stay quiet, not warn.
    """
    import airdrome.library.unify as unify_mod

    # The canonical track + file a sibling source row would already have produced this run.
    track = Track(title="Sib Song", artist="Sib Artist", album="Sib Album", album_artist="Sib Artist")
    session.add(track)
    session.flush()
    session.add(TrackFile(source_path=Path("/root/Sib Artist/Sib Album/01 Sib Song.mp3"), track_id=track.id))
    session.flush()

    # XML row for the same metadata that expects a local file (apple_music=False).
    data = _track_data(
        name="Sib Song", artist="Sib Artist", album="Sib Album", album_artist="Sib Artist", apple_music=False
    )
    do_import_tracks(session, {str(data["Track ID"]): data})

    warnings: list[str] = []
    monkeypatch.setattr(unify_mod.console, "print", lambda *a, **k: warnings.append(str(a[0]) if a else ""))
    unify_source_tracks(session)

    assert not any("not found" in w for w in warnings)
    st = _xml_track(session, data["Track ID"]).one()
    assert st.track_id == track.id  # linked to the same canonical track the sibling's file is on


def test_unify_idempotent(session):
    data = _track_data()
    do_import_tracks(session, {str(data["Track ID"]): data})

    first_created, *_ = unify_source_tracks(session)
    session.flush()
    second_created, *_ = unify_source_tracks(session)

    assert first_created == 1
    assert second_created == 0


# ── playlist import tests ─────────────────────────────────────────────────────


def test_import_playlists_creates_playlist(session):
    track_data = _track_data()
    tracks = {str(track_data["Track ID"]): track_data}
    do_import_tracks(session, tracks)

    pl = _playlist_data(name="My Playlist", track_ids=[track_data["Track ID"]])
    result = do_import_playlists(session, [pl], tracks)

    assert result.created == 1
    pl_db = session.scalars(
        select(SourcePlaylist).where(SourcePlaylist.source_id == pl["Playlist Persistent ID"])
    ).one()
    assert pl_db.name == "My Playlist"


def test_import_playlists_skips_smart_playlists(session):
    pl = _playlist_data()
    pl["Smart Info"] = b"bplist00"

    result = do_import_playlists(session, [pl], {})

    assert result.created == 0
    assert len(session.scalars(select(SourcePlaylist)).all()) == 0


def test_import_playlists_idempotent(session):
    track_data = _track_data()
    tracks = {str(track_data["Track ID"]): track_data}
    do_import_tracks(session, tracks)

    pl = _playlist_data(track_ids=[track_data["Track ID"]])
    first = do_import_playlists(session, [pl], tracks)
    second = do_import_playlists(session, [pl], tracks)

    assert first.created == 1
    assert second.created == 0
    assert len(session.scalars(select(SourcePlaylistTrack)).all()) == 1


def test_land_makes_no_playlist(session):
    """`land` unifies tracks only: a source playlist comes in through `playlists import` / `follow`."""
    track_data = _track_data()
    tracks = {str(track_data["Track ID"]): track_data}
    do_import_tracks(session, tracks)
    do_import_playlists(session, [_playlist_data(name="Real", track_ids=[track_data["Track ID"]])], tracks)

    do_unify(session)

    assert session.scalars(select(Playlist)).all() == []
    assert session.scalars(select(Track)).one().title == "Test Track"


# ── Apple Media Services playlist import ──────────────────────────────────────


def _ms_track_data(title: str = "MS Song", artist: str = "MS Artist") -> dict:
    uid = next(_COUNTER)
    return {"Track Identifier": uid, "Title": title, "Artist": artist}


def _ms_playlist_data(name: str, item_identifiers: list[int]) -> dict:
    uid = next(_COUNTER)
    return {
        "Container Identifier": uid,
        "Container Type": "Playlist",
        "Title": name,
        "Playlist Item Identifiers": item_identifiers,
    }


def test_import_ms_playlist_dedups_inflated_item_identifiers(session):
    """Apple-MS exports can list a track many times over; the importer keeps it once.

    Mirrors the real defect: an export repeated playlist members (a doubling artifact of
    concatenated version snapshots). Members are deduped by first occurrence, preserving order.
    """
    a, b, c = _ms_track_data("A"), _ms_track_data("B"), _ms_track_data("C")
    for t in (a, b, c):
        import_ms_track(session, t)
    session.flush()

    ai, bi, ci = a["Track Identifier"], b["Track Identifier"], c["Track Identifier"]
    # b repeated 192x, a a few times — the kind of inflation Apple emits, interleaved.
    inflated = [ai, bi, ai, ci] + [bi] * 191 + [ai]
    pl = _ms_playlist_data("Inflated", inflated)

    assert import_ms_playlist(session, pl) is True
    session.flush()

    pl_db = session.scalars(select(SourcePlaylist).where(SourcePlaylist.name == "Inflated")).one()
    members = session.scalars(
        select(SourcePlaylistTrack)
        .where(SourcePlaylistTrack.playlist_id == pl_db.id)
        .order_by(SourcePlaylistTrack.position)
    ).all()
    # One row per distinct track, in first-seen order, positions contiguous from 1.
    assert [m.track.source_id for m in members] == [str(ai), str(bi), str(ci)]
    assert [m.position for m in members] == [1, 2, 3]


def test_import_ms_playlist_skips_unknown_members(session):
    """Identifiers with no imported SourceTrack are silently skipped, not errored."""
    a = _ms_track_data("A")
    import_ms_track(session, a)
    session.flush()

    pl = _ms_playlist_data("Mixed", [a["Track Identifier"], 999_999])
    import_ms_playlist(session, pl)
    session.flush()

    pl_db = session.scalars(select(SourcePlaylist).where(SourcePlaylist.name == "Mixed")).one()
    members = session.scalars(
        select(SourcePlaylistTrack).where(SourcePlaylistTrack.playlist_id == pl_db.id)
    ).all()
    assert [m.track.source_id for m in members] == [str(a["Track Identifier"])]


def test_import_ms_playlist_idempotent_reimport(session):
    """Re-importing the same container deletes and reinserts members, not doubling them."""
    a, b = _ms_track_data("A"), _ms_track_data("B")
    for t in (a, b):
        import_ms_track(session, t)
    session.flush()

    pl = _ms_playlist_data("Repeat", [a["Track Identifier"], b["Track Identifier"]])
    assert import_ms_playlist(session, pl) is True
    session.flush()
    assert import_ms_playlist(session, pl) is False  # existing container → not recreated
    session.flush()

    pl_db = session.scalars(select(SourcePlaylist).where(SourcePlaylist.name == "Repeat")).one()
    members = session.scalars(
        select(SourcePlaylistTrack).where(SourcePlaylistTrack.playlist_id == pl_db.id)
    ).all()
    assert len(members) == 2


def _data_with_hashed_fields() -> dict:
    """An XML track carrying every hashed field a backfill could fill: year, length, track number."""
    data = _track_data()
    data.update({"Year": 1999, "Total Time": 200_000, "Track Number": 3})
    return data


def test_unify_backfills_hashed_fields_of_an_existing_track(session):
    """An existing track still takes year, length and track number."""
    t = make_track(session, "Test Track", "Test Artist", "Test Album", album_artist="Test Artist")
    data = _data_with_hashed_fields()
    do_import_tracks(session, {str(data["Track ID"]): data})

    unify_source_tracks(session)

    assert (t.year, t.duration, t.track_n) == (1999, 200, 3)
