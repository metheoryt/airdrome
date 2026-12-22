"""Tests for the FastMCP server: the tool surface, per-call commits, and that the token never hits a log."""

import asyncio
import json
import os
import random
import secrets
import signal
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import ANY

import pytest
from fastmcp import Client
from fastmcp.exceptions import ToolError
from pydantic import SecretStr
from sqlalchemy import create_engine, func, select, text
from sqlalchemy.orm import Session
from typer.testing import CliRunner

import airdrome.terminal.app as app_module
import airdrome.terminal.mcp as mcp_module
from airdrome.cloud.sources import SourcePlaylist, SourcePlaylistTrack, SourceTrack
from airdrome.conf import settings
from airdrome.enums import Advisory, Source
from airdrome.library import card
from airdrome.mcpserver.server import build_server
from airdrome.mcpserver.session import tool_session
from airdrome.models import (
    AirdromeBase,
    PairDecision,
    Track,
    TrackAlias,
    TrackAliasScrobble,
    TrackFile,
    TrackPlay,
)
from airdrome.normalize.dedup import recording
from airdrome.normalize.dedup.store import export_decisions
from airdrome.playlists.mirrors import add_mirrors, list_mirrors
from airdrome.terminal.app import app


REPO_ROOT = Path(__file__).resolve().parent.parent
SCRATCH_DB = "airdrome_mcptest"
TOOLS = {
    "wanted_library",
    "wanted_scrobbled",
    "track_card",
    "unmatched_aliases",
    "library_status",
    "search_music",
    "set_verdict",
    "clear_verdict",
    "mark_same_track",
    "mark_different_tracks",
    "choose_canon",
    "bind_aliases",
    "reject_aliases",
    "tagging_plan",
    "tagging_stage",
    "tagging_adopt",
    "review_pairs",
    "mark_same_files",
    "set_version_label",
    "choose_main_file",
    "release_gaps",
    "artist_gaps",
    "player_playlists",
    "player_playlist",
    "playlist_add",
    "playlist_remove",
    "playlist_reorder",
    "playlist_rename",
    "playlist_create",
    "playlist_delete",
    "source_playlists",
    "playlist_import",
    "playlist_mirror",
    "playlist_unmirror",
    "mirrors_run",
    "playlist_from_release",
}


@pytest.fixture()
def committed(test_engine, tmp_path, monkeypatch):
    """The test engine for tools that really commit; every table emptied after."""
    assert test_engine.url.database.endswith("_test")  # never clean anything but the test DB
    # A decisions file of the test's own, never the library's: a test writes one to prove nothing reads it.
    monkeypatch.setattr(settings, "decisions_filepath", tmp_path / "decisions.json")
    yield test_engine
    names = ", ".join(f'"{t.name}"' for t in AirdromeBase.metadata.sorted_tables)
    with test_engine.begin() as conn:
        conn.execute(text(f"TRUNCATE {names} RESTART IDENTITY CASCADE"))


def _call(engine, name: str, /, **args) -> dict:
    """Call one tool through the in-memory client and return its structured result."""

    async def go() -> dict:
        async with Client(build_server(engine)) as c:
            return (await c.call_tool(name, args)).structured_content

    return asyncio.run(go())


def _library_track(engine, title: str) -> int:
    """Commit a file-less library track (an APPLE_XML source) and return its id."""
    with Session(engine) as s:
        t = Track(title=title, artist="Band")
        s.add(t)
        s.flush()
        s.add(SourceTrack(provider=Source.APPLE_XML, source_id=title, track_id=t.id, title=title))
        s.commit()
        return t.id


def test_tools_listed(committed):
    async def go() -> set[str]:
        async with Client(build_server(committed)) as c:
            return {t.name for t in await c.list_tools()}

    assert asyncio.run(go()) == TOOLS


def test_search_music_finds_a_track(committed, tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "search_dirs", [])
    monkeypatch.setattr(settings, "library_dir", tmp_path)
    tid = _library_track(committed, "Take On Me")
    res = _call(committed, "search_music", query="take on me")
    assert [r["track_id"] for r in res["tracks"]["rows"]] == [tid]
    with pytest.raises(ToolError, match="no words"):
        _call(committed, "search_music", query="!!")


def test_set_verdict_roundtrip(committed):
    tid = _library_track(committed, "Song")
    _call(committed, "set_verdict", verdict="wanted", track_id=tid)
    page = _call(committed, "wanted_library")
    [row] = [r for r in page["rows"] if r["track_id"] == tid]
    assert row["verdict"] == "wanted"
    assert page["next_cursor"] is None


