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
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

import pytest
from mutagen.flac import FLAC
from mutagen.id3 import APIC, ID3, TALB, TIT2, TPE1, TPE2, TXXX, UFID
from mutagen.mp4 import MP4
from sqlalchemy import select

from airdrome.cloud.musicbrainz.api import (
    MusicBrainz,
    NotCachedError,
    NotFoundError,
    Release,
    ReleaseGroup,
    ReleaseTrack,
)
from airdrome.conf import settings
from airdrome.enums import Advisory, DecisionOrigin
from airdrome.library.tags import file_md5, read_tags
from airdrome.models import MainFileChoice, TrackFile
from airdrome.tagging.hints import write_hints
from airdrome.tagging.plan import (
    ArtistFile,
    Editions,
    Fit,
    Plan,
    Tagged,
    Why,
    WhyUnmatched,
    artist_files,
    judge,
    make_plan,
    match,
    tagged_editions,
    title_key,
    why_unmatched,
)
from airdrome.tagging.recut import duration
from airdrome.tagging.workspace import Workspace, WorkspaceError, adopt, clean, stage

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


def test_adopting_a_file_removed_since_staging_keeps_its_row_and_choice_current(session, lib, tmp_path):
    """Its source is replaced like any other's, so an undo must find the row and the choice following."""
    make_plan(session, _online(tmp_path), ART)
    stage(make_plan(session, _offline(), ART), open_picard=False)
    ws = Workspace(settings.tagging_dir / "Band")
    m = ws.load()
    assert m is not None
    _save_in_picard(ws.work / m.entries[0].work, 1)
    lib[0].removed = True
    session.flush()

    adopt(session, ws)

    assert lib[0].content_hash == file_md5(lib[0].source_path) == ws.load().entries[0].new_hash
    assert session.scalars(select(MainFileChoice.content_hash)).all() == [lib[0].content_hash]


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
    assert (r["outcome"], "verdict" in r) == ("proposed", False)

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

    album = replace(_rel(1, SONGS, date="2001"), primary_type="Album")
    single = replace(_rel(2, [("Two", 180.0)], date="2000"), primary_type="Single")
    (r,), _ = match([_f(1, "02 Two.mp3", 180.0)], [single, album])
    assert r.release_mbid == mbid(1)


# -- editions the files are already tagged from (#69) -------------------------------------------------------


def _tagged(files: list[ArtistFile], own: Release) -> list[ArtistFile]:
    """The files as tagged from `own`."""

    return [replace(f, release_mbid=own.mbid, release_group_mbid=own.release_group_mbid) for f in files]


def _judged(own: Release, rivals: list[Release], files: list[ArtistFile]):
    """The outcome for `own` over the files tagged from it, as the plan shows it."""
    return judge(Tagged(own, rivals, _tagged(files, own))).planned()


def _shifted(n: int, by: float, **kw) -> Release:
    """An edition numbered `n` with every song `by` seconds longer than the files."""
    return _rel(n, [(t, length + by) for t, length in SONGS], **kw)


def test_a_tagged_edition_is_kept_though_the_matcher_would_take_another():
    own, original = _rel(1, SONGS, date="2010"), _rel(2, SONGS, date="2000")
    assert match(_files(), [own, original])[0][0].release_mbid == original.mbid  # what used to be proposed
    r = _judged(own, [original], _files())
    assert (r.release_mbid, r.outcome, r.tagged, r.rival, r.misfits) == (own.mbid, "kept", True, None, [])
    assert r.fit == Fit(3, 0.0)


@pytest.mark.parametrize(
    ("own_off", "other_off", "outcome"),
    [
        (0.9, 0.0, "kept"),  # within a second: as good as any
        (1.5, 1.2, "kept"),  # the other is closer, not clearly
        (1.5, 1.0, "review"),  # half a second closer
    ],
)
def test_another_edition_must_fit_clearly_closer(own_off, other_off, outcome):
    r = _judged(_shifted(1, own_off), [_shifted(2, other_off)], _files())
    assert r.outcome == outcome


