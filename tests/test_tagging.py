"""The tagging workspace (#66): the edition matcher, re-cuts, hints, and stage → adopt → clean on disk.

MusicBrainz is a canned server behind the real client; audio is synthesized and encoded with ffmpeg in
tmp_path; Picard is a recorder of the argv it would get. Nothing touches the network or the real library.
"""

import io
import json
import shutil
import subprocess
import urllib.error
import urllib.parse
from datetime import UTC, datetime
from pathlib import Path

import pytest
from mutagen.flac import FLAC
from mutagen.id3 import APIC, ID3, TALB, TIT2, TPE1, TPE2, TXXX, UFID
from mutagen.mp4 import MP4
from sqlalchemy import select

from airdrome.cloud.musicbrainz.api import MusicBrainz, Release, ReleaseTrack
from airdrome.conf import settings
from airdrome.enums import Advisory, DecisionOrigin
from airdrome.library.tags import file_md5, read_tags
from airdrome.models import MainFileChoice, TrackFile
from airdrome.tagging.hints import write_hints
from airdrome.tagging.plan import ArtistFile, make_plan, match, title_key
from airdrome.tagging.recut import duration
from airdrome.tagging.workspace import Workspace, adopt, clean, stage

from factories import make_track


def mbid(n: int) -> str:
    """A well-formed MusicBrainz id numbered `n`."""
    return f"00000000-0000-0000-0000-{n:012d}"


# -- the matcher, on plain values ---------------------------------------------------------------------------


def _rel(n: int, tracks: list[tuple[str, float]], date: str = "2000", formats=("CD",), status="Official"):
    """An edition numbered `n` with (title, length) tracks on one disc."""
    rid = mbid(n)
    return Release(
        mbid=rid,
        title=f"Album {n}",
        artist="",
        release_group_mbid=mbid(900),
        primary_type=None,
        secondary_types=(),
        tracks=tuple(
            ReleaseTrack(1, i, t, "", mbid(100 + i), length, f"{rid}-t{i}")
            for i, (t, length) in enumerate(tracks, 1)
        ),
        date=date,
        formats=tuple(formats),
        status=status,
    )


def _f(n: int, name: str, dur: float, codec: str = "mp3", folder: str = "/m/Album") -> ArtistFile:
    """A file numbered `n` in `folder`, titled by its name, `dur` seconds long."""
    return ArtistFile(n, Path(folder) / name, "", dur, None, None, None, codec)


SONGS = [("One", 200.0), ("Two", 180.0), ("Three", 240.0)]


def _files() -> list[ArtistFile]:
    """The three songs as files of the right length."""
    return [_f(i, f"0{i} {t}.mp3", length) for i, (t, length) in enumerate(SONGS, 1)]


def test_title_key_drops_brackets_featuring_and_punctuation():
    assert title_key("Viva La Vida (Remastered 2008) [Live]") == "vivalavida"
    assert title_key("Song feat. Someone") == "song"
    assert title_key("Ünïcode, ok?") == "ünïcodeok"


def test_the_edition_whose_lengths_fit_wins_over_an_earlier_one():
    remaster = _rel(2, [(t, length + 6) for t, length in SONGS], date="1999")
    original = _rel(1, SONGS, date="2005")
    releases, left = match(_files(), [remaster, original])
    assert [r.release_mbid for r in releases] == [mbid(1)]
    assert left == []


def test_equal_fit_goes_to_the_earliest_official_edition():
    late, early = _rel(1, SONGS, date="2010"), _rel(2, SONGS, date="2000")
    bootleg = _rel(3, SONGS, date="1990", status="Promotion")
    (r,), _ = match(_files(), [late, early, bootleg])
    assert r.release_mbid == mbid(2)
    assert set(r.alternatives) == {mbid(1), mbid(3)}
    assert not r.ambiguous