def _decisions(engine) -> dict:
    """Every decision the tools committed, as the v3 document `export_decisions` builds."""
    with Session(engine) as s:
        return json.loads(json.dumps(export_decisions(s)))


def _scrobbled_alias(engine, title: str) -> int:
    """Commit an unbound alias with one scrobble and return its id."""
    with Session(engine) as s:
        a = TrackAlias(title=title, artist="Band", album=None)
        s.add(a)
        s.flush()
        when = datetime(2022, 1, 1, tzinfo=UTC) + timedelta(seconds=a.id)  # scrobble dates are unique
        s.add(TrackAliasScrobble(alias_id=a.id, date=when, platform=Source.LASTFM))
        s.commit()
        return a.id


def test_verdict_and_reject_tools_commit_by_key(committed):
    """set_verdict, clear_verdict and reject_aliases each commit their decision, by key."""
    tid = _library_track(committed, "Song")
    aid = _scrobbled_alias(committed, "Gone")

    assert _call(committed, "set_verdict", verdict="skip", track_id=tid) == {
        "verdict": "skip",
        "track_id": tid,
        "alias_ids": [],
    }
    assert [(v["kind"], v["key"], v["verdict"]) for v in _decisions(committed)["verdicts"]] == [
        ("track", ["Song", "Band", None, None], "skip")
    ]
    assert _call(committed, "set_verdict", verdict="wanted", alias_ids=[aid])["alias_ids"] == [aid]
    assert [v["kind"] for v in _decisions(committed)["verdicts"]] == ["alias", "track"]

    _call(committed, "clear_verdict", alias_ids=[aid])
    assert [v["kind"] for v in _decisions(committed)["verdicts"]] == ["track"]

    assert _call(committed, "reject_aliases", alias_ids=[aid]) == {"rejected": [aid]}
    assert [r["alias"] for r in _decisions(committed)["rejects"]] == [["Gone", "Band", None]]
    row = next(r for r in _call(committed, "wanted_scrobbled")["rows"] if r["alias_ids"] == [aid])
    assert row["rejected"] is True


def test_a_wiped_decision_table_stays_empty_under_the_server(committed, tmp_path):
    """Decision tables wiped under a running server stay wiped: no edit seeds them from a decisions file.

    A file left in the library is stale since #84, so bringing it back on its own would revive old
    decisions; only `dedup-import` reads one.
    """
    settings.decisions_file.parent.mkdir(parents=True, exist_ok=True)
    settings.decisions_file.write_text(
        json.dumps(
            {
                "version": 3,
                "rejects": [
                    {
                        "alias": ["Stale", "Band", None],
                        "decided_at": "2020-01-01T00:00:00+00:00",
                        "origin": "mcp",
                    }
                ],
            }
        )
    )
    tid = _library_track(committed, "Song")
    aid = _scrobbled_alias(committed, "Gone")
    other = _scrobbled_alias(committed, "Other")
    _call(committed, "set_verdict", verdict="skip", track_id=tid)
    _call(committed, "reject_aliases", alias_ids=[aid])
    with committed.begin() as conn:
        conn.execute(text("TRUNCATE pairdecision, canonchoice, wantedverdict, aliasreject RESTART IDENTITY"))

    _call(committed, "set_verdict", verdict="wanted", alias_ids=[other])

    doc = _decisions(committed)
    assert [v["key"][0] for v in doc["verdicts"]] == ["Other"]
    assert doc["rejects"] == []


def test_wanted_rows_are_json_safe(committed):
    """Datetimes and enums come out as plain strings."""
    tid = _library_track(committed, "Song")
    with Session(committed) as s:
        s.add(TrackPlay(track_id=tid, played_at=datetime(2022, 1, 1, tzinfo=UTC), platform=Source.LASTFM))
        s.commit()
    _call(committed, "set_verdict", verdict="skip", track_id=tid, note="no")
    [row] = _call(committed, "wanted_library", verdict="skip")["rows"]
    assert row["verdict"] == "skip"
    assert row["first_played"].startswith("2022-01-01")


def test_set_verdict_needs_exactly_one_target(committed):
    tid = _library_track(committed, "Song")
    with pytest.raises(ToolError, match="exactly one"):
        _call(committed, "set_verdict", verdict="wanted")
    with pytest.raises(ToolError, match="exactly one"):
        _call(committed, "set_verdict", verdict="wanted", track_id=tid, alias_ids=[1])


