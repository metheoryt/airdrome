"""Gaps (#56): release gaps, artist gaps, gap verdicts, release as a playlist, and their MCP tools.

MusicBrainz is a canned in-memory server behind the real client (`fetch=`), so parsing is exercised too;
nothing touches the network.
"""

import asyncio
import io
import json
import urllib.error
import urllib.parse
from pathlib import Path

import pytest
from fastmcp import Client
from fastmcp.exceptions import ToolError
from sqlalchemy import delete, select, text
from sqlalchemy.orm import Session

from airdrome.cloud.musicbrainz.api import MusicBrainz, NotCachedError
from airdrome.conf import settings
from airdrome.enums import Verdict, VerdictTarget
from airdrome.mcpserver.server import build_server
from airdrome.models import AirdromeBase, PlaylistTrack, Track, TrackFile, WantedVerdict
from airdrome.normalize.dedup.mirror import write_mirror
from airdrome.normalize.dedup.store import export_decisions
from airdrome.playlists.release import build_release_playlist
from airdrome.wanted.gaps import (
    ArtistNotFoundError,
    artist_gaps,
    holdings,
    owned_releases,
    release_gaps,
    resolve_artist,
)
from airdrome.wanted.verdicts import clear_gap_verdict, gap_verdicts, set_gap_verdict

from factories import import_file, make_track


def mbid(n: int) -> str:
    """A well-formed MusicBrainz id numbered `n`."""
    return f"00000000-0000-0000-0000-{n:012d}"


BAND, JAYZ = mbid(1), mbid(2)
VARIOUS = "89ad4ac3-39f7-470e-963a-56509c546377"  # MusicBrainz's own id of Various Artists
REC1, REC2, REC3, REC4 = mbid(11), mbid(12), mbid(13), mbid(14)
ALBUM, SINGLE, ANNIV, OST = mbid(21), mbid(22), mbid(23), mbid(24)
G_ALBUM, G_SINGLE, G_REMIX, G_LIVE, G_EP, G_COMP, G_ANNIV, G_OST = (mbid(n) for n in range(31, 39))


def _release(rid: str, title: str, rg: str, recs: list[str], primary: str = "Album") -> dict:
    """A release answer: one medium of `recs`, in order."""
    return {
        "id": rid,
        "title": title,
        "artist-credit": [{"name": "Band"}],
        "release-group": {"id": rg, "primary-type": primary, "secondary-types": []},
        "media": [
            {
                "position": 1,
                "tracks": [
                    {"position": i, "title": f"Song {r[-2:]}", "length": 200000, "recording": {"id": r}}
                    for i, r in enumerate(recs, 1)
                ],
            }
        ],
    }


def _group(
    gid: str, title: str, primary: str | None, secondary: tuple[str, ...] = (), credit: str = "Band"
) -> dict:
    """A release group as an artist browse lists it."""
    return {
        "id": gid,
        "title": title,
        "primary-type": primary,
        "secondary-types": list(secondary),
        "first-release-date": "2003",
        "artist-credit": [{"name": credit}],
    }


MERGED_REC4 = mbid(19)  # an id MusicBrainz merged into REC4: a lookup of it answers with REC4

ANSWERS: dict[str, dict] = {
    f"recording/{MERGED_REC4}": {"id": REC4, "title": "Song 14"},
    f"release/{ALBUM}": _release(ALBUM, "Meteora", G_ALBUM, [REC1, REC2, REC3]),
    f"release/{SINGLE}": _release(SINGLE, "Numb", G_SINGLE, [REC2], "Single"),
    f"release/{ANNIV}": _release(ANNIV, "Meteora 20", G_ANNIV, [REC1, REC2]),
    f"release/{OST}": _release(OST, "NFS Most Wanted", G_OST, [REC1, REC4]),
    f"artist/{BAND}": {"name": "Band"},
    "release-group": {
        "release-groups": [
            _group(G_ALBUM, "Meteora", "Album"),
            _group(G_REMIX, "Reanimation", "Album", ("Remix",)),
            _group(G_LIVE, "Live in Texas", "Album", ("Live",)),
            _group(G_SINGLE, "Numb", "Single"),
            _group(G_EP, "Collision Course", "EP", credit="Jay-Z & Band"),
            _group(G_COMP, "Hits", "Album", ("Compilation",)),
        ]
    },
}
# Each release group's releases with their recordings (browse by release group), for the singles rule.
GROUP_RECORDINGS = {G_REMIX: [REC2, REC4], G_SINGLE: [REC2]}


