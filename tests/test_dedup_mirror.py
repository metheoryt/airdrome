"""The retired decisions file (#84): nothing writes or restores it; `dedup-import` still reads it."""

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy import func, select
from sqlalchemy.orm import Session
from typer.testing import CliRunner

from airdrome.conf import Settings, settings
from airdrome.enums import DecisionKind, DecisionOrigin, Verdict, VerdictTarget
from airdrome.models import CanonChoice, Track, TrackAlias
from airdrome.normalize.dedup.decisions import (
    Canon,
    Decisions,
    Reject,
    VerdictDecision,
    alias_key,
    dump_v2,
    dump_v3,
    key_text,
    load_document,
    load_v2,
    pair,
    track_key,
)
from airdrome.normalize.dedup.mirror import readable_mirror, write_mirror
from airdrome.normalize.dedup.store import (
    DECISION_TABLES,
    PLAYLIST_TABLES,
    ImportCounts,
    export_decisions,
    import_decisions,
    import_document,
    import_legacy,
    load_pairs,
    load_rejects,
    load_verdicts,
)
from airdrome.terminal.app import app

from factories import add_pair, make_track, old_hash


SAME, DIFF = DecisionKind.SAME, DecisionKind.DIFFERENT
T0 = datetime(2021, 6, 1, tzinfo=UTC)
EMPTY_V3 = {
    "version": 3,
    "pairs": [],
    "canons": [],
    "verdicts": [],
    "rejects": [],
    "binds": [],
    "file_pairs": [],
    "labels": [],
    "follows": [],
    "seen": [],
    "mains": [],
}


@pytest.fixture()
def decisions_path(tmp_path, monkeypatch) -> Path:
    """The library's decisions file path, its parent not created yet — the real `.airdrome/` case."""
    path = tmp_path / "lib" / ".airdrome" / "decisions.json"
    monkeypatch.setattr(settings, "decisions_filepath", path)
    return path


@pytest.fixture()
def cli(session: Session, monkeypatch: pytest.MonkeyPatch):
    """Run the CLI on the test session; return its output, failing on a non-zero exit."""
    monkeypatch.setattr("airdrome.terminal.app.upgrade_to_head", lambda: None)
    monkeypatch.setattr("airdrome.terminal.app.Session", lambda *a, **k: session)

    def run(*args: str) -> str:
        result = CliRunner().invoke(app, list(args))
        assert result.exit_code == 0, result.output
        return result.output

    return run


def _read(path) -> dict:
    """A decisions file's JSON."""
    return json.loads(path.read_text(encoding="utf-8"))


def _two(s):
    """Two tracks a flag set would not join."""
    return make_track(s, "Song", "Artist", "Album A"), make_track(s, "Other", "Band", "Album B")


def _decision(t1, t2, kind=SAME, at=T0, origin=DecisionOrigin.MCP):
    """A Pair about two tracks."""
    return pair(key_text(track_key(t1)), key_text(track_key(t2)), kind, at, origin)


def _decision_rows(s: Session) -> int:
    """Rows in every decision and playlist-decision table."""
    return sum(
        s.scalar(select(func.count()).select_from(t)) or 0 for t in (*DECISION_TABLES, *PLAYLIST_TABLES)
    )


# --- retired: nothing writes the file, nothing restores from it ---


def test_no_write_touches_the_file(cli, session, decisions_path, tmp_path):
    """A decision committed through the CLI callback leaves no decisions file behind (#84)."""
    t1, t2 = _two(session)
    session.commit()
    archived = tmp_path / "archived.json"
    write_mirror(dump_v3(Decisions(pairs=[_decision(t1, t2)])), archived)

    cli("dedup-import", str(archived))

    assert len(load_pairs(session)) == 1  # the decision is in the DB
    assert not decisions_path.parent.exists()  # and nothing wrote the library's file


def test_land_and_dedup_restore_nothing(cli, session, decisions_path):
    """Empty decision tables stay empty through `land` and `dedup`, whatever file sits at the path (#84)."""
    t1, t2 = _two(session)
    session.commit()
    gone = Reject(key_text(("Gone", None, None)), T0, DecisionOrigin.MCP)
    write_mirror(dump_v3(Decisions(pairs=[_decision(t1, t2)], rejects=[gone])), decisions_path)
    before = decisions_path.read_bytes()

    cli("land")
    cli("dedup")

    assert _decision_rows(session) == 0
    assert session.scalars(select(Track.canon_id)).all() == [None, None]
    assert decisions_path.read_bytes() == before
    assert [p.name for p in decisions_path.parent.iterdir()] == ["decisions.json"]