def test_tool_error_rolls_back(committed):
    tid = _library_track(committed, "Song")
    with pytest.raises(ToolError, match="itself"):
        _call(committed, "mark_same_track", track_id_a=tid, track_id_b=tid)
    with Session(committed) as s:
        assert s.scalar(select(func.count()).select_from(PairDecision)) == 0


def test_tool_session_rolls_back_flushed_work_on_error(committed):
    """A failure after a flush leaves nothing behind."""
    with pytest.raises(RuntimeError), tool_session(committed) as s:
        s.add(Track(title="ghost"))
        s.flush()
        raise RuntimeError("boom")
    with Session(committed) as s:
        assert s.scalar(select(func.count()).select_from(Track)) == 0


def test_mark_same_returns_card_and_commits_the_pair(committed):
    a = _library_track(committed, "Song")
    b = _library_track(committed, "Song (Remaster)")
    card = _call(committed, "mark_same_track", track_id_a=a, track_id_b=b)
    assert {m["id"] for m in card["members"]} == {a, b}
    assert len(_decisions(committed)["pairs"]) == 1


def test_choose_canon_swaps_the_canon_and_commits_the_choice(committed):
    """A committed swap in a group: the chosen twin leads, the old canon is its twin, the choice is kept."""
    a = _library_track(committed, "Song")
    b = _library_track(committed, "Song (Remaster)")
    first = _call(committed, "mark_same_track", track_id_a=a, track_id_b=b)["canon"]["id"]
    other = b if first == a else a

    res = _call(committed, "choose_canon", track_id=other)

    assert res["canon"]["id"] == other
    assert {m["id"] for m in res["members"]} == {a, b}
    with Session(committed) as s:
        assert s.get_one(Track, first).canon_id == other
    [canon] = _decisions(committed)["canons"]
    assert canon["track"][0] == ("Song" if other == a else "Song (Remaster)")
    with pytest.raises(ToolError, match="unknown track id"):
        _call(committed, "choose_canon", track_id=999_999)


def test_unknown_track_is_a_tool_error(committed):
    with pytest.raises(ToolError, match="unknown track id"):
        _call(committed, "track_card", track_id=999_999)


def test_unexpected_errors_are_masked(committed, monkeypatch):
    """A non-ValueError never ships its message (SQL, params) to the client."""

    def boom(s, track_id):
        raise RuntimeError("SELECT secret FROM track")

    monkeypatch.setattr(card, "track_card", boom)
    with pytest.raises(ToolError) as exc:
        _call(committed, "track_card", track_id=1)
    assert "secret" not in str(exc.value)


def _ends(s) -> set[frozenset[str]]:
    """Every stored pair decision, as the set of its two key texts."""
    return {frozenset((r.key_a, r.key_b)) for r in s.scalars(select(PairDecision))}


@pytest.mark.parametrize(
    ("state", "message"),
    [("behind", "alembic upgrade head"), ("unknown", "schema revision this airdrome does not know")],
)
def test_mcp_refuses_off_head_without_migrating(monkeypatch, state, message):
    monkeypatch.setattr(settings, "airdrome_mcp_token", SecretStr("x" * 32))
    monkeypatch.setattr(mcp_module, "schema_state", lambda: state)
    upgrades: list[int] = []
    monkeypatch.setattr(app_module, "upgrade_to_head", lambda: upgrades.append(1))
    result = CliRunner().invoke(app, ["mcp"])
    assert result.exit_code == 1
    out = " ".join(result.output.split())
    assert message in out
    assert ("migrate_dedup_groups.py" in out) is (state == "unknown")
    assert upgrades == []


def test_mcp_refuses_without_token(monkeypatch):
    monkeypatch.setattr(settings, "airdrome_mcp_token", None)
    result = CliRunner().invoke(app, ["mcp"])
    assert result.exit_code == 1
    assert "AIRDROME_MCP_TOKEN" in result.output


def _free_port() -> int:
    """A port nothing listens on right now."""
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _status(req: urllib.request.Request) -> int:
    """The HTTP status of one request, error statuses included."""
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status
    except urllib.error.HTTPError as exc:
        return exc.code