def test_an_edition_that_explains_more_files_goes_to_review_with_both_fits():
    own, full = _rel(1, SONGS[:2]), _rel(2, SONGS)
    r = _judged(own, [full], _files())
    assert r.rival is not None and (r.outcome, r.tagged, r.rival.release_mbid) == ("review", False, full.mbid)
    assert (r.fit, r.rival.fit) == (Fit(2, 0.0), Fit(3, 0.0))
    assert (r.misfits, len(r.rival.entries)) == (["/m/Album/03 Three.mp3"], 3)


def test_files_no_edition_explains_stay_on_the_tagged_one_and_are_listed():
    files = [*_files(), _f(4, "04 Four.mp3", 306.0), _f(5, "05 Unknown.mp3", 50.0)]
    songs = [*SONGS, ("Four", 300.0)]
    r = _judged(_rel(1, songs), [_rel(2, songs)], files)
    assert (r.outcome, r.tagged, len(r.entries)) == ("kept", True, 4)
    assert r.misfits == ["/m/Album/04 Four.mp3", "/m/Album/05 Unknown.mp3"]


def test_a_track_listed_without_a_length_is_no_evidence_against_the_tagged_edition():

    own = _rel(1, SONGS)
    own = replace(own, tracks=tuple(replace(t, length=None) for t in own.tracks))
    r = _judged(own, [_rel(2, SONGS)], _files())
    assert (r.outcome, r.fit, r.misfits) == ("kept", Fit(3, None), [])


def test_a_kept_album_is_re_cut_only_when_a_file_does_not_fit_its_own_edition():
    own = _rel(1, SONGS)
    close = [_f(1, "01 One.mp3", 198.0), _f(2, "02 Two.mp3", 182.0), _f(3, "03 Three.mp3", 240.0)]
    assert _judged(own, [], close).recuts == 0
    wrong = [_f(1, "01 One.mp3", 190.0), _f(2, "02 Two.mp3", 190.0), _f(3, "03 Three.mp3", 240.0)]
    r = _judged(own, [], wrong)
    assert (r.outcome, r.recuts, r.tagged, r.misfits) == ("kept", 2, False, [])
    # An edition the files fit as they are beats one that needs them cut again.
    uncut = _rel(2, [("One", 190.0), ("Two", 190.0), ("Three", 240.0)])
    assert _judged(own, [uncut], wrong).outcome == "review"


def test_an_untagged_file_joins_the_edition_its_folder_is_tagged_from():
    own, original = _rel(1, SONGS, date="2010"), _rel(2, SONGS, date="2000")
    elsewhere = _rel(3, SONGS, date="1999")
    files = _files()
    picks = [
        judge(Tagged(elsewhere, [], _tagged([_f(9, "01 One.mp3", 200.0, folder="/m/Other")], elsewhere))),
        judge(Tagged(own, [original], _tagged(files[:2], own))),
    ]
    releases, left = match([files[2]], [own, original, elsewhere], picks)
    r = next(r for r in releases if r.release_mbid == own.mbid)
    assert (left, len(releases)) == ([], 2)
    assert [(e.file_id, e.tagged) for e in r.entries] == [(1, True), (2, True), (3, False)]
    assert (r.outcome, r.tagged) == ("kept", False)  # the new file needs tagging


class _Kept:
    """The MusicBrainz client as `tagged_editions` uses it: the release lookups kept, by the id asked."""

    def __init__(self, lookups: dict[str, Release], gone: tuple[str, ...] = ()) -> None:
        self.lookups, self.gone = lookups, gone

    def release(self, rid: str) -> Release:
        """The kept release, else not found or not kept."""
        if rid in self.gone:
            raise NotFoundError(rid)
        if rid not in self.lookups:
            raise NotCachedError(rid)
        return self.lookups[rid]