# --- reading a file: `dedup-import` and the scripts ---


def test_import_then_export_reproduces_the_file(session, tmp_path):
    """import → export gives the file back byte for byte: the restore check compares exports, so it must."""
    path = tmp_path / "decisions.json"
    t1, t2 = _two(session)
    t3 = make_track(session, "Third", "Band")
    pairs = [
        _decision(t1, t2, SAME, T0),
        _decision(t2, t3, DIFF, T0 + timedelta(seconds=1), DecisionOrigin.IMPORT),
    ]
    canons = [Canon(key_text(track_key(t3)), T0 + timedelta(microseconds=7), DecisionOrigin.MIGRATED)]
    alias = key_text(("Gone", None, None))
    verdicts = [
        VerdictDecision(
            VerdictTarget.TRACK, key_text(track_key(t1)), Verdict.SKIP, "nope", T0, DecisionOrigin.MCP
        ),
        VerdictDecision(VerdictTarget.ALIAS, alias, Verdict.WANTED, None, T0, DecisionOrigin.MIGRATED),
    ]
    rejects = [Reject(alias, T0 + timedelta(seconds=2), DecisionOrigin.MCP)]
    write_mirror(dump_v3(Decisions(pairs, canons, verdicts, rejects)), path)
    original = path.read_bytes()

    assert import_document(session, load_document(_read(path))).created == 6
    write_mirror(export_decisions(session), path)

    assert path.read_bytes() == original


def test_v2_file_under_the_old_name_is_read(session, tmp_path):
    """Only `duplicates.json` (v2) beside the path: it is the one read, and it imports pairs and canons."""
    path = tmp_path / ".airdrome" / "decisions.json"
    t1, t2 = _two(session)
    old = path.with_name("duplicates.json")
    write_mirror(dump_v2([_decision(t1, t2)], [Canon(key_text(track_key(t1)), T0, DecisionOrigin.MCP)]), old)
    assert readable_mirror(path) == old

    assert import_document(session, load_document(_read(readable_mirror(path)))).created == 2
    assert len(load_pairs(session)) == 1
    assert session.scalars(select(CanonChoice)).one()


def test_import_brings_verdicts_and_rejects_by_key(session):
    """Verdicts and rejects come in by key, before or after any alias or track exists."""
    t = make_track(session, "Song", "Artist", "Album")
    alias = TrackAlias(title="Gone", artist="Band", album=None)
    session.add(alias)
    session.flush()
    doc = dump_v3(
        Decisions(
            verdicts=[
                VerdictDecision(
                    VerdictTarget.TRACK, key_text(track_key(t)), Verdict.SKIP, None, T0, DecisionOrigin.MCP
                )
            ],
            rejects=[Reject(key_text(alias_key(alias)), T0, DecisionOrigin.MCP)],
        )
    )

    assert import_document(session, load_document(doc)).created == 2

    assert [v.key for v in load_verdicts(session)] == [key_text(track_key(t))]
    assert [r.alias for r in load_rejects(session)] == [key_text(alias_key(alias))]
    assert export_decisions(session) == doc


def test_write_mirror_leaves_no_temp_file_behind(tmp_path):
    path = tmp_path / ".airdrome" / "decisions.json"

    write_mirror(EMPTY_V3 | {"pairs": [{"a": ["x", None, None, None]}]}, path)
    write_mirror(EMPTY_V3, path)

    assert [p.name for p in path.parent.iterdir()] == ["decisions.json"]
    assert _read(path) == EMPTY_V3


def test_import_v2_keeps_file_timestamps_and_newest_wins(session):
    t1, t2 = _two(session)
    t3 = make_track(session, "Third", "Band")
    add_pair(session, t1, t2, DIFF, at=T0 + timedelta(days=1))  # newer than the file's row: kept
    add_pair(session, t1, t3, DIFF, at=T0 - timedelta(days=1))  # older than the file's row: replaced

    counts = import_decisions(
        session, [_decision(t1, t2, SAME, T0), _decision(t1, t3, SAME, T0), _decision(t2, t3, SAME, T0)], []
    )

    assert counts == ImportCounts(created=1, replaced=1, kept=1)
    by_ends = {(p.a, p.b): p for p in load_pairs(session)}
    k1, k2, k3 = (key_text(track_key(t)) for t in (t1, t2, t3))
    assert by_ends[tuple(sorted((k1, k2)))].kind == DIFF
    assert by_ends[tuple(sorted((k1, k3)))].kind == SAME
    assert all(p.decided_at == T0 for p in by_ends.values() if p.kind == SAME)