def test_the_files_medium_breaks_a_tie_and_a_full_tie_is_ambiguous():
    cd, digital = _rel(1, SONGS, formats=("CD",)), _rel(2, SONGS, formats=("Digital Media",))
    (r,), _ = match(_files(), [cd, digital])
    assert r.release_mbid == mbid(1)  # mp3: a rip
    aac = [_f(f.id, f.path.name, f.duration or 0, codec="aac") for f in _files()]
    (r,), _ = match(aac, [cd, digital])
    assert r.release_mbid == mbid(2)  # AAC: an iTunes purchase
    (r,), _ = match(_files(), [cd, _rel(3, SONGS, formats=("CD",))])
    assert not r.ambiguous  # same tracklist, another country: one choice to Picard
    bonus_a, bonus_b = _rel(4, [*SONGS, ("Bonus A", 90.0)]), _rel(5, [*SONGS, ("Bonus B", 90.0)])
    (r,), _ = match(_files(), [bonus_a, bonus_b])
    assert r.ambiguous  # equal on every rule, different tracklists: the owner picks


def test_a_date_known_to_the_year_only_comes_after_the_full_date():
    (r,), _ = match(_files(), [_rel(1, SONGS, date="2000"), _rel(2, SONGS, date="2000-07-10")])
    assert r.release_mbid == mbid(2)


def test_the_standard_edition_beats_one_with_bonus_tracks_the_files_lack():
    deluxe = _rel(1, [*SONGS, ("Bonus", 100.0)], date="1999")
    (r,), _ = match(_files(), [deluxe, _rel(2, SONGS, date="2005")])
    assert r.release_mbid == mbid(2)


def test_an_edition_never_takes_another_folders_album_as_bonus_tracks():
    other = [("Yellow", 260.0), ("Shiver", 300.0)]
    files = [
        *_files(),
        *(_f(10 + i, f"{t}.mp3", n, folder="/m/Parachutes") for i, (t, n) in enumerate(other)),
    ]
    thai = _rel(1, [*SONGS, *other], date="2002")  # the album plus the other album's songs as bonus tracks
    releases, left = match(files, [thai, _rel(2, SONGS, date="2002"), _rel(3, other, date="2000")])
    assert sorted(r.release_mbid for r in releases) == [mbid(2), mbid(3)] and left == []


def test_a_bonus_track_takes_the_whole_album_to_the_expanded_edition():
    standard = _rel(1, SONGS, date="2000")
    expanded = _rel(2, [*SONGS, ("Bonus", 100.0)], date="2023")
    files = [*_files(), _f(4, "04 Bonus.mp3", 100.0)]
    (r,), left = match(files, [standard, expanded])
    assert (r.release_mbid, len(r.entries), left) == (mbid(2), 4, [])


def test_duplicates_share_a_track_and_strays_in_other_folders_are_placed():
    single = _rel(2, [("Two", 180.0)], date="1999")
    files = [*_files(), _f(4, "Two.mp3", 180.5, folder="/m/Downloads"), _f(5, "Unknown.mp3", 50.0)]
    releases, left = match(files, [_rel(1, SONGS), single])
    (album,) = releases  # the album explains the stray too, so the single is never needed
    assert sorted((e.position, e.file_id) for e in album.entries) == [(1, 1), (2, 2), (2, 4), (3, 3)]
    assert [f.id for f in left] == [5]


def test_neighbours_whose_differences_sum_to_zero_are_a_re_cut():
    edition = _rel(1, [("One", 200.0), ("Two", 200.0), ("Three", 200.0), ("Four", 200.0)])
    files = [
        _f(1, "01 One.mp3", 190.0),  # +10
        _f(2, "02 Two.mp3", 215.0),  # -15, running -5
        _f(3, "03 Three.mp3", 195.0),  # +5, running 0: the run closes
        _f(4, "04 Four.mp3", 200.0),  # well cut
    ]
    (r,), left = match(files, [edition])
    assert left == []
    assert [(e.position, e.recut) for e in r.entries] == [(1, 1), (2, 1), (3, 1), (4, None)]
    assert r.recuts == 3