def test_merged_groupless_and_unreadable_release_ids():

    own, other = _rel(1, SONGS), _rel(2, SONGS)
    bootleg = _rel(3, SONGS, status="Bootleg")
    merged, gone, unfetched = mbid(71), mbid(72), mbid(73)
    one, two, three = _files()
    files = [
        replace(one, release_mbid=own.mbid),  # no release group in the tags
        replace(two, release_mbid=merged, release_group_mbid=mbid(900)),  # merged into `own`
        replace(three, release_mbid=gone),
        replace(three, id=4, release_mbid=unfetched, release_group_mbid=mbid(900)),
        replace(three, id=5, release_mbid=bootleg.mbid, release_group_mbid=mbid(900)),
        replace(three, id=6),  # no edition in its tags: not read here
    ]
    mb = _Kept({own.mbid: own, merged: own}, gone=(gone,))
    group = {mbid(900): [own, other, bootleg]}
    tagged, unreadable = tagged_editions(mb, files, lambda g: group.get(g, []))  # ty: ignore[invalid-argument-type]
    assert [(t.own.mbid, [f.id for f in t.files]) for t in tagged] == [
        (own.mbid, [1, 2]),
        (bootleg.mbid, [5]),
    ]
    assert tagged[0].rivals == [other]  # a bootleg is never offered; a file tagged from one is still compared
    assert {rid: [f.id for f in fs] for rid, fs in unreadable.items()} == {gone: [3], unfetched: [4]}


def _plan_of(*releases) -> Plan:
    """A plan holding `releases`."""
    return Plan("Band", ART, 3, list(releases), [], [], [], 1)


def test_stage_takes_what_needs_work_and_a_review_only_by_name(tmp_path):
    own, full = _rel(1, SONGS[:2]), _rel(2, SONGS)
    review = _plan_of(_judged(own, [full], _files()))
    ws = Workspace(tmp_path / "ws")

    def staged(plan: Plan, **kw) -> tuple[int, int, int]:
        """Files a dry stage takes, and the editions it skips as tagged and as under review."""
        r = stage(plan, dry_run=True, workspace=ws, **kw)
        return r.staged, r.tagged, r.review

    assert staged(review) == staged(review, include_tagged=True) == (0, 0, 1)
    assert staged(review, releases={full.mbid}) == (3, 0, 0)
    assert staged(review, releases={own.mbid}) == (2, 0, 0)
    with pytest.raises(WorkspaceError, match="name one"):
        staged(review, releases={own.mbid, full.mbid})

    kept = _plan_of(_judged(full, [own], _files()))
    assert staged(kept) == (0, 1, 0)
    assert staged(kept, include_tagged=True) == (3, 0, 0)
    joined, _ = match([_files()[2]], [full], [judge(Tagged(full, [], _tagged(_files()[:2], full)))])
    assert staged(_plan_of(*joined)) == (1, 0, 0)  # only the new file


def test_plan_of_tagged_files_compares_them_and_names_what_it_cannot(session, lib, tmp_path):
    lib[2].release_mbid, lib[2].release_group_mbid = REL, RG  # fits: 8 s on an 8 s track
    lib[1].release_mbid = mbid(99)  # MusicBrainz does not know it: the canned server answers 404
    lib[0].release_mbid = mbid(99)
    session.flush()
    make_plan(session, _online(tmp_path), ART)  # `tag fetch` survives the 404
    plan = make_plan(session, _offline(), ART)
    (r,) = plan.releases
    assert (r.release_mbid, r.outcome, r.tagged, plan.unmatched) == (REL, "kept", True, [])
    assert plan.uncompared == {mbid(99): [str(lib[0].source_path), str(lib[1].source_path)]}


def test_cli_shows_both_sides_of_a_review(capsys):
    from airdrome.terminal.tag import _print_plan

    own, full = _rel(1, SONGS[:2]), _rel(2, SONGS)
    _print_plan(_plan_of(_judged(own, [full], _files())))
    out = " ".join(capsys.readouterr().out.split())
    assert "tagged 2/3 files fit, mean gap 0.0s" in out and "better 3/3 files fit, mean gap 0.0s" in out
    assert own.mbid in out and full.mbid in out


# -- explicit and clean editions (#110) ---------------------------------------------------------------------


def _marked(n: int, mark: Advisory | None, date: str = "2000") -> Release:
    """An edition numbered `n` whose tracks all carry `mark`, on recordings of its own."""
    r = _rel(n, SONGS, date=date)
    return replace(
        r,
        tracks=tuple(replace(t, recording_mbid=mbid(n * 1000 + t.position), advisory=mark) for t in r.tracks),
    )