@pytest.fixture()
def scratch_dsn():
    """A throwaway DB at alembic head (migrated in a subprocess so only DB_DSN decides the target)."""
    base, _ = str(settings.db_dsn).rsplit("/", 1)
    dsn = f"{base}/{SCRATCH_DB}"
    assert dsn.rsplit("/", 1)[1] == SCRATCH_DB
    admin = create_engine(str(settings.db_dsn), isolation_level="AUTOCOMMIT")
    with admin.connect() as conn:
        conn.execute(text(f'DROP DATABASE IF EXISTS "{SCRATCH_DB}" WITH (FORCE)'))
        conn.execute(text(f'CREATE DATABASE "{SCRATCH_DB}"'))
    try:
        subprocess.run(
            [sys.executable, "-c", "from airdrome.migrations import upgrade_to_head; upgrade_to_head()"],
            cwd=REPO_ROOT,
            env={**os.environ, "DB_DSN": dsn},
            check=True,
            capture_output=True,
        )
        yield dsn
    finally:
        with admin.connect() as conn:
            conn.execute(text(f'DROP DATABASE IF EXISTS "{SCRATCH_DB}" WITH (FORCE)'))
        admin.dispose()


def test_server_logs_never_contain_token(scratch_dsn, tmp_path):
    token = secrets.token_urlsafe(32)
    port = _free_port()
    env = {
        **os.environ,
        "DB_DSN": scratch_dsn,
        "AIRDROME_MCP_TOKEN": token,
        "AIRDROME_MCP_PORT": str(port),
        "DECISIONS_FILEPATH": str(tmp_path / "decisions.json"),
        "PYTHONUNBUFFERED": "1",
    }
    proc = subprocess.Popen(
        [sys.executable, "-c", "from airdrome.terminal.app import app; app()", "mcp"],
        cwd=REPO_ROOT,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
    )
    try:
        deadline = time.monotonic() + 30
        while True:
            assert proc.poll() is None, proc.communicate()[0].decode()
            try:
                socket.create_connection(("127.0.0.1", port), timeout=0.5).close()
                break
            except OSError:
                assert time.monotonic() < deadline, "server never started listening"
                time.sleep(0.2)
        base = f"http://127.0.0.1:{port}"
        init = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": {"name": "test", "version": "0"},
            },
        }
        ok = _status(
            urllib.request.Request(
                f"{base}/mcp/{token}",
                data=json.dumps(init).encode(),
                headers={"Accept": "application/json, text/event-stream", "Content-Type": "application/json"},
            )
        )
        wrong = _status(urllib.request.Request(f"{base}/mcp/wrong"))
    finally:
        proc.send_signal(signal.SIGINT)
        try:
            out = proc.communicate(timeout=15)[0].decode()
        except subprocess.TimeoutExpired:
            proc.kill()
            out = proc.communicate()[0].decode()

    assert "airdrome MCP on" in out  # the output really was captured
    assert token not in out
    assert ok == 200
    assert wrong == 404


# --- the review list and its answers (#18) ---


def _fp(seed: int, n: int = 120) -> list[int]:
    """A deterministic fingerprint, spread enough to fill the index's coarse buckets."""
    rng = random.Random(seed)
    return [rng.getrandbits(31) for _ in range(n)]


def _with_files(engine, title: str, *files: dict) -> tuple[int, list[int]]:
    """Commit a track with `files` (TrackFile fields; `source_path` generated); return its and their ids."""
    with Session(engine) as s:
        t = Track(title=title, artist="Band")
        s.add(t)
        s.flush()
        tfs = [
            TrackFile(source_path=Path(f"/m/{title}/{i}.mp3"), track_id=t.id, **f)
            for i, f in enumerate(files)
        ]
        s.add_all(tfs)
        s.commit()
        return t.id, [f.id for f in tfs]


def test_unsure_file_is_reviewed_and_settled_by_mark_same_files(committed, tmp_path):
    """An unsure file shows in `review_pairs` with both advisories; "same" clears it and lets it play."""
    full = {"content_hash": "h-full", "fingerprint": _fp(1), "fp_duration": 200.0, "bitrate": 256_000}
    cut = {"content_hash": "h-cut", "fingerprint": _fp(1), "fp_duration": 190.0, "bitrate": 320_000}
    _tid, (fa, fb) = _with_files(committed, "Song", {**full, "is_main": True}, {**cut, "unsure": True})

    page = _call(committed, "review_pairs")
    [row] = page["rows"]
    assert (row["kind"], row["reason"], row["score"]) == ("file", "duration_gap", 1.0)
    assert (row["unsure"]["file_id"], row["other"]["file_id"]) == (fb, fa)
    assert row["unsure"]["advisory"] == row["other"]["advisory"] == "unmarked"

    card = _call(committed, "mark_same_files", file_id_a=fb, file_id_b=fa)
    files = {f["id"]: f for f in card["members"][0]["files"]}
    assert not files[fb]["unsure"] and files[fb]["is_main"]  # the better file now plays
    assert _call(committed, "review_pairs")["rows"] == []
    assert _decisions(committed)["file_pairs"] == [
        {"a": "h-cut", "b": "h-full", "kind": "same", "decided_at": ANY, "origin": "mcp"}
    ]