def test_a_run_that_never_closes_explains_nothing():
    edition = _rel(1, [("One", 200.0), ("Two", 200.0)])
    files = [_f(1, "01 One.mp3", 190.0), _f(2, "02 Two.mp3", 230.0)]
    releases, left = match(files, [edition])
    assert releases == [] and len(left) == 2


# -- hints ----------------------------------------------------------------------------------------------


def _encode(src: Path, dst: Path, *args: str) -> Path:
    """Encode `src` (a wav) to `dst` with ffmpeg, extra input options in `args`."""
    subprocess.run(["ffmpeg", "-v", "error", "-y", *args, "-i", str(src), str(dst)], check=True)
    return dst


@pytest.fixture(scope="module")
def tone(tmp_path_factory) -> Path:
    """A 24 s seeded chord sequence (wav): the audio every test cuts from."""
    from conftest import write_wav

    return write_wav(tmp_path_factory.mktemp("tone") / "tone.wav", seed=7, seconds=24, rate=22050)


@pytest.mark.parametrize("ext", ["mp3", "flac", "m4a"])
def test_hints_are_written_in_each_container(tmp_path, tone, ext):
    f = _encode(tone, tmp_path / f"a.{ext}", "-t", "2")
    write_hints(f, mbid(1), mbid(2))
    if ext == "mp3":
        tags = ID3(f)
        got = (tags["TXXX:MusicBrainz Album Id"].text[0], tags["TXXX:MusicBrainz Release Track Id"].text[0])
    elif ext == "flac":
        tags = FLAC(f)
        got = (tags["musicbrainz_albumid"][0], tags["musicbrainz_releasetrackid"][0])
    else:
        tags = MP4(f)
        got = tuple(
            bytes(tags[f"----:com.apple.iTunes:MusicBrainz {k}"][0]).decode()
            for k in ("Album Id", "Release Track Id")
        )
    assert got == (mbid(1), mbid(2))
    assert read_tags(f).release_mbid == mbid(1)  # what airdrome reads back is the same tag


# -- the workspace, end to end ------------------------------------------------------------------------


ART, REL, RG = mbid(1), mbid(21), mbid(31)
LENGTHS = (8.0, 8.0, 8.0)


def _canned(url: str) -> bytes:
    """MusicBrainz for one artist with one album of three 8 s tracks on CD."""
    parsed = urllib.parse.urlsplit(url)
    path = parsed.path.removeprefix("/ws/2/")
    q = {k: v[0] for k, v in urllib.parse.parse_qs(parsed.query).items()}
    if path == f"artist/{ART}":
        body: dict = {"id": ART, "name": "Band"}
    elif path == "release-group" and q.get("artist") == ART:
        groups = [{"id": RG, "title": "Album", "primary-type": "Album", "secondary-types": []}]
        body = {"release-groups": groups, "release-group-count": 1}
    elif path == "release" and q.get("release-group") == RG:
        tracks = [
            {
                "id": mbid(40 + i),
                "position": i,
                "title": t,
                "length": int(1000 * L),
                "recording": {"id": mbid(50 + i)},
            }
            for i, (t, L) in enumerate(zip(("One", "Two", "Three"), LENGTHS, strict=True), 1)
        ]
        release = {
            "id": REL,
            "title": "Album",
            "date": "2001",
            "status": "Official",
            "media": [{"position": 1, "format": "CD", "tracks": tracks}],
        }
        body = {"releases": [release], "release-count": 1}
    else:
        raise urllib.error.HTTPError(url, 404, "not found", {}, io.BytesIO(b""))  # ty: ignore[invalid-argument-type]
    return json.dumps(body).encode()