def _as(files: list[ArtistFile], mark: Advisory | None) -> list[ArtistFile]:
    """The files marked `mark`."""
    return [replace(f, advisory=mark) for f in files]


@pytest.mark.parametrize(("mark", "other"), [("explicit", "clean"), ("clean", "explicit")])
def test_a_marked_file_never_goes_onto_the_opposite_mark(mark, other):
    mine, theirs = _marked(1, Advisory(mark), date="2005"), _marked(2, Advisory(other), date="2000")
    (r,), left = match(_as(_files(), Advisory(mark)), [theirs, mine])
    assert (r.release_mbid, r.ambiguous, r.rival, left) == (mine.mbid, False, None, [])
    # Not even by its recording id, and not when no other edition has the song.
    tagged = [
        replace(f, recording_mbid=t.recording_mbid)
        for f, t in zip(_as(_files(), Advisory(mark)), theirs.tracks, strict=True)
    ]
    releases, left = match(tagged, [theirs])
    assert (releases, len(left)) == ([], 3)


def test_a_marked_file_prefers_the_track_marked_as_it_is():
    plain, clean_ed = _marked(1, None, date="2000"), _marked(2, Advisory.CLEAN, date="2005")
    (r,), _ = match(_as(_files(), Advisory.CLEAN), [plain, clean_ed])
    assert r.release_mbid == clean_ed.mbid


@pytest.mark.parametrize("other", [Advisory.EXPLICIT, None])
def test_an_unmarked_file_with_an_explicit_and_a_clean_edition_is_ambiguous(other):
    first, clean_ed = _marked(1, other, date="2000"), _marked(2, Advisory.CLEAN, date="2005")
    (r,), _ = match(_files(), [clean_ed, first])
    assert r.rival is not None
    assert (r.release_mbid, r.ambiguous, r.rival.release_mbid) == (first.mbid, True, clean_ed.mbid)
    assert [e.file_id for e in r.rival.entries] == [1, 2, 3]
    # A recording both editions share is the same choice either way.
    shared = replace(clean_ed, tracks=tuple(replace(t, advisory=Advisory.CLEAN) for t in first.tracks))
    (r,), _ = match(_files(), [shared, first])
    assert (r.ambiguous, r.rival) == (False, None)


def test_marked_siblings_and_the_folders_tagged_edition_settle_the_unmarked():
    explicit, clean_ed = _marked(1, Advisory.EXPLICIT), _marked(2, Advisory.CLEAN)
    one, two, three = _files()
    (r,), _ = match([replace(one, advisory=Advisory.EXPLICIT), two, three], [clean_ed, explicit])
    assert (r.release_mbid, r.ambiguous, len(r.entries)) == (explicit.mbid, False, 3)
    kept = judge(Tagged(clean_ed, [explicit], _tagged([one, two], clean_ed)))
    (r,), _ = match([three], [clean_ed, explicit], [kept])
    assert (r.release_mbid, r.outcome, r.ambiguous) == (clean_ed.mbid, "kept", False)


def test_a_folder_with_both_versions_splits_between_the_editions():
    explicit, clean_ed = _marked(1, Advisory.EXPLICIT), _marked(2, Advisory.CLEAN)
    cleans = [replace(f, id=f.id + 10, advisory=Advisory.CLEAN) for f in _files()]
    releases, left = match([*_as(_files(), Advisory.EXPLICIT), *cleans], [explicit, clean_ed])
    assert {r.release_mbid: [e.file_id for e in r.entries] for r in releases} == {
        explicit.mbid: [1, 2, 3],
        clean_ed.mbid: [11, 12, 13],
    }
    assert left == []


def test_a_length_gap_does_not_carry_a_marked_file_onto_the_opposite_edition():
    clean_ed = _marked(1, Advisory.CLEAN)
    one, two, three = _as(_files(), None)
    long = replace(three, duration=260.0, advisory=Advisory.EXPLICIT)
    (r,), left = match([one, two, long], [clean_ed])
    assert ([e.file_id for e in r.entries], left) == ([1, 2], [long])


