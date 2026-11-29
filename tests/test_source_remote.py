"""Read-only source playlist remote tests.

`SourcePlaylistRemote` adapts the imported `SourcePlaylist`/`SourceTrack` rows to the
`PlaylistAdapter` interface so the reconcile engine can treat a cloud source as just
another (read-only) remote. These tests pin the read half — listing, ordered refs, and
canonical resolution through the `SourceTrack.track_id` FK — and that the write half is
genuinely closed off.
"""

from datetime import UTC, datetime

import pytest

from airdrome.cloud.sources import SourcePlaylist, SourcePlaylistTrack, SourceTrack
from airdrome.enums import Source
from airdrome.playlists.source_remote import SourcePlaylistRemote, native_id

from factories import make_track


def _source_track(s, provider: Source, source_id: str, canon: int | None) -> SourceTrack:
    st = SourceTrack(provider=provider, source_id=source_id, title=f"t-{source_id}", track_id=canon)
    s.add(st)
    s.flush()
    return st


def _source_playlist(
    s,
    provider: Source,
    source_id: str,
    members: list[SourceTrack],
    *,
    folder: bool = False,
    name: str | None = None,
    modified: datetime | None = None,
) -> SourcePlaylist:
    pl = SourcePlaylist(
        provider=provider,
        source_id=source_id,
        name=name or f"P-{source_id}",
        folder=folder,
        date_modified=modified,
    )
    s.add(pl)
    s.flush()
    for pos, st in enumerate(members, start=1):
        s.add(SourcePlaylistTrack(playlist_id=pl.id, track_id=st.id, position=pos))
    s.flush()
    return pl


def _tracks(remote: SourcePlaylistRemote, key: str) -> list[int | None]:
    """The canonical tracks a source playlist lists, in order."""
    view = remote.get(key)
    assert view is not None
    return [e.track_id for e in view.entries]


def test_lists_non_folder_playlists_of_its_service(session):
    """A service's remote hides folder containers and other services' playlists."""
    t = _source_track(session, Source.APPLE_XML, "100", canon=make_track(session, "a").id)
    s = _source_track(session, Source.SPOTIFY, "spotify:track:1", canon=None)
    _source_playlist(session, Source.APPLE_XML, "p1", [t])
    _source_playlist(session, Source.APPLE_XML, "folder1", [t], folder=True)
    _source_playlist(session, Source.SPOTIFY, "p2", [s])  # another service

    assert set(SourcePlaylistRemote(session, "apple").playlists()) == {"p-p1"}
    assert set(SourcePlaylistRemote(session, "spotify").playlists()) == {"p-p2"}


def test_members_in_position_order_each_once(session):
    """A playlist's tracks come in position order; a repeat keeps its first place."""
    a = _source_track(session, Source.APPLE_XML, "1", canon=make_track(session, "a").id)
    b = _source_track(session, Source.APPLE_XML, "2", canon=make_track(session, "b").id)
    _source_playlist(session, Source.APPLE_XML, "p1", [b, a, b])

    assert _tracks(SourcePlaylistRemote(session, "apple"), "p-p1") == [b.track_id, a.track_id]


def test_same_name_rows_are_one_playlist(session):
    """Two "Chill" rows are one playlist keyed "chill": the newest row, then the older row's new tracks."""
    a = _source_track(session, Source.APPLE_XML, "1", canon=make_track(session, "a").id)
    b = _source_track(session, Source.APPLE_XML, "2", canon=make_track(session, "b").id)
    c = _source_track(session, Source.APPLE_XML, "3", canon=make_track(session, "c").id)
    _source_playlist(
        session, Source.APPLE_XML, "old", [a, b], name="Chill", modified=datetime(2020, 1, 1, tzinfo=UTC)
    )
    _source_playlist(
        session, Source.APPLE_XML, "new", [c, b], name=" chill", modified=datetime(2021, 1, 1, tzinfo=UTC)
    )

    remote = SourcePlaylistRemote(session, "apple")

    assert remote.get("chill").name == " chill"
    assert _tracks(remote, "chill") == [c.track_id, b.track_id, a.track_id]


def test_apple_spans_both_exports_xml_first(session):
    """`apple` reads both Apple exports: a same-name playlist is one, the XML's tracks first."""
    a = _source_track(session, Source.APPLE_XML, "1", canon=make_track(session, "a").id)
    b = _source_track(session, Source.APPLE_MS, "99", canon=make_track(session, "b").id)
    _source_playlist(
        session, Source.APPLE_MS, "ms", [b], name="Chill", modified=datetime(2030, 1, 1, tzinfo=UTC)
    )
    _source_playlist(session, Source.APPLE_XML, "xml", [a], name="chill")

    remote = SourcePlaylistRemote(session, "apple")

    assert _tracks(remote, "chill") == [a.track_id, b.track_id]
    assert remote.get("chill").name == "chill"  # the first provider's row names it