def test_mark_same_files_never_flags_the_original(committed):
    """A third sure file that nothing compares with (no fingerprint) must not cost the original its main."""
    orig = {"content_hash": "h-a", "fingerprint": _fp(1), "fp_duration": 200.0, "bitrate": 256_000}
    copy = {"content_hash": "h-b", "fingerprint": _fp(1), "fp_duration": 190.0, "bitrate": 128_000}
    blind = {"content_hash": "h-c", "bitrate": 96_000}  # fpcalc failed on it: comparable to nothing
    _tid, (fa, fb, _fc) = _with_files(
        committed, "Song", {**orig, "is_main": True}, {**copy, "unsure": True}, blind
    )

    card = _call(committed, "mark_same_files", file_id_a=fa, file_id_b=fb)
    files = {f["id"]: f for f in card["members"][0]["files"]}
    assert (files[fa]["unsure"], files[fa]["is_main"], files[fb]["unsure"]) == (False, True, False)


def test_choose_main_file_plays_the_chosen_file_and_clears(committed):
    """The lower-ranked file plays once chosen, the row leaves the review list, and `clear` gives it back."""
    full = {"content_hash": "h-full", "fingerprint": _fp(1), "fp_duration": 206.0, "bitrate": 256_000}
    edit = {"content_hash": "h-edit", "fingerprint": _fp(1), "fp_duration": 186.0, "bitrate": 320_000}
    _tid, (fa, fb) = _with_files(committed, "Song", {**full, "is_main": True}, {**edit, "unsure": True})
    assert len(_call(committed, "review_pairs")["rows"]) == 1

    card = _call(committed, "choose_main_file", file_id=fa)
    files = {f["id"]: f for f in card["members"][0]["files"]}
    assert (files[fa]["is_main"], files[fa]["chosen"], files[fb]["chosen"]) == (True, True, False)
    assert _call(committed, "review_pairs")["rows"] == []
    assert _decisions(committed)["mains"] == [{"content_hash": "h-full", "decided_at": ANY, "origin": "mcp"}]

    # Chosen, the unsure edit plays too: the choice beats the unsure flag.
    card = _call(committed, "choose_main_file", file_id=fb)
    assert {f["id"]: f["is_main"] for f in card["members"][0]["files"]} == {fa: False, fb: True}

    card = _call(committed, "choose_main_file", file_id=fa, clear=True)
    files = {f["id"]: f for f in card["members"][0]["files"]}
    assert files[fa]["is_main"] and not files[fa]["chosen"] and not files[fb]["chosen"]
    assert _decisions(committed)["mains"] == []


def test_mark_same_files_refuses_files_of_two_groups(committed):
    """Two tracks are joined with `mark_same_track`, never by their files."""
    _a, (fa,) = _with_files(committed, "A", {"content_hash": "x"})
    _b, (fb,) = _with_files(committed, "B", {"content_hash": "y"})
    with pytest.raises(ToolError, match="different groups"):
        _call(committed, "mark_same_files", file_id_a=fa, file_id_b=fb)


def test_length_gap_tracks_are_reviewed_with_advisories(committed):
    """Two tracks with the same audio and a long length gap are one `tracks` row; a decision drops it."""
    a, _ = _with_files(
        committed, "Song", {"fingerprint": _fp(5), "fp_duration": 200.0, "advisory": Advisory.EXPLICIT}
    )
    b, _ = _with_files(committed, "Song (Radio)", {"fingerprint": _fp(5), "fp_duration": 170.0})

    [row] = _call(committed, "review_pairs")["rows"]
    assert (row["kind"], row["a"]["track_id"], row["b"]["track_id"]) == ("tracks", a, b)
    assert (row["a"]["advisory"], row["b"]["advisory"]) == ("explicit", "unmarked")

    _call(committed, "mark_different_tracks", track_id_a=a, track_id_b=b)
    assert _call(committed, "review_pairs")["rows"] == []


def test_mark_same_track_suggests_the_explicit_original(committed):
    """Markings differ and no original named: the explicit track is suggested, no canon choice stored."""
    clean, _ = _with_files(committed, "Song (Clean)", {"advisory": Advisory.CLEAN, "bitrate": 320_000})
    explicit, _ = _with_files(committed, "Song", {"advisory": Advisory.EXPLICIT, "bitrate": 128_000})

    res = _call(committed, "mark_same_track", track_id_a=clean, track_id_b=explicit)
    assert res["suggested_original"] == explicit
    assert _decisions(committed)["canons"] == []