def test_a_tagged_clean_edition_of_an_explicit_file_goes_to_review():
    explicit, clean_ed = _marked(1, Advisory.EXPLICIT), _marked(2, Advisory.CLEAN)
    files = _as(_files(), Advisory.EXPLICIT)
    r = _judged(clean_ed, [explicit], files)
    assert r.rival is not None and (r.outcome, r.rival.release_mbid) == ("review", explicit.mbid)
    alone = _judged(clean_ed, [], files)
    assert (alone.outcome, len(alone.misfits), alone.entries) == ("kept", 3, [])
    # An explicit edition is not left for a clean one, however much closer it fits.
    off = replace(explicit, tracks=tuple(replace(t, length=t.length + 1.5) for t in explicit.tracks))
    assert _judged(off, [clean_ed], files).outcome == "kept"


def test_stage_takes_an_explicit_or_clean_tie_only_by_name(tmp_path):
    explicit, clean_ed = _marked(1, Advisory.EXPLICIT), _marked(2, Advisory.CLEAN, date="2005")
    releases, _ = match(_files(), [explicit, clean_ed])
    ws = Workspace(tmp_path / "ws")

    def staged(**kw) -> tuple[int, int]:
        """Files a dry stage takes, and the editions it leaves to the owner as explicit-or-clean."""
        r = stage(_plan_of(*releases), dry_run=True, workspace=ws, **kw)
        return r.staged, r.either

    assert staged() == staged(include_tagged=True) == (0, 1)
    assert staged(releases={clean_ed.mbid}) == staged(releases={explicit.mbid}) == (3, 0)


def test_cli_shows_both_sides_of_an_explicit_or_clean_tie(capsys):
    from airdrome.terminal.tag import _print_plan

    explicit, clean_ed = _marked(1, Advisory.EXPLICIT), _marked(2, Advisory.CLEAN, date="2005")
    releases, _ = match(_files(), [explicit, clean_ed])
    _print_plan(_plan_of(*releases))
    out = " ".join(capsys.readouterr().out.split())
    assert "explicit or clean" in out and explicit.mbid in out and clean_ed.mbid in out


def test_the_plan_reads_each_files_mark(session, lib):
    lib[0].advisory = Advisory.CLEAN
    session.flush()
    files, _ = artist_files(session, "Band", ART)
    assert [f.advisory for f in files] == [Advisory.CLEAN, Advisory.EXPLICIT, Advisory.EXPLICIT]


def test_another_folders_edition_does_not_settle_an_unmarked_file():
    explicit, clean_ed = _marked(1, Advisory.EXPLICIT), _marked(2, Advisory.CLEAN, date="2005")
    marked = [replace(f, id=f.id + 10, advisory=Advisory.CLEAN) for f in _files()]
    stray = _f(1, "01 One.mp3", 200.0, folder="/m/Stray")
    releases, _ = match([*marked, stray], [explicit, clean_ed])
    r = next(r for r in releases if 1 in [e.file_id for e in r.entries])
    assert r.ambiguous and r.rival is not None
    assert {r.release_mbid, r.rival.release_mbid} == {explicit.mbid, clean_ed.mbid}
    assert [e.file_id for e in r.rival.entries] == [1]


def test_the_other_side_of_a_tie_takes_only_the_picks_own_files():
    songs = [*SONGS, ("Four", 100.0), ("Five", 120.0), ("Six", 140.0), ("Seven", 160.0), ("Eight", 90.0)]
    editions_ = []
    for n, mark in ((1, Advisory.EXPLICIT), (2, Advisory.CLEAN)):
        r = _rel(n, songs, date=f"200{n}")
        tracks = tuple(
            replace(t, recording_mbid=mbid(n * 1000 + t.position), advisory=mark) for t in r.tracks
        )
        editions_.append(replace(r, tracks=tracks))
    marks = [Advisory.EXPLICIT] * 3 + [Advisory.CLEAN] * 3 + [None] * 2
    files = [
        replace(_f(i, f"0{i} {t}.mp3", length), advisory=m)
        for i, ((t, length), m) in enumerate(zip(songs, marks, strict=True), 1)
    ]
    releases, left = match(files, editions_)
    first = next(r for r in releases if r.rival is not None)
    assert first.rival is not None and left == []
    assert {e.file_id for e in first.rival.entries} <= {e.file_id for e in first.entries}
    named = stage(_plan_of(*releases), releases={first.rival.release_mbid}, dry_run=True)
    assert named.staged == 5  # the three clean files and the two unmarked, each once