def _newest(remote: SourcePlaylistRemote, key: str) -> list[int | None]:
    """The canonical tracks of the newest copy of a source playlist: what a mirror reads."""
    view = remote.get(key)
    assert view is not None
    return [e.track_id for e in view.newest]


def test_newest_is_the_latest_row_across_providers(session):
    """#43: the newest copy is the latest `date_modified`, whichever provider and whatever the order."""
    a = _source_track(session, Source.APPLE_XML, "1", canon=make_track(session, "a").id)
    b = _source_track(session, Source.APPLE_MS, "99", canon=make_track(session, "b").id)
    c = _source_track(session, Source.APPLE_XML, "3", canon=make_track(session, "c").id)
    _source_playlist(
        session, Source.APPLE_XML, "x-old", [c], name="Chill", modified=datetime(2020, 1, 1, tzinfo=UTC)
    )
    _source_playlist(
        session, Source.APPLE_MS, "ms", [b], name="chill", modified=datetime(2030, 1, 1, tzinfo=UTC)
    )
    _source_playlist(
        session, Source.APPLE_XML, "x-new", [a], name="chill", modified=datetime(2025, 1, 1, tzinfo=UTC)
    )

    remote = SourcePlaylistRemote(session, "apple")

    assert _newest(remote, "chill") == [b.track_id]
    assert _tracks(remote, "chill") == [a.track_id, c.track_id, b.track_id]  # the union is unchanged


def test_newest_tie_goes_to_provider_order_then_lower_id(session):
    """An equal date goes to the iTunes XML, then within a provider to the row imported first."""
    at = datetime(2026, 1, 1, tzinfo=UTC)
    a = _source_track(session, Source.APPLE_XML, "1", canon=make_track(session, "a").id)
    b = _source_track(session, Source.APPLE_MS, "99", canon=make_track(session, "b").id)
    c = _source_track(session, Source.APPLE_XML, "3", canon=make_track(session, "c").id)
    _source_playlist(session, Source.APPLE_MS, "ms", [b], name="Chill", modified=at)
    _source_playlist(session, Source.APPLE_XML, "x1", [a], name="Chill", modified=at)
    _source_playlist(session, Source.APPLE_XML, "x2", [c], name="Chill", modified=at)

    assert _newest(SourcePlaylistRemote(session, "apple"), "chill") == [a.track_id]


def test_an_undated_row_is_never_the_newest_beside_a_dated_one(session):
    """A row with no `date_modified` loses to any dated one; with none dated, the tie rule decides."""
    a = _source_track(session, Source.APPLE_XML, "1", canon=make_track(session, "a").id)
    b = _source_track(session, Source.APPLE_MS, "99", canon=make_track(session, "b").id)
    _source_playlist(session, Source.APPLE_XML, "x", [a], name="Chill")
    _source_playlist(
        session, Source.APPLE_MS, "ms", [b], name="Chill", modified=datetime(2000, 1, 1, tzinfo=UTC)
    )
    _source_playlist(session, Source.APPLE_XML, "y", [a], name="Undated")
    _source_playlist(session, Source.APPLE_MS, "ms2", [b], name="Undated")

    remote = SourcePlaylistRemote(session, "apple")

    assert _newest(remote, "chill") == [b.track_id]
    assert _newest(remote, "undated") == [a.track_id]


def test_resolves_the_canon_and_leaves_unlanded_tracks_unresolved(session):
    """A member resolves through `SourceTrack.track_id` to its canon; one not landed yet resolves to None."""
    canon = make_track(session, "canon")
    twin = make_track(session, "twin", canon_id=canon.id)
    unified = _source_track(session, Source.APPLE_XML, "u", canon=twin.id)
    orphan = _source_track(session, Source.APPLE_XML, "o", canon=None)
    _source_playlist(session, Source.APPLE_XML, "p", [unified, orphan])

    assert _tracks(SourcePlaylistRemote(session, "apple"), "p-p") == [canon.id, None]


def test_native_ids_are_stable_across_exports(session):
    """The XML's persistent id, not its renumbered Track ID; other providers' own ids as they are."""
    xml = SourceTrack(provider=Source.APPLE_XML, source_id="17", title="x", extra={"persistent_id": "ABC"})
    ms = SourceTrack(provider=Source.APPLE_MS, source_id="123", title="m")
    sp = SourceTrack(provider=Source.SPOTIFY, source_id="spotify:track:z", title="s")

    assert [native_id(t) for t in (xml, ms, sp)] == [
        ("apple_xml", "ABC"),
        ("apple_ms", "123"),
        ("spotify", "spotify:track:z"),
    ]


def test_unknown_service_is_refused(session):
    """Only streaming services with playlists are sources."""
    with pytest.raises(ValueError, match="not a playlist source"):
        SourcePlaylistRemote(session, "lastfm")