def test_server_reuses_the_recording_scan_until_a_fingerprint_changes(committed, monkeypatch):
    """One server keeps the fingerprint matches between calls; a CLI-side commit is seen on the next call."""
    computed = []  # how many fingerprints each rebuild matched
    real = recording._fingerprint_matches

    def counting(s: Session, files: dict) -> tuple:
        """`_fingerprint_matches`, counted."""
        computed.append(len(files))
        return real(s, files)

    monkeypatch.setattr(recording, "_fingerprint_matches", counting)
    a, _ = _with_files(committed, "Song", {"fingerprint": _fp(5), "fp_duration": 200.0})
    b, _ = _with_files(committed, "Song (Radio)", {"fingerprint": _fp(5), "fp_duration": 170.0})
    near = _fp(5)
    near[0] ^= 1  # the same audio, another fingerprint: one the server has not seen

    async def go() -> tuple[dict, dict, dict, int, int]:
        """Calls on one server, with outside commits between them."""
        async with Client(build_server(committed)) as c:
            first = (await c.call_tool("review_pairs", {})).structured_content
            await c.call_tool("mark_different_tracks", {"track_id_a": a, "track_id_b": b})
            edit, _ = _with_files(committed, "Song (Edit)", {"fingerprint": _fp(5), "fp_duration": 140.0})
            known = (await c.call_tool("review_pairs", {})).structured_content
            live, _ = _with_files(committed, "Song (Live)", {"fingerprint": near, "fp_duration": 110.0})
            new = (await c.call_tool("review_pairs", {})).structured_content
            return first, known, new, edit, live

    first, known, new, edit, live = asyncio.run(go())
    rows = [[(r["a"]["track_id"], r["b"]["track_id"]) for r in p["rows"]] for p in (first, known, new)]
    assert rows[0] == [(a, b)]
    # The decided pair is gone; the new track is the row now, matched through the cached fingerprint.
    assert rows[1] == [(a, edit)]
    assert rows[2] == [(a, edit), (a, live)]
    assert computed == [1, 2]  # one rebuild for the first three calls, one after the new fingerprint


def test_mark_same_track_stores_the_named_original(committed):
    """The named original is a canon choice stored with the pair, and it leads the group."""
    clean, _ = _with_files(committed, "Song (Clean)", {"advisory": Advisory.CLEAN, "bitrate": 320_000})
    explicit, _ = _with_files(committed, "Song", {"advisory": Advisory.EXPLICIT, "bitrate": 128_000})

    res = _call(
        committed, "mark_same_track", track_id_a=clean, track_id_b=explicit, original_track_id=explicit
    )
    assert (res["canon"]["id"], res["suggested_original"]) == (explicit, None)
    mains = [f for m in res["members"] for f in m["files"] if f["is_main"]]
    assert [(f["advisory"], f["bitrate"]) for f in mains] == [("explicit", 128_000)]  # the original plays
    [canon] = _decisions(committed)["canons"]
    assert canon["track"][0] == "Song"
    with pytest.raises(ToolError, match="original must be"):
        _call(committed, "mark_same_track", track_id_a=clean, track_id_b=explicit, original_track_id=999)


# ── the player's playlists (#92) ───────────────────────────────────────────────


@pytest.fixture()
def player_api(committed, nv, monkeypatch):
    """A fake player over the test's Navidrome file, configured as the live one (through its API)."""
    from tests.subsonic_fake import PASSWORD, ROOT, FakeSubsonic, NavidromeStore

    with FakeSubsonic(NavidromeStore(nv.get_bind())).serve() as fake:
        monkeypatch.setattr(settings, "navidrome_playlists", "subsonic")
        monkeypatch.setattr(settings, "navidrome_url", fake.url)
        monkeypatch.setattr(settings, "navidrome_password", SecretStr(PASSWORD))
        monkeypatch.setattr(settings, "navidrome_music_root", ROOT)
        yield fake