def test_reimport_same_file_is_noop(session):
    t1, t2 = _two(session)
    doc = dump_v2([_decision(t1, t2)], [Canon(key_text(track_key(t1)), T0, DecisionOrigin.MCP)])
    first = import_decisions(session, *load_v2(doc))
    snapshot = export_decisions(session)
    second = import_decisions(session, *load_v2(doc))

    assert first == ImportCounts(created=2, replaced=0, kept=0)
    assert second == ImportCounts(created=0, replaced=0, kept=2)
    assert export_decisions(session) == snapshot


def test_import_rejects_a_pair_listed_twice(session):
    """Two rows for one pair at one time would let file order pick the kind: refused before any write."""
    t1, t2 = _two(session)

    with pytest.raises(ValueError, match="more than once"):
        import_decisions(session, [_decision(t1, t2, SAME), _decision(t2, t1, DIFF)], [])
    with pytest.raises(ValueError, match="more than once"):
        c = Canon(key_text(track_key(t1)), T0, DecisionOrigin.MCP)
        import_decisions(session, [], [c, c])

    assert load_pairs(session) == []


def test_import_clamps_a_future_decided_at_to_now(session):
    t1, t2 = _two(session)
    future = datetime(2100, 1, 1, tzinfo=UTC)

    import_decisions(
        session,
        [_decision(t1, t2, at=future)],
        [Canon(key_text(track_key(t1)), future, DecisionOrigin.IMPORT)],
    )

    now = datetime.now(UTC)
    [p] = load_pairs(session)
    assert p.decided_at <= now
    assert session.scalars(select(CanonChoice)).one().decided_at <= now


def test_import_legacy_file(session):
    """A version-less file: a twin group gives `same`, an all-NULL group `different`, in file order."""
    a = make_track(session, "A", "Band")
    b = make_track(session, "B", "Band")
    c = make_track(session, "C", "Band")
    d = make_track(session, "D", "Band")
    data = {
        "twins": {"members": [old_hash(a), old_hash(b)], "canon_hashes": [None, old_hash(a)]},
        "apart": {
            "members": [old_hash(c), old_hash(d), "gone"],
            "canon_hashes": [None, None, None],
        },
    }
    now = datetime(2026, 10, 19, tzinfo=UTC)  # the past: no clamping in play

    counts, converted = import_legacy(session, data, now)

    assert counts == ImportCounts(created=2, replaced=0, kept=0)
    assert converted.dropped == 1
    rows = {frozenset((p.a, p.b)): p for p in load_pairs(session)}
    key = {t: key_text(track_key(t)) for t in (a, b, c, d)}
    same = rows[frozenset((key[a], key[b]))]
    apart = rows[frozenset((key[c], key[d]))]
    assert (same.kind, apart.kind) == (SAME, DIFF)
    assert same.decided_at == now - timedelta(microseconds=1)
    assert apart.decided_at == now  # the later file entry is the newer decision, the last one is `now`
    assert {same.origin, apart.origin} == {DecisionOrigin.IMPORT}


@pytest.mark.parametrize("name", ["DECISIONS_FILEPATH", "DUPLICATES_FILEPATH"])
def test_mirror_path_env_names(monkeypatch, tmp_path, name):
    """The documented name and the old one both set the path; unset means `.airdrome/decisions.json`."""
    monkeypatch.setenv("DB_DSN", "postgresql+psycopg://u:p@localhost:5432/x")
    monkeypatch.setenv("LIBRARY_DIR", str(tmp_path / "lib"))
    monkeypatch.delenv("DECISIONS_FILEPATH", raising=False)
    monkeypatch.delenv("DUPLICATES_FILEPATH", raising=False)
    assert Settings(_env_file=None).decisions_file == tmp_path / "lib" / ".airdrome" / "decisions.json"

    monkeypatch.setenv(name, str(tmp_path / "elsewhere.json"))
    assert Settings(_env_file=None).decisions_file == tmp_path / "elsewhere.json"