def fetch(url: str) -> bytes:
    """The canned MusicBrainz: `ANSWERS` by path, browses paged, an unknown path a 404."""
    parsed = urllib.parse.urlsplit(url)
    path = parsed.path.removeprefix("/ws/2/")
    q = {k: v[0] for k, v in urllib.parse.parse_qs(parsed.query).items()}
    if path == "release" and "release-group" in q:
        recs = GROUP_RECORDINGS[q["release-group"]]
        body = {
            "release-count": 1,
            "releases": [{"media": [{"tracks": [{"recording": {"id": r}} for r in recs]}]}],
        }
        return json.dumps(body).encode()
    if path == "artist" and "query" in q:
        return json.dumps({"artists": [{"id": BAND, "name": "Band", "score": 100}]}).encode()
    if path not in ANSWERS:
        raise urllib.error.HTTPError(url, 404, "not found", {}, io.BytesIO(b""))  # ty: ignore[invalid-argument-type]
    body = dict(ANSWERS[path])
    if path == "release-group":
        body["release-group-count"] = len(body["release-groups"])
    return json.dumps(body).encode()


def _online(tmp_path: Path) -> MusicBrainz:
    """The real client over the canned server, never sleeping."""
    return MusicBrainz(tmp_path / "mb", fetch=fetch, sleep=lambda _s: None)


def _file(
    s,
    track: Track,
    n: int,
    rec: str,
    release: str,
    rg: str,
    aa: str | None = "Band",
    aa_ids: str = BAND,
    artist: str | None = None,
) -> TrackFile:
    """A bound file of `track` tagged from `release`."""
    f = TrackFile(
        source_path=Path(f"/music/{n}.mp3"),
        track=track,
        recording_mbid=rec,
        release_mbid=release,
        release_group_mbid=rg,
        artist=artist,
        album_artist=aa,
        album_artist_mbids=aa_ids,
    )
    s.add(f)
    s.flush()
    return f


@pytest.fixture()
def library(session):
    """Meteora with songs 1 and 2 (song 2 only through the single), song 3 missing; tracks by recording."""
    t1 = make_track(session, "Song 11", "Band", "Meteora")
    t2 = make_track(session, "Song 12", "Band", "Numb")
    _file(session, t1, 1, REC1, ALBUM, G_ALBUM)
    _file(session, t2, 2, REC2, SINGLE, G_SINGLE)
    return {REC1: t1, REC2: t2}


def _row(report, rid):
    """The listed row of release `rid`, or None."""
    return next((r for r in report.releases if r.release_mbid == rid), None)


# -- release gaps ------------------------------------------------------------------------------------


def test_release_entries_here_by_group_and_missing(session, library, tmp_path):
    report = release_gaps(session, _online(tmp_path))

    album = _row(report, ALBUM)
    assert (album.status, album.here, album.by_group, album.missing, album.total) == ("gaps", 1, 1, 1, 3)
    assert [(e.recording_mbid, e.state) for e in album.entries] == [(REC3, "missing")]
    assert _row(report, SINGLE) is None  # complete: quiet by default


def test_complete_by_group_is_quiet_unless_asked(session, library, tmp_path):
    mb = _online(tmp_path)
    t = make_track(session, "x")
    _file(session, t, 3, mbid(99), ANNIV, G_ANNIV)  # the library holds the anniversary edition too

    assert _row(release_gaps(session, mb), ANNIV) is None
    anniv = _row(release_gaps(session, mb, include_complete=True), ANNIV)
    assert anniv.status == "complete_by_group"
    assert _row(release_gaps(session, mb, include_complete=True), SINGLE).status == "complete"


def test_named_release_lists_every_entry(session, library, tmp_path):
    report = release_gaps(session, _online(tmp_path), release_mbids=[OST.upper()])

    (ost,) = report.releases
    assert [(e.recording_mbid, e.state, e.track_id) for e in ost.entries] == [
        (REC1, "by_group", library[REC1].id),
        (REC4, "missing", None),
    ]