def test_playlist_tools_edit_the_player_and_commit_the_copy(committed, nv, player_api):
    """Create, add and show through the tools: the player holds the edit, and airdrome's copy is committed."""
    from airdrome.models import Playlist, PlaylistLink
    from tests.test_playlist_names import _nv_state, _track

    with Session(committed) as s:
        a, b = _track(s, nv, "A").id, _track(s, nv, "B").id
        s.commit()

    made = _call(committed, "playlist_create", name="Road", track_ids=[a])
    _call(committed, "playlist_add", playlist_id=made["id"], track_ids=[b], index=0)

    assert _nv_state(nv) == {"Road": ["mf-B", "mf-A"]}
    page = _call(committed, "player_playlist", playlist_id=made["id"])
    rows = [(e["index"], e["song_id"], e["track_id"]) for e in page["entries"]]
    assert rows == [(0, "mf-B", b), (1, "mf-A", a)]
    assert _call(committed, "player_playlists")["playlists"] == [
        {"id": made["id"], "name": "Road", "song_count": 2, "readonly": False, "mirror_of": None}
    ]
    with Session(committed) as s:
        link = s.scalars(select(PlaylistLink)).one()
        assert (s.get(Playlist, link.playlist_id).name, link.synced_track_ids) == ("Road", [b, a])


def _spotify(s: Session, name: str, tracks: list[Track | None]) -> None:
    """An imported Spotify playlist `name` of these tracks (a None is one not landed yet)."""
    pl = SourcePlaylist(provider=Source.SPOTIFY, source_id=name.casefold(), name=name, folder=False)
    s.add(pl)
    s.flush()
    for pos, t in enumerate(tracks, start=1):
        st = SourceTrack(
            provider=Source.SPOTIFY, source_id=f"{name}-{pos}", title="t", track_id=t.id if t else None
        )
        s.add(st)
        s.flush()
        s.add(SourcePlaylistTrack(playlist_id=pl.id, track_id=st.id, position=pos))
    s.flush()


def test_build_tools_put_a_source_playlist_into_the_player(committed, nv, player_api):
    """List, import once, mirror, run and unmirror through the tools; a refusal carries its reason."""
    from tests.test_playlist_names import _nv_state, _track

    with Session(committed) as s:
        a, b = _track(s, nv, "A"), _track(s, nv, "B")
        _spotify(s, "Road", [a, b])
        _spotify(s, "Waits", [a, None])
        s.commit()

    once = _call(committed, "playlist_import", service="spotify", name="road")
    assert (once["name"], once["songs"], once["no_song"]) == ("Road", 2, [])
    with pytest.raises(ToolError, match="already has a playlist named 'Road'"):
        _call(committed, "playlist_import", service="spotify", name="Road")
    run = _call(committed, "playlist_mirror", service="spotify", name="Road")
    assert (run["state"], run["built"]["name"]) == ("built", "🛬 Road")
    stuck = _call(committed, "playlist_mirror", service="spotify", name="Waits")
    assert stuck["state"] == "stuck" and "not landed yet" in stuck["reason"]

    listed = _call(committed, "source_playlists")["playlists"]
    assert listed == [
        {"service": "spotify", "name": "Road", "tracks": 2, "not_landed": 0, "mirrored": True},
        {"service": "spotify", "name": "Waits", "tracks": 2, "not_landed": 1, "mirrored": True},
    ]
    runs = _call(committed, "mirrors_run")["mirrors"]
    assert [r["state"] for r in runs] == ["unchanged", "stuck"]
    assert [p["mirror_of"] for p in _call(committed, "player_playlists")["playlists"]] == [
        None,
        "spotify: Road",
    ]
    assert _call(committed, "playlist_unmirror", service="spotify", name="road") == {"ended": ["Road"]}
    assert _nv_state(nv) == {"Road": ["mf-A", "mf-B"], "🛬 Road": ["mf-A", "mf-B"]}


def test_a_failed_run_keeps_the_mirrors_before_it_and_says_so(committed, nv, player_api, monkeypatch):
    """The player refuses the second mirror: the first is saved with its id, and the error tells both."""
    from tests.test_playlist_names import _nv_state, _track

    with Session(committed) as s:
        a = _track(s, nv, "A")
        for name in ("One", "Two"):
            _spotify(s, name, [a])
        add_mirrors(s, "spotify", ["One", "Two"])
        s.commit()
    real = player_api.handle

    def refuse(endpoint: str, q: dict) -> dict:
        """The player answers an error on the second playlist it is asked to make."""
        if endpoint == "createPlaylist" and "Two" in str(q):
            return {"status": "failed", "error": {"code": 0, "message": "disk full"}}
        return real(endpoint, q)

    monkeypatch.setattr(player_api, "handle", refuse)
    with pytest.raises(ToolError, match=r"disk full.*; the playlists finished before it are done"):
        _call(committed, "mirrors_run")

    assert _nv_state(nv) == {"🛬 One": ["mf-A"]}
    with Session(committed) as s:
        assert [(m.name, m.player_id is not None) for m in list_mirrors(s)] == [("One", True), ("Two", False)]


