"""Re-importing an Apple export adds a copy of a playlist, and the newest copy is the current one (#94).

The export is each playlist's complete state (docs/model.md *Followed playlist*), so a track the
owner removed in Apple is not in the current copy, and a mirror follow drops it on the next `sync` (#31).
"""

from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.orm import Session
from test_playlist_names import _members

from airdrome.cloud.apple.media_services import import_ms_playlist, import_ms_track
from airdrome.cloud.apple.xml_library import do_import_playlists, do_import_tracks, export_date
from airdrome.cloud.sources import PlaylistImport, SourcePlaylist, SourceTrack, current_copies
from airdrome.enums import FollowMode, Source
from airdrome.library.unify import unify_source_tracks
from airdrome.playlists.take import apply_follows, follow_playlists, import_playlists
from tests.test_apple_ingest import _ms_playlist_data, _ms_track_data, _playlist_data, _track_data


JAN = datetime(2026, 1, 1, tzinfo=UTC)
FEB = datetime(2026, 2, 1, tzinfo=UTC)


def _renumbered(tracks: dict) -> dict:
    """The same songs as a later iTunes export lists them: same persistent ids, `Track ID`s shuffled.

    Each song takes the next song's old number, so every new number names a *different* stored row: a
    lookup by `Track ID` would pick the wrong songs.
    """
    songs = list(tracks.values())
    numbers = [d["Track ID"] for d in songs]
    out = {}
    for data, number in zip(songs, numbers[1:] + numbers[:1], strict=True):
        out[str(number)] = {**data, "Track ID": number}
    return out


def _xml_export(session: Session, songs: dict, names: list[str], exported: datetime | None) -> PlaylistImport:
    """Import an XML export holding every song of `songs` and playlist "Chill" listing `names`."""
    do_import_tracks(session, songs, exported=exported)
    ids = {d["Name"]: d["Track ID"] for d in songs.values()}
    pl = _playlist_data(name="Chill", track_ids=[ids[n] for n in names])
    pl["Playlist Persistent ID"] = "PL-CHILL"
    result = do_import_playlists(session, [pl], songs, exported=exported)
    session.flush()
    return result


def _xml_songs(*names: str) -> dict:
    """An export's `Tracks` dict with one song per name."""
    songs = {}
    for n in names:
        data = _track_data(name=n)
        songs[str(data["Track ID"])] = data
    return songs


def _row_titles(session: Session, provider: Source) -> list[str]:
    """Titles of the current copy of the one stored playlist of `provider`, in member order."""
    session.expire_all()
    (pl,) = current_copies(session.scalars(select(SourcePlaylist).filter_by(provider=provider)))
    return _titles(pl)


def _titles(pl: SourcePlaylist) -> list[str]:
    """Titles of one copy, in member order."""
    return [m.track.title for m in sorted(pl.members, key=lambda m: m.position)]


def _copies(session: Session) -> list[list[str]]:
    """Titles of every stored copy, in the order they were stored."""
    session.expire_all()
    return [_titles(pl) for pl in session.scalars(select(SourcePlaylist).order_by(SourcePlaylist.id))]


def _canon(session: Session, provider: Source, title: str) -> int:
    """The landed `Track.id` of the `provider` source track titled `title`."""
    return session.scalars(
        select(SourceTrack.track_id).filter_by(provider=provider, title=title).order_by(SourceTrack.id)
    ).first()


# ── iTunes XML ─────────────────────────────────────────────────────────────────


def test_xml_reimport_adds_a_copy(session):
    """A newer export without B is the current copy; the older one keeps B."""
    songs = _xml_songs("A", "B", "C")
    _xml_export(session, songs, ["A", "B", "C"], JAN)

    result = _xml_export(session, songs, ["C", "A"], FEB)

    assert (result.created, result.copies, result.older) == (0, 1, [])
    assert _row_titles(session, Source.APPLE_XML) == ["C", "A"]
    assert _copies(session) == [["A", "B", "C"], ["C", "A"]]
    assert set(session.scalars(select(SourcePlaylist.date_modified))) == {JAN, FEB}