def test_a_folder_tagged_in_part_is_not_called_ambiguous():
    explicit, clean_ed = _marked(1, Advisory.EXPLICIT), _marked(2, Advisory.CLEAN)
    one, two, three = _files()
    picks = [
        judge(Tagged(clean_ed, [explicit], _tagged([one], clean_ed))),
        judge(Tagged(explicit, [clean_ed], _tagged([two], explicit))),
    ]
    releases, _ = match([three], [clean_ed, explicit], picks)
    assert [(r.outcome, r.ambiguous, r.rival) for r in releases] == [("kept", False, None)] * 2


# -- editions MusicBrainz lists without track lengths (#112) ------------------------------------------------


def _untimed(r: Release, *positions: int) -> Release:
    """The edition with no length on the tracks at `positions` (on any track when none is named)."""
    return replace(
        r,
        tracks=tuple(
            replace(t, length=None) if not positions or t.position in positions else t for t in r.tracks
        ),
    )


def test_a_folder_goes_to_an_edition_without_lengths_by_its_titles():
    (r,), left = match(_files(), [_untimed(_rel(1, SONGS))])
    assert (r.release_mbid, r.outcome, r.untimed, r.recuts, left) == (mbid(1), "proposed", 3, 0, [])
    assert [(e.file_id, e.length, e.diff) for e in r.entries] == [(i, None, None) for i in (1, 2, 3)]


def test_only_the_titles_on_an_edition_without_lengths_are_taken():
    files = [*_files(), _f(4, "04 Elsewhere.mp3", 100.0)]
    (r,), left = match(files, [_untimed(_rel(1, [*SONGS, ("Four", 1.0)]))])
    assert ([e.file_id for e in r.entries], [f.id for f in left]) == ([1, 2, 3], [4])


def test_an_edition_whose_known_lengths_fit_wins_over_one_without():
    untimed = _untimed(_rel(1, [*SONGS, ("Bonus", 100.0)], date="1990"))
    files = [*_files(), _f(4, "04 Bonus.mp3", 100.0)]
    (r,), left = match(files, [untimed, _rel(2, SONGS, date="2010")])
    # Even though the other names one file more; that lone title is not proposed.
    assert (r.release_mbid, r.untimed, [f.id for f in left]) == (mbid(2), 0, [4])


def test_a_known_length_that_is_off_is_no_evidence_for_an_edition_listed_in_part():
    part = _untimed(_shifted(1, 20.0), 1)  # only One has no length; Two and Three are 20 s off
    releases, left = match(_files(), [part])
    assert (releases, len(left)) == ([], 3)


def test_a_lone_title_without_a_length_is_not_proposed():
    edition = _untimed(_rel(1, SONGS))
    apart = [_f(1, "One.mp3", 200.0, folder="/m/A"), _f(2, "Two.mp3", 180.0, folder="/m/B")]
    twice = [_f(3, "One.mp3", 200.0, folder="/m/C"), _f(4, "One (live).mp3", 210.0, folder="/m/C")]
    releases, left = match([*apart, *twice], [edition])  # two copies of one song are one title
    assert (releases, len(left)) == ([], 4)


def test_a_recording_id_explains_a_lone_file_without_a_length():
    edition = _untimed(_rel(1, SONGS))
    f = replace(_f(2, "Untitled.mp3", 180.0), recording_mbid=edition.tracks[1].recording_mbid)
    (r,), left = match([f], [edition])
    assert ([(e.file_id, e.position) for e in r.entries], r.untimed, left) == ([(2, 2)], 1, [])


def test_recording_ids_choose_between_two_editions_without_lengths():
    other, mine = _untimed(_marked(1, None, date="1990")), _untimed(_marked(2, None, date="2010"))
    files = [replace(f, recording_mbid=t.recording_mbid) for f, t in zip(_files(), mine.tracks, strict=True)]
    (r,), _ = match(files, [other, mine])
    assert (r.release_mbid, r.ambiguous) == (mine.mbid, False)