@pytest.fixture()
def lib(session, tmp_path, monkeypatch, tone):
    """Three mp3 sources of 'Band — Album', the first two cut at the wrong place (6 s + 10 s), in the DB.

    Each source has a library copy, and the first carries the owner's main file choice.
    """
    monkeypatch.setattr(settings, "library_dir", tmp_path / "library")
    monkeypatch.setattr(settings, "musicbrainz_cache_dir", tmp_path / "mb")
    monkeypatch.setattr(settings, "picard_bin", "picard")
    src = tmp_path / "src" / "Band" / "Album"
    src.mkdir(parents=True)
    cuts = [("01 One.mp3", 0, 6), ("02 Two.mp3", 6, 10), ("03 Three.mp3", 16, 8)]
    rows = []
    for name, start, length in cuts:
        p = _encode(tone, src / name, "-ss", str(start), "-t", str(length))
        tags = ID3()
        tags.add(TIT2(encoding=3, text=[name[3:-4]]))
        tags.add(TPE1(encoding=3, text=["Band"]))
        tags.add(TPE2(encoding=3, text=["Band"]))
        tags.add(TALB(encoding=3, text=["Album"]))
        # Cover art and the explicit marking: what ffmpeg's own metadata mapping would drop in a re-cut.
        tags.add(APIC(encoding=3, mime="image/png", type=3, desc="cover", data=b"\x89PNG fake"))
        tags.add(TXXX(encoding=3, desc="ITUNESADVISORY", text=["1"]))
        tags.save(p)
        lib_rel = Path("Library") / "Band" / name
        (settings.library_dir / lib_rel).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(p, settings.library_dir / lib_rel)
        f = TrackFile(source_path=p, library_path=lib_rel, track=make_track(session, name[3:-4], "Band"))
        f.enrich()
        session.add(f)
        rows.append(f)
    session.add(
        MainFileChoice(
            content_hash=rows[0].content_hash,
            decided_at=datetime(2026, 1, 1, tzinfo=UTC),
            origin=DecisionOrigin.MCP,
        )
    )
    session.flush()
    return rows


def _online(tmp_path: Path) -> MusicBrainz:
    """The real client over the canned server."""
    return MusicBrainz(tmp_path / "mb", fetch=_canned, sleep=lambda _s: None)


def _offline() -> MusicBrainz:
    """The cache-only client, as `tag plan` and the MCP tools use it."""
    return MusicBrainz(settings.musicbrainz_cache, offline=True)


def _save_in_picard(path: Path, n: int) -> None:
    """What Picard's Save adds: the recording id (UFID) and the release id."""
    tags = ID3(path)
    tags.add(UFID(owner="http://musicbrainz.org", data=mbid(50 + n).encode()))
    tags.save(path)


def test_plan_is_offline_after_fetch_and_finds_the_wrong_cut(session, lib, tmp_path):
    with pytest.raises(Exception, match="not fetched"):
        make_plan(session, _offline(), ART)
    make_plan(session, _online(tmp_path), ART)  # `tag fetch`
    plan = make_plan(session, _offline(), ART)
    (r,) = plan.releases
    assert (plan.artist, r.release_mbid, plan.unmatched) == ("Band", REL, [])
    assert [(e.position, e.recut) for e in r.entries] == [(1, 1), (2, 1), (3, None)]