def test_skipped_recording_and_release_leave_the_view(session, library, tmp_path):
    mb = _online(tmp_path)
    set_gap_verdict(session, VerdictTarget.RECORDING, REC3, Verdict.SKIP)
    assert _row(release_gaps(session, mb), ALBUM) is None
    skipped = _row(release_gaps(session, mb, verdict=Verdict.SKIP), ALBUM)
    assert [(e.recording_mbid, e.verdict) for e in skipped.entries] == [(REC3, Verdict.SKIP)]

    clear_gap_verdict(session, VerdictTarget.RECORDING, REC3)
    set_gap_verdict(session, VerdictTarget.RELEASE_GROUP, G_ALBUM, Verdict.SKIP)
    assert _row(release_gaps(session, mb), ALBUM) is None
    assert _row(release_gaps(session, mb, verdict=Verdict.SKIP), ALBUM).verdict == Verdict.SKIP


def test_wanted_release_lists_its_missing_entries(session, library, tmp_path):
    set_gap_verdict(session, VerdictTarget.RELEASE, ALBUM, Verdict.WANTED)
    album = _row(release_gaps(session, _online(tmp_path), verdict=Verdict.WANTED), ALBUM)
    assert [e.recording_mbid for e in album.entries] == [REC3]


def test_artist_filter_by_name_or_id(session, library, tmp_path):
    mb = _online(tmp_path)
    other = make_track(session, "y")
    _file(session, other, 4, mbid(98), OST, G_OST, aa="Various Artists", aa_ids=mbid(3))

    assert {r.release_mbid for r in release_gaps(session, mb, artist="band").releases} == {ALBUM}
    assert {r.release_mbid for r in release_gaps(session, mb, artist=mbid(3), one_track=True).releases} == {
        OST
    }


@pytest.fixture()
def one_song(session, library):
    """The library plus the soundtrack, of which only song 11 is owned (as a file tagged from it)."""
    t = make_track(session, "Song 11", "Band", "NFS Most Wanted")
    _file(session, t, 5, REC1, OST, G_OST)
    return t


def test_a_release_with_one_track_owned_is_hidden_and_counted(session, one_song, tmp_path):
    mb = _online(tmp_path)

    report = release_gaps(session, mb)
    assert {r.release_mbid for r in report.releases} == {ALBUM}  # two of three owned: listed
    assert report.hidden_one_track == 1
    shown = release_gaps(session, mb, one_track=True)
    assert {r.release_mbid for r in shown.releases} == {ALBUM, OST}
    assert shown.hidden_one_track == 0
    # The artist's owned releases are the same kind of list, only narrower: hidden there too.
    assert release_gaps(session, mb, artist="band").hidden_one_track == 1


def test_one_track_hides_neither_a_named_release_nor_a_complete_one(session, one_song, tmp_path):
    mb = _online(tmp_path)
    assert [r.release_mbid for r in release_gaps(session, mb, release_mbids=[OST]).releases] == [OST]
    # The single (one track, owned) is complete, not a release with gaps: --all still lists it.
    report = release_gaps(session, mb, include_complete=True)
    assert _row(report, SINGLE).status == "complete"
    assert report.hidden_one_track == 1  # the soundtrack only


@pytest.mark.parametrize(("target", "mbid_"), [(VerdictTarget.RELEASE, OST), (VerdictTarget.RECORDING, REC4)])
def test_a_release_the_owner_gave_a_verdict_is_not_hidden(session, one_song, tmp_path, target, mbid_):
    set_gap_verdict(session, target, mbid_, Verdict.WANTED)
    report = release_gaps(session, _online(tmp_path))
    assert _row(report, OST) is not None
    assert report.hidden_one_track == 0


def test_a_skipped_one_track_release_is_not_counted_as_hidden(session, one_song, tmp_path):
    set_gap_verdict(session, VerdictTarget.RELEASE, OST, Verdict.SKIP)
    assert release_gaps(session, _online(tmp_path)).hidden_one_track == 0  # the skip hid it, not this rule


def test_merged_release_id_is_read_under_the_id_the_files_carry(session, tmp_path):
    old = mbid(29)
    t = make_track(session, "Song 11")
    _file(session, t, 1, REC1, old, G_ALBUM)  # tagged before MusicBrainz merged `old` into ALBUM
    set_gap_verdict(session, VerdictTarget.RECORDING, REC2, Verdict.SKIP)

    def merged(url: str) -> bytes:
        """The canned server, answering the old id with the release under its new id."""
        return fetch(url.replace(f"release/{old}", f"release/{ALBUM}"))

    mb = MusicBrainz(tmp_path / "mb", fetch=merged, sleep=lambda _s: None)
    row = _row(release_gaps(session, mb, one_track=True), old)
    assert (row.here, row.missing) == (1, 2)
    assert [e.recording_mbid for e in row.entries] == [REC3]