def test_xml_reimport_resolves_renumbered_track_ids(session):
    """A later export renumbers `Track ID`s: members are found by persistent id, not by the old numbers."""
    songs = _xml_songs("A", "B", "C")
    _xml_export(session, songs, ["A", "B", "C"], JAN)
    # By the old numbers, B and C would now resolve to C and A.
    _xml_export(session, _renumbered(songs), ["B", "C"], FEB)

    assert _row_titles(session, Source.APPLE_XML) == ["B", "C"]


def _xml_tracks(session: Session) -> list[SourceTrack]:
    """Every stored Apple XML source track, by id."""
    session.expire_all()
    stmt = select(SourceTrack).filter_by(provider=Source.APPLE_XML).order_by(SourceTrack.id)
    return list(session.scalars(stmt))


def test_xml_reimport_keys_tracks_by_persistent_id(session):
    """A later export renumbers `Track ID`s: one row per persistent id, every song present (#42).

    New song D takes A's old number (a `Track ID` key skipped it: no row, gone from its playlist); A moves to
    a free number (a `Track ID` key gave it a second row).
    """
    songs = _xml_songs("A", "B", "C")
    _xml_export(session, songs, ["A", "B", "C"], JAN)
    a, b, c = songs.values()
    d = _track_data(name="D")
    later = {
        str(a["Track ID"]): {**d, "Track ID": a["Track ID"]},
        "9001": {**a, "Track ID": 9001},
        str(b["Track ID"]): b,
        str(c["Track ID"]): c,
    }

    _xml_export(session, later, ["D", "A", "C"], FEB)

    rows = _xml_tracks(session)
    assert sorted(st.title for st in rows) == ["A", "B", "C", "D"]
    assert {st.source_id: st.title for st in rows} == {
        a["Persistent ID"]: "A",
        b["Persistent ID"]: "B",
        c["Persistent ID"]: "C",
        d["Persistent ID"]: "D",
    }
    assert _row_titles(session, Source.APPLE_XML) == ["D", "A", "C"]


def test_xml_newer_export_refreshes_the_track_row(session):
    """A newer export updates the row of the same persistent id in place: same row, the export's fields."""
    songs = _xml_songs("A")
    _xml_export(session, songs, ["A"], JAN)
    (a,) = songs.values()
    row_id = _xml_tracks(session)[0].id

    later = {"77": {**a, "Track ID": 77, "Name": "A (Remastered)", "Play Count": 5}}
    result = do_import_tracks(session, later, exported=FEB)

    (st,) = _xml_tracks(session)
    assert (result.created, result.updated) == (0, 1)
    assert (st.id, st.title, st.extra["play_count"], st.extra["apple_track_id"]) == (
        row_id,
        "A (Remastered)",
        5,
        77,
    )


def test_xml_older_export_leaves_the_track_row_alone(session):
    """An older export imported after a newer one does not roll a track row back."""
    songs = _xml_songs("A")
    (a,) = songs.values()
    do_import_tracks(session, {"5": {**a, "Track ID": 5, "Name": "New"}}, exported=FEB)

    result = do_import_tracks(session, {"6": {**a, "Track ID": 6, "Name": "Old"}}, exported=JAN)

    (st,) = _xml_tracks(session)
    assert (result.created, result.updated, st.title) == (0, 0, "New")


def test_xml_track_without_persistent_id_is_skipped(session):
    """A track with no persistent id has no stable key: skipped and counted, never keyed by `Track ID`."""
    data = _track_data(name="A")
    del data["Persistent ID"]

    result = do_import_tracks(session, {str(data["Track ID"]): data})

    assert (result.created, result.skipped, _xml_tracks(session)) == (0, 1, [])