def test_stage_adopt_clean(session, lib, tmp_path):
    make_plan(session, _online(tmp_path), ART)
    plan = make_plan(session, _offline(), ART)
    origins = [f.content_hash for f in lib]
    sent: list[list[str]] = []
    report = stage(plan, spawn=lambda argv, **kw: sent.append(argv))

    ws = Workspace(settings.tagging_dir / "Band")
    m = ws.load()
    assert m is not None and (report.staged, report.recut) == (3, 2)
    assert [file_md5(f.source_path) for f in lib] == origins  # the sources were only read
    work = [ws.work / e.work for e in m.entries]
    assert [round(duration(p)) for p in work] == [8, 8, 8]  # the wrong cut is re-cut at the CD's lengths
    assert [read_tags(p).release_mbid for p in work] == [REL] * 3
    # The re-cut files keep each source's whole tag block: cover art and the explicit marking too.
    assert [read_tags(p).advisory for p in work] == [Advisory.EXPLICIT] * 3
    assert all(ID3(p).getall("APIC") for p in work)
    assert sent == [["picard", "-e", "LOAD", f"mbid://release/{REL}", *map(str, work)]]

    for n, p in enumerate(work[:2], 1):  # the owner saves two in Picard; the third stays as staged
        _save_in_picard(p, n)
    res = adopt(session, ws)
    assert (len(res.adopted), res.not_saved) == (2, 1)
    for f, origin, p in zip(lib[:2], origins, work, strict=False):
        assert read_tags(f.source_path).recording_mbid is not None
        assert f.content_hash == file_md5(f.source_path) != origin  # re-read
        assert file_md5(settings.library_dir / f.library_path) == f.content_hash  # library copy refreshed
        assert not p.exists()
    kept = sorted(ws.replaced.iterdir())
    assert [file_md5(p) for p in kept] == origins[:2]  # the originals, verified, beside the manifest
    # The owner's main choice followed the re-cut file, though its audio changed.
    assert session.scalars(select(MainFileChoice.content_hash)).all() == [lib[0].content_hash]

    res = clean(session, ws)
    assert (len(res.deleted), res.unproven) == (2, [])
    assert list(ws.replaced.iterdir()) == []
    assert clean(session, ws).deleted == []  # once


def test_clean_keeps_an_original_airdrome_has_not_re_read(session, lib, tmp_path):
    make_plan(session, _online(tmp_path), ART)
    stage(make_plan(session, _offline(), ART), open_picard=False)
    ws = Workspace(settings.tagging_dir / "Band")
    m = ws.load()
    assert m is not None
    _save_in_picard(ws.work / m.entries[2].work, 3)
    adopt(session, ws)
    lib[2].content_hash = "stale"  # as if the DB had been rebuilt from the old files since
    res = clean(session, ws)
    assert res.deleted == [] and "enrich" in res.unproven[0][1]
    assert len(list(ws.replaced.iterdir())) == 1


def test_adopt_leaves_a_source_changed_since_staging(session, lib, tmp_path):
    make_plan(session, _online(tmp_path), ART)
    stage(make_plan(session, _offline(), ART), open_picard=False)
    ws = Workspace(settings.tagging_dir / "Band")
    m = ws.load()
    assert m is not None
    p = ws.work / m.entries[2].work
    _save_in_picard(p, 3)
    src = lib[2].source_path
    with src.open("ab") as fh:
        fh.write(b"\0" * 16)  # someone else touched the source
    changed = file_md5(src)
    res = adopt(session, ws)
    assert res.changed == [str(src)] and res.adopted == []
    assert file_md5(src) == changed and p.exists()


def test_a_copy_picard_renamed_is_found_by_its_audio(session, lib, tmp_path):
    make_plan(session, _online(tmp_path), ART)
    stage(make_plan(session, _offline(), ART), open_picard=False)
    ws = Workspace(settings.tagging_dir / "Band")
    m = ws.load()
    assert m is not None
    p = ws.work / m.entries[2].work
    _save_in_picard(p, 3)
    p.rename(p.with_name("Band - Three.mp3"))
    res = adopt(session, ws)
    assert res.adopted == [str(lib[2].source_path)]


def test_dry_runs_write_nothing(session, lib, tmp_path):
    make_plan(session, _online(tmp_path), ART)
    plan = make_plan(session, _offline(), ART)
    assert stage(plan, dry_run=True).staged == 3
    assert not settings.tagging_dir.exists()
    stage(plan, open_picard=False)
    ws = Workspace(settings.tagging_dir / "Band")
    m = ws.load()
    assert m is not None
    p = ws.work / m.entries[2].work
    _save_in_picard(p, 3)
    before = file_md5(lib[2].source_path)
    res = adopt(session, ws, dry_run=True)
    assert len(res.adopted) == 1 and file_md5(lib[2].source_path) == before and p.exists()
    m = ws.load()
    assert m is not None and all(e.open for e in m.entries)