def test_explicit_and_clean_hold_without_lengths():
    explicit = _untimed(_marked(1, Advisory.EXPLICIT))
    clean_ed = _untimed(_marked(2, Advisory.CLEAN, date="2005"))
    releases, left = match(_as(_files(), Advisory.CLEAN), [explicit])
    assert (releases, len(left)) == ([], 3)
    (r,), _ = match(_files(), [explicit, clean_ed])
    assert r.rival is not None and (r.ambiguous, r.rival.release_mbid) == (True, clean_ed.mbid)
    assert (r.fit, r.rival.fit) == (Fit(3, None), Fit(3, None))


def _group(n: int, title: str, primary: str | None = "Album", *secondary: str) -> ReleaseGroup:
    """A release group of the artist numbered `n`."""
    return ReleaseGroup(mbid(n), title, "Band", primary, secondary, "")


def _why(album: str | None, title: str = "One") -> tuple:
    """Why a file of `album` has no edition: the reason, the group or edition named, the kind to fetch."""
    eds = Editions(
        releases=[
            replace(_untimed(_rel(1, SONGS)), title="Bare", release_group_mbid=mbid(901)),
            replace(_rel(2, SONGS), title="Timed", release_group_mbid=mbid(902)),
        ],
        uncached=[mbid(903)],
        artist_groups=[
            _group(901, "Bare"),
            _group(902, "Timed"),
            _group(903, "Late"),
            _group(904, "Remixed", "Album", "Remix"),
            _group(905, "Odd", None),
        ],
        read={mbid(901), mbid(902)},
    )
    f = replace(_f(1, "x.mp3", 100.0), title=title, album=album)
    w = why_unmatched([f], eds)[str(f.path)]
    return w.reason, w.title, w.fetch_type


def test_why_a_file_has_no_edition():
    assert _why("Nowhere") == ("no_album", None, None)
    assert _why("Bare (Deluxe)") == ("lengths_unknown", "Bare", None)
    assert _why("Bare", "Not on it") == ("no_fit", "Bare", None)
    assert _why("Timed") == ("no_fit", "Timed", None)
    assert _why("Late") == ("not_fetched", "Late", None)  # a kind that is read: a plain fetch gets it
    assert _why("Remixed") == ("not_fetched", "Remixed", "remix")
    assert _why("Odd") == ("not_fetched", "Odd", "other")
    # With no album tag the title is all there is to go by.
    assert _why(None) == ("lengths_unknown", "Bare", None)
    assert _why(None, "Not on it") == ("no_album_tag", None, None)


def test_the_plan_says_why_a_file_has_no_edition(session, lib, tmp_path):
    lib[0].title, lib[0].album = "Unheard", "Elsewhere"
    lib[1].title = "Unheard"
    session.flush()
    plan = make_plan(session, _online(tmp_path), ART)
    assert {p: w.reason for p, w in plan.why.items()} == {
        str(lib[0].source_path): "no_album",
        str(lib[1].source_path): "no_fit",
    }
    assert set(plan.why) == set(plan.unmatched)


def test_cli_marks_unknown_lengths_and_says_why_a_file_has_no_edition(capsys):
    from airdrome.terminal.tag import _print_plan

    releases, _ = match(_files(), [_untimed(_rel(1, SONGS))])
    plan = _plan_of(*releases)
    plan.unmatched = ["/m/a.mp3", "/m/b.mp3"]
    plan.why = {
        "/m/a.mp3": Why(WhyUnmatched.NOT_FETCHED, "Remixed", mbid(904), "remix"),
        "/m/b.mp3": Why(WhyUnmatched.NO_ALBUM),
    }
    _print_plan(plan)
    out = " ".join(capsys.readouterr().out.split())
    assert "3 lengths unknown: check in Picard" in out and out.count("length unknown") == 3
    assert "found, not fetched: Remixed (--type album --type ep --type single --type remix)" in out
    assert "no such album at this artist" in out
