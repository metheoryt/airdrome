"""scripts/carry_over_decisions.py against a throwaway copy of the OLD schema, never the live DB.

The old tables are rebuilt by hand in their own Postgres schema of the test DB (the models can no longer
create them), filled the way the old ORM stored them — enum NAMES, `match_method = 'MANUAL'` — and the
script runs in a fresh process with `search_path` pointing there.
"""

import importlib.util
import json
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path

import pytest
from sqlalchemy import text

from airdrome.conf import settings
from airdrome.enums import DecisionKind, DecisionOrigin, Verdict
from airdrome.models import TrackAlias
from airdrome.normalize.dedup.decisions import dump_v2, key_text, load_v3, pair
from airdrome.normalize.dedup.mirror import restore_if_empty, write_mirror
from airdrome.normalize.dedup.store import is_rejected
from airdrome.wanted.verdicts import alias_verdicts, group_verdicts

from factories import make_track


SCRIPT = Path(__file__).parent.parent / "scripts" / "carry_over_decisions.py"
SCHEMA = "old_schema_carry_over"
T1 = datetime(2025, 5, 1, tzinfo=UTC)
T2 = datetime(2025, 6, 1, tzinfo=UTC)

# The parts of the pre-#14 schema the script reads, as the squashed migration created them.
OLD_DDL = f"""
CREATE SCHEMA {SCHEMA};
SET LOCAL search_path TO {SCHEMA};  -- LOCAL: the pooled connection must not keep it
CREATE TABLE track (id serial PRIMARY KEY, title varchar NOT NULL, artist varchar, album varchar,
                    album_artist varchar);
CREATE TABLE trackalias (id serial PRIMARY KEY, title varchar, artist varchar, album varchar,
                         track_id integer REFERENCES track(id), match_method varchar(11));
CREATE TABLE wantedverdict (id serial PRIMARY KEY,
    track_id integer UNIQUE REFERENCES track(id) ON DELETE CASCADE,
    alias_id integer UNIQUE REFERENCES trackalias(id) ON DELETE CASCADE,
    verdict varchar(6) NOT NULL, note varchar, decided_at timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT ck_wantedverdict_one_target CHECK ((track_id IS NOT NULL) <> (alias_id IS NOT NULL)));
"""
OLD_ROWS = """
INSERT INTO track (id, title, artist, album, album_artist) VALUES
    (1, 'Café', NULL, 'Album', NULL), (2, 'Other', 'Band', NULL, 'Band');
INSERT INTO trackalias (id, title, artist, album, track_id, match_method) VALUES
    (1, 'Gone', 'Nobody', NULL, NULL, 'MANUAL'),    -- rejected
    (2, 'Gone', 'Nobody', NULL, NULL, 'MANUAL'),    -- same key (NULLs repeat): one reject
    (3, 'Lost', NULL, NULL, NULL, NULL),             -- merely unmatched
    (4, 'Bound', 'Band', 'X', 2, 'MANUAL'),          -- a manual bind, not a reject
    (5, 'Maybe', 'Someone', NULL, NULL, 'TAGS_FUZZY'),
    (6, NULL, 'Untitled', NULL, NULL, 'MANUAL');     -- a rejected alias with no title
INSERT INTO wantedverdict (track_id, alias_id, verdict, note, decided_at) VALUES
    (1, NULL, 'SKIP', 'live only', '2025-05-01T00:00:00+00'),
    (NULL, 3, 'WANTED', NULL, '2025-05-01T00:00:00+00'),
    (NULL, 5, 'SKIP', NULL, '2025-06-01T00:00:00+00');
"""


@pytest.fixture()
def old_dsn(test_engine):
    """A DSN onto a schema of the test DB holding the old tables; dropped afterwards."""
    assert test_engine.url.database.endswith("_test")  # never anything but the test DB
    with test_engine.begin() as conn:
        conn.execute(text(f"DROP SCHEMA IF EXISTS {SCHEMA} CASCADE"))
        conn.exec_driver_sql(OLD_DDL)
        conn.exec_driver_sql(OLD_ROWS)
    url = test_engine.url.update_query_dict({"options": f"-csearch_path={SCHEMA}"})
    yield url.render_as_string(hide_password=False)
    with test_engine.begin() as conn:
        conn.execute(text(f"DROP SCHEMA {SCHEMA} CASCADE"))


def _run(*args: str) -> subprocess.CompletedProcess:
    """Run the script in a fresh process (as the owner would)."""
    return subprocess.run([sys.executable, str(SCRIPT), *args], capture_output=True, text=True, check=False)