def test_stage_again_leaves_open_entries_alone(session, lib, tmp_path):
    make_plan(session, _online(tmp_path), ART)
    plan = make_plan(session, _offline(), ART)
    stage(plan, open_picard=False)
    again = stage(plan, open_picard=False)
    assert (again.staged, again.already_open) == (0, 3)


# -- MCP tools ----------------------------------------------------------------------------------------------


@pytest.fixture()
def committed(test_engine, tmp_path, monkeypatch, tone):
    """The test engine with the three sources committed; library, mirror and cache under tmp_path."""
    from sqlalchemy import text
    from sqlalchemy.orm import Session

    from airdrome.models import AirdromeBase

    assert test_engine.url.database.endswith("_test")
    monkeypatch.setattr(settings, "library_dir", tmp_path / "library")
    monkeypatch.setattr(settings, "musicbrainz_cache_dir", tmp_path / "mb")
    monkeypatch.setattr(settings, "decisions_filepath", tmp_path / "decisions.json")
    src = tmp_path / "src"
    src.mkdir()
    with Session(test_engine) as s:
        for name, start in (("01 One.mp3", 0), ("02 Two.mp3", 8), ("03 Three.mp3", 16)):
            p = _encode(tone, src / name, "-ss", str(start), "-t", "8")
            tags = ID3()
            tags.add(TIT2(encoding=3, text=[name[3:-4]]))
            tags.add(TPE2(encoding=3, text=["Band"]))
            tags.save(p)
            f = TrackFile(source_path=p, track=make_track(s, name[3:-4], "Band"))
            f.enrich()
            s.add(f)
        s.commit()
    yield test_engine
    names = ", ".join(f'"{t.name}"' for t in AirdromeBase.metadata.sorted_tables)
    with test_engine.begin() as conn:
        conn.execute(text(f"TRUNCATE {names} RESTART IDENTITY CASCADE"))


def _call(engine, name: str, **args) -> dict:
    """Call one tool through the in-memory client and return its structured result."""
    import asyncio

    from fastmcp import Client

    from airdrome.mcpserver.server import build_server

    async def go() -> dict:
        async with Client(build_server(engine)) as c:
            return (await c.call_tool(name, args)).structured_content

    return asyncio.run(go())


def test_mcp_tools_plan_stage_and_adopt_offline(committed, tmp_path):
    from fastmcp.exceptions import ToolError

    with pytest.raises(ToolError, match="tag fetch"):
        _call(committed, "tagging_plan", artist=ART)
    _online(tmp_path).release_group_releases(RG)  # what `airdrome tag fetch` keeps
    _online(tmp_path).release_groups(ART)
    _online(tmp_path).artist_name(ART)

    plan = _call(committed, "tagging_plan", artist=ART)
    (r,) = plan["releases"]
    assert (r["release_mbid"], len(r["entries"]), r["tagged"], plan["uncached"]) == (REL, 3, False, [])

    staged = _call(committed, "tagging_stage", artist=ART, open_picard=False)
    assert staged["staged"] == 3 and staged["picard"] == []
    ws = Workspace(settings.tagging_dir / "Band")
    m = ws.load()
    assert m is not None
    _save_in_picard(ws.work / m.entries[0].work, 1)

    res = _call(committed, "tagging_adopt", artist="Band")
    assert (len(res["adopted"]), res["not_saved"]) == (1, 2)
    assert res["enrich"]["updated"] == 1


# -- the CLI ----------------------------------------------------------------------------------------------