def test_an_unreachable_player_is_a_clear_tool_error(committed, nv, player_api, monkeypatch):
    """No player at the URL: the tool says so (never masked, never a credential) and nothing is saved."""
    from airdrome.models import Playlist

    with socket.socket() as sock:  # a port nothing listens on
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    monkeypatch.setattr(settings, "navidrome_url", f"http://127.0.0.1:{port}")

    with pytest.raises(ToolError, match=rf"cannot reach http://127.0.0.1:{port}.*nothing was changed"):
        _call(committed, "playlist_create", name="Road")
    with Session(committed) as s:
        assert s.scalar(select(func.count()).select_from(Playlist)) == 0


def test_a_player_refusing_an_edit_saves_nothing_in_airdrome(committed, nv, player_api, monkeypatch):
    """The player answers an error on the write: the tool fails and airdrome's copy is left as it was."""
    from airdrome.models import PlaylistLink, PlaylistTrack
    from tests.test_playlist_names import _hub, _link, _nv_playlist, _track

    with Session(committed) as s:
        a, b = _track(s, nv, "A"), _track(s, nv, "B")
        _nv_playlist(nv, "p1", "Mix", ["A"])
        _link(s, _hub(s, "Mix", [a]), "p1", [a.id])
        s.commit()
        a_id, b_id = a.id, b.id
    real = player_api.handle

    def refuse(endpoint: str, q: dict) -> dict:
        if endpoint == "createPlaylist":
            return {"status": "failed", "error": {"code": 0, "message": "disk full"}}
        return real(endpoint, q)

    monkeypatch.setattr(player_api, "handle", refuse)
    with pytest.raises(ToolError, match="disk full"):
        _call(committed, "playlist_add", playlist_id="p1", track_ids=[b_id])
    with Session(committed) as s:
        assert s.scalar(select(func.count()).select_from(PlaylistTrack)) == 1
        assert s.scalars(select(PlaylistLink.synced_track_ids)).one() == [a_id]


def test_playlist_tools_need_the_players_api(committed, monkeypatch):
    """Through the player's database the player must be stopped: the tools refuse and say which setting."""
    monkeypatch.setattr(settings, "navidrome_playlists", "sqlite")
    with pytest.raises(ToolError, match="NAVIDROME_PLAYLISTS=subsonic"):
        _call(committed, "player_playlists")
    monkeypatch.setattr(settings, "navidrome_playlists", "subsonic")
    monkeypatch.setattr(settings, "navidrome_url", None)
    with pytest.raises(ToolError, match="NAVIDROME_URL"):
        _call(committed, "player_playlists")


def test_a_refused_playlist_edit_reaches_the_client_with_its_reason(committed, nv, player_api):
    """A `PlaylistEditError` is a tool error carrying its message."""
    from tests.test_playlist_names import _nv_playlist

    _nv_playlist(nv, "p1", "Mix", [])
    with pytest.raises(ToolError, match="a reorder must list every entry"):
        _call(committed, "playlist_reorder", playlist_id="p1", song_ids=["x"])


def test_a_write_whose_answer_is_lost_may_have_landed(committed, nv, player_api, monkeypatch):
    """The player applies the write and the answer never comes back: the tool must not say "nothing was
    changed", or the AI retries and adds the track twice."""
    from tests.test_playlist_names import _hub, _link, _nv_playlist, _nv_state, _track

    with Session(committed) as s:
        a, b = _track(s, nv, "A"), _track(s, nv, "B")
        _nv_playlist(nv, "p1", "Mix", ["A"])
        _link(s, _hub(s, "Mix", [a]), "p1", [a.id])
        s.commit()
        b_id = b.id
    real = player_api.handle

    def apply_then_drop(endpoint: str, q: dict) -> dict:
        answer = real(endpoint, q)
        if endpoint == "createPlaylist":
            raise ConnectionResetError("the answer is lost")  # the handler dies: no answer is sent
        return answer

    monkeypatch.setattr(player_api, "handle", apply_then_drop)
    with pytest.raises(
        ToolError, match=r"may have reached the player.*read the playlist before trying again"
    ):
        _call(committed, "playlist_add", playlist_id="p1", track_ids=[b_id])
    assert _nv_state(nv) == {"Mix": ["mf-A", "mf-B"]}  # it did land