def test_offline_reports_uncached_releases(session, library, tmp_path):
    report = release_gaps(session, MusicBrainz(tmp_path / "mb", offline=True))
    assert report.releases == []
    assert report.uncached == sorted([ALBUM, SINGLE])


# -- artist gaps -------------------------------------------------------------------------------------


def _titles(g) -> list[str]:
    """Titles of the missing release groups."""
    return [r.title for r in g.missing]


def test_discography_is_albums_and_eps_remix_included(session, library, tmp_path):
    g = artist_gaps(session, _online(tmp_path), BAND)

    # Meteora is owned; Reanimation (Album + Remix) and the shared EP count; live, single, compilation do not.
    assert sorted(_titles(g)) == ["Collision Course", "Reanimation"]
    assert (g.shown, g.owned, g.name) == (3, 1, "Band")


def test_other_types_on_request(session, library, tmp_path):
    mb = _online(tmp_path)
    assert "Live in Texas" in _titles(artist_gaps(session, mb, BAND, types=frozenset({"Live"})))
    every = artist_gaps(session, mb, BAND, types=frozenset({"all"}))
    assert sorted(_titles(every)) == [
        "Collision Course",
        "Hits",
        "Live in Texas",
        "Reanimation",
    ]  # Numb is owned


def test_skipped_release_group_hides_its_singles(session, tmp_path):
    t = make_track(session, "Song 11")
    _file(session, t, 1, REC1, ALBUM, G_ALBUM)  # the single Numb is not owned here
    mb = _online(tmp_path)
    assert "Numb" in _titles(artist_gaps(session, mb, BAND, types=frozenset({"single"})))

    set_gap_verdict(session, VerdictTarget.RELEASE_GROUP, G_REMIX, Verdict.SKIP)
    g = artist_gaps(session, mb, BAND, types=frozenset({"single"}))

    assert sorted(_titles(g)) == ["Collision Course"]  # Reanimation skipped, Numb (all on it) hidden
    assert g.hidden_singles == 1
    assert sorted(_titles(artist_gaps(session, mb, BAND, verdict=Verdict.SKIP))) == ["Reanimation"]


def test_artist_from_the_tags(session, library, tmp_path):
    mb = _online(tmp_path)
    assert resolve_artist(session, mb, "BAND") == (BAND, "BAND")
    assert resolve_artist(session, mb, BAND) == (BAND, None)


def test_artist_from_a_search_only_on_the_exact_name(session, tmp_path):
    mb = _online(tmp_path)  # no files: the canned search answers "Band" at full score
    assert resolve_artist(session, mb, "band") == (BAND, "Band")
    with pytest.raises(ArtistNotFoundError, match="no single artist"):
        resolve_artist(session, mb, "Band Of Strangers")
    with pytest.raises(ArtistNotFoundError, match="gaps artist"):
        resolve_artist(session, MusicBrainz(tmp_path / "empty", offline=True), "Nobody")


@pytest.mark.parametrize(
    ("album_artist", "ids"),
    [
        ("Various Artists", VARIOUS),  # a track on a compilation
        ("Band", VARIOUS),  # the band's own name over the compilation's id
        ("Various Artists", JAYZ),  # a compilation tagged with somebody else's id
        ("Band", f"{BAND}/{JAYZ}"),  # ID3v2.3 joins several ids with "/"
    ],
)
def test_artist_is_searched_when_no_file_names_them_alone(session, tmp_path, album_artist, ids):
    _file(session, make_track(session, "x"), 1, REC1, OST, G_OST, album_artist, ids, artist="Band")

    assert resolve_artist(session, _online(tmp_path), "band") == (BAND, "Band")  # the search's spelling


def test_compilation_files_do_not_outvote_the_artists_own(session, tmp_path):
    for n in (1, 2):
        _file(session, make_track(session, f"x{n}"), n, REC1, mbid(40 + n), G_OST, "Jay-Z", VARIOUS)
    _file(session, make_track(session, "y"), 3, REC2, OST, G_OST, "Jay-Z", JAYZ)

    assert resolve_artist(session, _online(tmp_path), "jay-z") == (JAYZ, "jay-z")