def test_xml_older_export_adds_a_copy_behind_the_newer(session):
    """An older export imported after a newer one is kept, is not current, and the summary says so."""
    songs = _xml_songs("A", "B")
    _xml_export(session, songs, ["A"], FEB)

    result = _xml_export(session, songs, ["A", "B"], JAN)

    assert result.older == ["Chill"]
    assert "1 not the current copy" in result.summary()
    assert _row_titles(session, Source.APPLE_XML) == ["A"]
    assert _copies(session) == [["A"], ["A", "B"]]


def test_xml_equal_date_is_not_older(session):
    """An export of an equal date with another order is a copy too, and the current one."""
    songs = _xml_songs("A", "B")
    _xml_export(session, songs, ["A", "B"], JAN)

    result = _xml_export(session, songs, ["B", "A"], JAN)

    assert result.older == []
    assert _row_titles(session, Source.APPLE_XML) == ["B", "A"]


def test_xml_rename_in_apple_names_the_current_copy(session):
    """A playlist keeps its persistent id across a rename; the newer export names it."""
    songs = _xml_songs("A")
    _xml_export(session, songs, ["A"], JAN)
    pl = _playlist_data(name="Chill Out", track_ids=[next(iter(songs.values()))["Track ID"]])
    pl["Playlist Persistent ID"] = "PL-CHILL"

    do_import_playlists(session, [pl], songs, exported=FEB)

    (current,) = current_copies(session.scalars(select(SourcePlaylist)))
    assert current.name == "Chill Out"


def test_xml_emptied_playlist_without_items_key_loses_every_member(session):
    """An emptied playlist may come without `Playlist Items`: the current copy is still empty."""
    songs = _xml_songs("A")
    _xml_export(session, songs, ["A"], JAN)
    pl = _playlist_data(name="Chill")
    pl["Playlist Persistent ID"] = "PL-CHILL"
    del pl["Playlist Items"]

    do_import_playlists(session, [pl], songs, exported=FEB)

    assert _row_titles(session, Source.APPLE_XML) == []


def test_export_date_reads_the_plist_header_as_utc():
    """plistlib gives a naive UTC datetime; the stored date is aware."""
    assert export_date({"Date": datetime(2026, 1, 28, 11, 14, 55)}) == datetime(
        2026, 1, 28, 11, 14, 55, tzinfo=UTC
    )
    assert export_date({}) is None


# ── Media Services ─────────────────────────────────────────────────────────────


def _ms_export(
    session: Session, songs: dict[str, dict], names: list[str], modified: datetime
) -> PlaylistImport:
    """Import a Media Services export whose playlist "Chill" lists `names`, items last modified `modified`."""
    for data in songs.values():
        import_ms_track(session, data)
    session.flush()
    pl = _ms_playlist_data("Chill", [songs[n]["Track Identifier"] for n in names])
    pl["Container Identifier"] = 777
    pl["Playlist Items Modified Date"] = modified.isoformat().replace("+00:00", "Z")
    result = PlaylistImport()
    import_ms_playlist(session, pl, result)
    session.flush()
    return result


def _ms_songs(*names: str) -> dict[str, dict]:
    """Media Services track items by title."""
    return {n: _ms_track_data(n) for n in names}


def test_ms_reimport_adds_a_copy(session):
    """A newer Media Services export without B is the current copy; the older one keeps B."""
    songs = _ms_songs("A", "B", "C")
    first = _ms_export(session, songs, ["A", "B", "C"], JAN)

    second = _ms_export(session, songs, ["C", "A"], FEB)

    assert (first.created, second.created, second.copies, second.older) == (1, 0, 1, [])
    assert _row_titles(session, Source.APPLE_MS) == ["C", "A"]
    assert _copies(session) == [["A", "B", "C"], ["C", "A"]]