def _load_script():
    """Import the script as a module."""
    spec = importlib.util.spec_from_file_location("carry_over_decisions", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_carries_verdicts_and_rejects_into_the_mirror(old_dsn, session, tmp_path) -> None:
    """Old verdicts and rejects come out keyed by names, merged with the v2 mirror's pairs."""
    mirror = tmp_path / "duplicates.json"
    a, b = key_text(("Café", None, "Album", None)), key_text(("Other", "Band", None, "Band"))
    write_mirror(dump_v2([pair(a, b, DecisionKind.SAME, T1, DecisionOrigin.MCP)], []), mirror)
    out = tmp_path / "decisions.v3.json"

    run = _run(str(out), "--mirror", str(mirror), "--dsn", old_dsn)

    assert run.returncode == 0, run.stderr
    assert "1 track verdict(s), 2 alias verdict(s), 3 reject(s); 1 row(s) collapsed" in run.stdout
    doc = json.loads(out.read_text(encoding="utf-8"))
    assert doc["version"] == 3 and len(doc["pairs"]) == 1
    assert [(v["kind"], v["key"], v["verdict"], v["note"], v["origin"]) for v in doc["verdicts"]] == [
        ("alias", ["Lost", None, None], "wanted", None, "migrated"),
        ("alias", ["Maybe", "Someone", None], "skip", None, "migrated"),
        ("track", ["Café", None, "Album", None], "skip", "live only", "migrated"),
    ]
    assert sorted(json.dumps(r["alias"]) for r in doc["rejects"]) == [
        '["Gone", "Nobody", null]',
        '[null, "Untitled", null]',
    ]

    # The file restores into the new schema and every decision finds its rows again by key.
    cafe = make_track(session, "Café", None, "Album")
    session.add_all(
        [
            TrackAlias(title="Gone", artist="Nobody", album=None),
            TrackAlias(title="Lost", artist=None, album=None),
        ]
    )
    session.flush()
    assert restore_if_empty(session, out) == 6
    assert group_verdicts(session) == {cafe.id: Verdict.SKIP}
    lost = session.query(TrackAlias).filter_by(title="Lost").one()
    assert alias_verdicts(session) == {lost.id: Verdict.WANTED}
    rejected = session.query(TrackAlias.title).filter(is_rejected()).all()
    assert rejected == [("Gone",)]


def test_refuses_the_new_schema(test_engine, tmp_path) -> None:
    """Run against a database already on the keyed tables, it writes nothing."""
    out = tmp_path / "out.json"

    run = _run(
        str(out), "--mirror", str(tmp_path / "none.json"), "--dsn", test_engine.url.render_as_string(False)
    )

    assert run.returncode == 2
    assert "new schema" in run.stderr
    assert not out.exists()


def test_refuses_an_existing_or_live_out_before_connecting(monkeypatch, tmp_path, capsys) -> None:
    module = _load_script()

    def boom(*args, **kwargs):
        raise AssertionError("connected")

    monkeypatch.setattr(module, "create_engine", boom)
    monkeypatch.setattr(settings, "decisions_filepath", tmp_path / "lib" / "decisions.json")
    for refused in (tmp_path / "lib" / "decisions.json", tmp_path / "lib" / "duplicates.json"):
        assert module.main([str(refused)]) == 2
        assert "live mirror path" in capsys.readouterr().err
    existing = tmp_path / "exists.json"
    existing.write_text("{}")
    assert module.main([str(existing)]) == 2


def test_runs_read_only_and_never_commits(old_dsn, tmp_path, monkeypatch) -> None:
    """The one transaction starts read-only and is rolled back, never committed."""
    module = _load_script()
    seen: list[str] = []
    real = module.create_engine

    def spying_engine(dsn: str):
        engine = real(old_dsn)
        from sqlalchemy import event

        @event.listens_for(engine, "before_cursor_execute")
        def _sql(conn, cursor, statement, *args) -> None:
            seen.append(statement)

        @event.listens_for(engine, "commit")
        def _commit(conn) -> None:
            seen.append("COMMIT")

        @event.listens_for(engine, "rollback")
        def _rollback(conn) -> None:
            seen.append("ROLLBACK")

        return engine

    monkeypatch.setattr(module, "create_engine", spying_engine)
    out = tmp_path / "out.json"
    assert module.main([str(out), "--mirror", str(tmp_path / "none.json"), "--dsn", "ignored"]) == 0
    sql = [s for s in seen if s not in {"COMMIT", "ROLLBACK"}]
    assert sql[0] == "SET TRANSACTION READ ONLY"
    assert "COMMIT" not in seen and "ROLLBACK" in seen
    assert load_v3(json.loads(out.read_text())).pairs == []


def test_merge_keeps_the_newer_row_per_key() -> None:
    """A key both name: the strictly newer row wins; on a tie the mirror's row is kept and reported."""
    module = _load_script()
    from airdrome.enums import VerdictTarget
    from airdrome.normalize.dedup.decisions import Decisions, Reject, VerdictDecision

    k = key_text(("Lost", None, None))
    mine = VerdictDecision(VerdictTarget.ALIAS, k, Verdict.SKIP, None, T2, DecisionOrigin.MCP)
    old = VerdictDecision(VerdictTarget.ALIAS, k, Verdict.WANTED, None, T1, DecisionOrigin.MIGRATED)
    carried = module.CarryOver(Decisions(verdicts=[old], rejects=[Reject(k, T1, DecisionOrigin.MIGRATED)]))

    merged = module.merge(Decisions(verdicts=[mine], rejects=[Reject(k, T1, DecisionOrigin.MCP)]), carried)

    assert merged.decisions.verdicts == [mine]
    assert merged.decisions.rejects == [Reject(k, T1, DecisionOrigin.MCP)]
    assert len(merged.kept_from_mirror) == 2