def test_artist_of_a_file_without_an_album_artist_is_its_track_artist(session, tmp_path):
    _file(session, make_track(session, "x"), 1, REC1, OST, G_OST, aa=None, aa_ids=JAYZ, artist="Jay-Z")

    assert resolve_artist(session, _online(tmp_path), "jay-z") == (JAYZ, "jay-z")


def test_owned_releases_of_one_of_several_joined_artist_ids(session):
    _file(session, make_track(session, "x"), 1, REC1, OST, G_OST, "Band & Jay-Z", f"{BAND}/{JAYZ}")

    assert owned_releases(holdings(session), JAYZ) == [OST]


# -- gap verdicts in the decisions file ----------------------------------------------------------------


def test_gap_verdicts_round_trip_through_the_mirror(session, tmp_path):
    set_gap_verdict(session, VerdictTarget.RELEASE_GROUP, G_REMIX.upper(), Verdict.SKIP, "not my thing")
    set_gap_verdict(session, VerdictTarget.RECORDING, REC3, Verdict.WANTED)
    doc = export_decisions(session)
    # The document names a gap by its bare (lower-cased) MusicBrainz id.
    verdict_rows: list = doc["verdicts"]  # ty: ignore[invalid-assignment]
    keys = [(v["kind"], v["key"]) for v in verdict_rows]
    assert keys == [("recording", REC3), ("release_group", G_REMIX)]

    session.execute(delete(WantedVerdict))
    path = tmp_path / "decisions.json"
    write_mirror(doc, path)
    import_file(session, path)

    assert gap_verdicts(session, VerdictTarget.RELEASE_GROUP) == {G_REMIX: Verdict.SKIP}
    assert gap_verdicts(session, VerdictTarget.RECORDING) == {REC3: Verdict.WANTED}


def test_gap_verdict_rejects_a_malformed_id_and_a_library_kind(session):
    with pytest.raises(ValueError, match="MusicBrainz id"):
        set_gap_verdict(session, VerdictTarget.RELEASE, "meteora", Verdict.SKIP)
    with pytest.raises(ValueError, match="not a gap"):
        set_gap_verdict(session, VerdictTarget.TRACK, ALBUM, Verdict.SKIP)


def test_track_verdicts_still_read_beside_gap_verdicts(session):
    """A gap key is JSON text, so the jsonb comparisons over every verdict row never fail on it."""
    from airdrome.wanted.verdicts import group_verdicts, set_track_verdict

    t = make_track(session, "A")
    set_gap_verdict(session, VerdictTarget.RELEASE, ALBUM, Verdict.SKIP)
    set_track_verdict(session, t.id, Verdict.WANTED)
    assert group_verdicts(session) == {t.id: Verdict.WANTED}


# -- merged recording ids ----------------------------------------------------------------------------


def _titled(s, n: int, title: str, rec: str, release: str) -> Track:
    """A track with one bound file titled `title`, tagged with recording `rec` from `release`."""
    t = make_track(s, title, album=f"Album {n}")
    s.add(
        TrackFile(
            source_path=Path(f"/music/t{n}.mp3"),
            track=t,
            title=title,
            recording_mbid=rec,
            release_mbid=release,
        )
    )
    s.flush()
    return t


def test_a_merged_recording_id_is_the_same_recording(session, tmp_path):
    """The Madeon / Poliça case: a file tagged before MusicBrainz merged its recording into another."""
    _titled(session, 1, "Song 11", REC1, ALBUM)
    merged = _titled(session, 2, "Song 14", MERGED_REC4, mbid(90))
    _titled(session, 3, "Song 14", mbid(91), mbid(92))  # same title, an id that leads nowhere else (404)

    # Offline and never looked up: no evidence yet, so still missing (the CLI run looks it up).
    offline = release_gaps(session, MusicBrainz(tmp_path / "mb", offline=True), release_mbids=[OST])
    assert offline.uncached == [OST]

    mb = _online(tmp_path)
    (ost,) = release_gaps(session, mb, release_mbids=[OST]).releases
    assert [(e.recording_mbid, e.state, e.track_id) for e in ost.entries] == [
        (REC1, "by_group", ost.entries[0].track_id),
        (REC4, "by_group", merged.id),
    ]
    assert ost.status == "complete_by_group"

    # The lookups are kept: the AI tools (offline) see the same.
    (cached,) = release_gaps(
        session, MusicBrainz(tmp_path / "mb", offline=True), release_mbids=[OST]
    ).releases
    assert cached.missing == 0

    res = build_release_playlist(session, mb, OST)
    assert res.missing == []
    assert _members(session, res.playlist_id)[-1] == merged.id