def test_ms_emptied_playlist_loses_every_member(session):
    """A newer export listing no items for a stored playlist is an empty current copy, not skipped."""
    songs = _ms_songs("A")
    _ms_export(session, songs, ["A"], JAN)

    _ms_export(session, songs, [], FEB)

    assert _row_titles(session, Source.APPLE_MS) == []


def test_ms_empty_playlist_makes_no_row(session):
    """A playlist with no items and no stored row is still not imported."""
    result = _ms_export(session, {}, [], JAN)

    assert result.created == 0
    assert session.scalars(select(SourcePlaylist)).all() == []


def test_ms_older_export_adds_a_copy_behind_the_newer(session):
    """A playlist whose items were modified earlier than the stored copy's does not become current."""
    songs = _ms_songs("A", "B")
    _ms_export(session, songs, ["A"], FEB)

    result = _ms_export(session, songs, ["A", "B"], JAN)

    assert result.older == ["Chill"]
    assert _row_titles(session, Source.APPLE_MS) == ["A"]
    assert _copies(session) == [["A"], ["A", "B"]]


# ── through a follow ───────────────────────────────────────────────────────────


def test_xml_mirror_drops_the_removed_track_on_sync(session):
    """An Apple mirror follow is exactly the newer export after the next `sync apple`."""
    songs = _xml_songs("A", "B", "C")
    _xml_export(session, songs, ["A", "B", "C"], JAN)
    unify_source_tracks(session)
    follow_playlists(session, "apple", ["Chill"], FollowMode.MIRROR)
    apply_follows(session, ["apple"])
    a, b, c = (_canon(session, Source.APPLE_XML, n) for n in "ABC")
    assert _members(session, "Chill") == [a, b, c]

    _xml_export(session, _renumbered(songs), ["C", "A"], FEB)
    unify_source_tracks(session)
    apply_follows(session, ["apple"])

    assert _members(session, "Chill") == [c, a]


def test_ms_mirror_drops_the_removed_track_on_sync(session):
    """The same through the Media Services export."""
    songs = _ms_songs("A", "B")
    _ms_export(session, songs, ["A", "B"], JAN)
    unify_source_tracks(session)
    follow_playlists(session, "apple", ["Chill"], FollowMode.MIRROR)
    apply_follows(session, ["apple"])
    a, b = (_canon(session, Source.APPLE_MS, n) for n in "AB")
    assert _members(session, "Chill") == [a, b]

    _ms_export(session, songs, ["A"], FEB)
    unify_source_tracks(session)
    apply_follows(session, ["apple"])

    assert _members(session, "Chill") == [a]


def test_new_only_follow_keeps_a_track_the_export_removed(session):
    """New only never removes: B stays in the hub, and a track the export adds is appended."""
    songs = _xml_songs("A", "B", "C")
    _xml_export(session, songs, ["A", "B"], JAN)
    unify_source_tracks(session)
    follow_playlists(session, "apple", ["Chill"], FollowMode.NEW_ONLY)
    apply_follows(session, ["apple"])

    _xml_export(session, songs, ["A", "C"], FEB)
    unify_source_tracks(session)
    apply_follows(session, ["apple"])

    a, b, c = (_canon(session, Source.APPLE_XML, n) for n in "ABC")
    assert _members(session, "Chill") == [a, b, c]


def test_one_off_import_keeps_a_track_the_export_removed(session):
    """`playlists import` takes new tracks only: a re-import after the export dropped B leaves B in."""
    songs = _xml_songs("A", "B", "C")
    _xml_export(session, songs, ["A", "B"], JAN)
    unify_source_tracks(session)
    import_playlists(session, "apple", ["Chill"])

    _xml_export(session, songs, ["A", "C"], FEB)
    unify_source_tracks(session)
    import_playlists(session, "apple", ["Chill"])

    a, b, c = (_canon(session, Source.APPLE_XML, n) for n in "ABC")
    assert _members(session, "Chill") == [a, b, c]