def test_cli_plan_stage_adopt_clean_and_their_dry_runs(session, lib, tmp_path, monkeypatch):
    from typer.testing import CliRunner

    from airdrome.terminal.app import app

    monkeypatch.setattr("airdrome.terminal.app.upgrade_to_head", lambda: None)
    monkeypatch.setattr("airdrome.terminal.app.Session", lambda *a, **k: session)
    monkeypatch.setattr(settings, "decisions_filepath", tmp_path / "decisions.json")
    monkeypatch.setattr("airdrome.terminal.tag.MusicBrainz", lambda *a, **k: _online(tmp_path))

    def cli(*args: str) -> str:
        res = CliRunner().invoke(app, list(args))
        assert res.exit_code == 0, res.output
        return res.output

    src = lib[2].source_path  # read now: the CLI's close hook detaches the session's objects
    assert "1 release groups kept" in cli("tag", "fetch", ART)
    assert "re-cut #1" in cli("tag", "plan", ART)
    assert "would stage 3 files (2 re-cut)" in cli("tag", "stage", ART, "--no-picard", "-n")
    assert not settings.tagging_dir.exists()
    assert "staged 3 files (2 re-cut)" in cli("tag", "stage", ART, "--no-picard")
    ws = Workspace(settings.tagging_dir / "Band")
    m = ws.load()
    assert m is not None
    _save_in_picard(ws.work / m.entries[2].work, 3)
    before = file_md5(src)
    assert "would adopt 1 files" in cli("tag", "adopt", "Band", "-n")
    assert file_md5(src) == before
    assert "adopted 1 files, 2 not saved" in cli("tag", "adopt", "Band")
    assert "would delete 1" in cli("tag", "clean", "Band", "-n")
    assert "deleted 1 replaced originals" in cli("tag", "clean", "Band")


def test_a_re_cut_is_mp3_only(tmp_path, tone):
    from airdrome.tagging.recut import RecutError, recut

    a, b = (_encode(tone, tmp_path / f"{n}.flac", "-t", "2") for n in "ab")
    with pytest.raises(RecutError, match="MP3 only"):
        recut([a, b], [2.0, 2.0], [tmp_path / "x.flac", tmp_path / "y.flac"])


def test_adopt_again_finishes_a_re_read_that_rolled_back(session, lib, tmp_path):
    make_plan(session, _online(tmp_path), ART)
    stage(make_plan(session, _offline(), ART), open_picard=False)
    ws = Workspace(settings.tagging_dir / "Band")
    m = ws.load()
    assert m is not None
    origin = lib[0].content_hash
    _save_in_picard(ws.work / m.entries[0].work, 1)
    savepoint = session.begin_nested()
    adopt(session, ws)
    savepoint.rollback()  # the files are replaced, the database is not: as a failed commit leaves it
    assert lib[0].content_hash == origin
    res = adopt(session, ws)
    assert (res.resumed, res.adopted) == (1, [])
    assert lib[0].content_hash == file_md5(lib[0].source_path) != origin
    assert session.scalars(select(MainFileChoice.content_hash)).all() == [lib[0].content_hash]


def test_fit_is_the_mean_gap_so_one_odd_track_does_not_hand_it_to_a_re_issue():
    # The original lists one track 2.6 s off and the rest exactly; the re-issue is ~1.5 s off on every track.
    original = _rel(1, [("One", 200.0), ("Two", 180.0), ("Three", 242.6)], date="2000-07-10")
    reissue = _rel(2, [("One", 201.5), ("Two", 181.6), ("Three", 241.1)], date="2000")
    (r,), _ = match(_files(), [reissue, original])
    assert r.release_mbid == mbid(1)


def test_a_title_on_the_folders_edition_goes_there_with_its_gap_shown():
    files = [*_files(), _f(4, "04 Four.mp3", 306.0)]  # a hidden track makes it 6 s longer than listed
    (r,), left = match(files, [_rel(1, [*SONGS, ("Four", 300.0)])])
    assert left == [] and [e.diff for e in r.entries if e.file_id == 4] == [-6.0]


def test_a_lone_album_track_is_proposed_on_its_album_not_the_single():
    from dataclasses import replace

    album = replace(_rel(1, SONGS, date="2001"), primary_type="Album")
    single = replace(_rel(2, [("Two", 180.0)], date="2000"), primary_type="Single")
    (r,), _ = match([_f(1, "02 Two.mp3", 180.0)], [single, album])
    assert r.release_mbid == mbid(1)