def test_a_title_alone_never_has_a_recording(session, tmp_path):
    _titled(session, 1, "Song 14", mbid(91), mbid(92))  # same title, not merged into REC4
    (ost,) = release_gaps(session, _online(tmp_path), release_mbids=[OST]).releases
    assert [e.state for e in ost.entries] == ["missing", "missing"]


# -- release as a playlist ---------------------------------------------------------------------------


def _members(s, playlist_id: int) -> list[int]:
    """Track ids of a hub playlist, in order."""
    return list(
        s.scalars(
            select(PlaylistTrack.track_id)
            .where(PlaylistTrack.playlist_id == playlist_id)
            .order_by(PlaylistTrack.position)
        )
    )


def test_release_playlist_plays_each_group_and_reports_the_missing(session, tmp_path):
    mb = _online(tmp_path)
    # Double Edge: the album track, and the soundtrack's shorter edit as its twin (same recording id).
    album = make_track(session, "Double Edge", "Flux", "Blow the Roof")
    edit = make_track(session, "Double Edge", "Flux", "NFS Most Wanted", canon_id=album.id)
    _file(session, album, 1, REC1, mbid(97), mbid(96))
    _file(session, edit, 2, REC1, OST, G_OST)

    first = build_release_playlist(session, mb, OST)
    assert (first.name, first.created, first.tracks) == ("NFS Most Wanted", True, 1)
    assert [t.recording_mbid for t in first.missing] == [REC4]
    assert _members(session, first.playlist_id) == [album.id]  # the canon: its main file plays

    assert build_release_playlist(session, mb, OST).changed is False
    later = make_track(session, "Song 14")
    _file(session, later, 3, REC4, mbid(95), mbid(94))
    again = build_release_playlist(session, mb, OST)
    assert (again.created, again.changed, again.missing) == (False, True, [])
    assert _members(session, again.playlist_id) == [album.id, later.id]


def test_release_playlist_puts_a_track_acquired_later_at_its_tracklist_place(session, tmp_path):
    """#63: Howl, owned after a retag, went to the end in Navidrome; the hub playlist itself is right."""
    mb = _online(tmp_path)
    first, third = make_track(session, "Song 11"), make_track(session, "Song 13")
    _file(session, first, 1, REC1, ALBUM, G_ALBUM)
    _file(session, third, 3, REC3, ALBUM, G_ALBUM)
    res = build_release_playlist(session, mb, ALBUM)
    assert _members(session, res.playlist_id) == [first.id, third.id]

    second = make_track(session, "Song 12")
    _file(session, second, 2, REC2, ALBUM, G_ALBUM)
    assert build_release_playlist(session, mb, ALBUM).changed
    assert _members(session, res.playlist_id) == [first.id, second.id, third.id]


def test_release_playlist_refuses_a_followed_name(session, library, tmp_path):
    from airdrome.cloud.sources import SourcePlaylist
    from airdrome.enums import FollowMode, Source
    from airdrome.playlists.take import follow_playlists

    session.add(SourcePlaylist(provider=Source.SPOTIFY, source_id="meteora", name="Meteora"))
    session.flush()
    follow_playlists(session, "spotify", ["Meteora"], FollowMode.MIRROR)

    with pytest.raises(ValueError, match="followed"):
        build_release_playlist(session, _online(tmp_path), ALBUM)
    assert build_release_playlist(session, _online(tmp_path), ALBUM, name="Meteora (release)").created


def test_release_playlist_refuses_a_name_it_cannot_tell_apart(session, library, tmp_path):
    """Two playlists named "Meteora", or one a followed source feeds under another name: neither is set."""
    from datetime import UTC, datetime

    from airdrome.enums import DecisionOrigin, FollowMode
    from airdrome.models import FollowedPlaylist, Playlist

    session.add_all([Playlist(name="Meteora"), Playlist(name="meteora")])
    session.add(Playlist(name="Loved", source_key="liked"))
    session.add(Playlist(name="Once", source_key="imported once"))  # no follow: an ordinary playlist
    session.add(
        FollowedPlaylist(
            service="spotify",
            name_key="liked",
            name="Liked",
            mode=FollowMode.NEW_ONLY,
            decided_at=datetime.now(UTC),
            origin=DecisionOrigin.CLI,
        )
    )
    session.flush()

    with pytest.raises(ValueError, match="2 playlists are named"):
        build_release_playlist(session, _online(tmp_path), ALBUM)
    with pytest.raises(ValueError, match="followed"):
        build_release_playlist(session, _online(tmp_path), ALBUM, name="Loved")
    assert not build_release_playlist(session, _online(tmp_path), ALBUM, name="Once").created


def test_release_playlist_takes_a_name(session, library, tmp_path):
    res = build_release_playlist(session, _online(tmp_path), ALBUM, name="My Meteora")
    assert res.name == "My Meteora"
    assert _members(session, res.playlist_id) == [library[REC1].id, library[REC2].id]


# -- MCP tools ---------------------------------------------------------------------------------------


@pytest.fixture()
def committed(test_engine, tmp_path, monkeypatch):
    """The test engine for tools that commit; MusicBrainz cache under tmp_path; emptied after."""
    assert test_engine.url.database.endswith("_test")
    monkeypatch.setattr(settings, "musicbrainz_cache_dir", tmp_path / "mb")
    yield test_engine
    names = ", ".join(f'"{t.name}"' for t in AirdromeBase.metadata.sorted_tables)
    with test_engine.begin() as conn:
        conn.execute(text(f"TRUNCATE {names} RESTART IDENTITY CASCADE"))


def _call(engine, name: str, **args) -> dict:
    """Call one tool through the in-memory client and return its structured result."""

    async def go() -> dict:
        async with Client(build_server(engine)) as c:
            return (await c.call_tool(name, args)).structured_content

    return asyncio.run(go())


def _seed(engine) -> None:
    """Commit the Meteora library."""
    with Session(engine) as s:
        t1 = make_track(s, "Song 11", "Band", "Meteora")
        _file(s, t1, 1, REC1, ALBUM, G_ALBUM)
        s.commit()


def test_mcp_reads_only_the_cache(committed, tmp_path):
    _seed(committed)
    assert _call(committed, "release_gaps")["uncached"] == [ALBUM]
    with pytest.raises(ToolError, match="gaps artist"):
        _call(committed, "artist_gaps", artist=BAND)

    _online(tmp_path).release(ALBUM)  # what `airdrome gaps release` would have kept
    _online(tmp_path).release_groups(BAND)
    res = _call(committed, "release_gaps")
    assert (res["uncached"], res["items"], res["hidden_one_track"]) == ([], [], 1)  # one track owned
    res = _call(committed, "release_gaps", one_track=True)
    assert [(r["release_mbid"], r["missing"]) for r in res["items"]] == [(ALBUM, 2)]
    assert res["hidden_one_track"] == 0

    groups = _call(committed, "artist_gaps", artist="Band", limit=1)
    assert (groups["total"], len(groups["missing"]), groups["owned"]) == (2, 1, 1)
    assert groups["next_cursor"] is not None


def test_mcp_set_and_clear_gap_verdicts(committed, tmp_path):
    _seed(committed)
    _online(tmp_path).release_groups(BAND)

    res = _call(committed, "set_verdict", verdict="skip", release_group_mbid=G_REMIX)
    assert res == {"verdict": "skip", "release_group": G_REMIX}
    assert "Reanimation" not in [r["title"] for r in _call(committed, "artist_gaps", artist=BAND)["missing"]]
    with Session(committed) as s:
        assert export_decisions(s)["verdicts"][0]["key"] == G_REMIX  # ty: ignore[not-subscriptable]

    assert _call(committed, "clear_verdict", release_group_mbid=G_REMIX) == {"deleted": 1}
    with pytest.raises(ToolError, match="exactly one target"):
        _call(committed, "set_verdict", verdict="skip", track_id=1, release_mbid=ALBUM)
    with pytest.raises(ToolError, match="one MusicBrainz id"):
        _call(committed, "set_verdict", verdict="skip", release_mbid=ALBUM, recording_mbid=REC3)
    with pytest.raises(ToolError, match="MusicBrainz id"):
        _call(committed, "set_verdict", verdict="skip", release_mbid="meteora")


def test_not_cached_is_what_offline_raises(tmp_path):
    with pytest.raises(NotCachedError):
        MusicBrainz(tmp_path, offline=True).release(ALBUM)
