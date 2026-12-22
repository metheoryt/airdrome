"""The restore check (#84): a dump restored into a scratch database is compared with the live one."""

import shutil
import subprocess
from collections.abc import Iterator
from pathlib import Path

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

from airdrome.backup import (
    CONTAINER,
    decision_diff,
    drop_database,
    recreate_database,
    restore_dump,
    sibling_url,
    table_counts,
)
from airdrome.conf import settings
from airdrome.enums import DecisionKind
from airdrome.migrations import build_config
from airdrome.models import AirdromeBase, TrackFile
from alembic import command

from factories import add_pair, make_track, scratch_name


PAIR = {"a": '["A","x","","x"]', "b": '["B","x","","x"]', "kind": "same", "decided_at": "t", "origin": "mcp"}


def test_equal_documents_have_no_diff() -> None:
    """Two documents with the same entries, in any order, are equal."""
    other = {**PAIR, "b": '["C","x","","x"]'}
    assert decision_diff({"version": 3, "pairs": [PAIR, other]}, {"version": 3, "pairs": [other, PAIR]}) == {}


def test_a_missing_section_equals_an_empty_one() -> None:
    """A file written before a section existed (no `binds`) equals an export with `binds: []`."""
    assert decision_diff({"version": 3, "pairs": [PAIR], "binds": []}, {"version": 3, "pairs": [PAIR]}) == {}


def test_a_changed_entry_counts_on_both_sides() -> None:
    """An entry whose time changed is one only-restored and one only-kept entry of its section."""
    later = {**PAIR, "decided_at": "u"}
    assert decision_diff({"pairs": [PAIR]}, {"pairs": [later]}) == {"pairs": (1, 1)}
    assert decision_diff({"pairs": []}, {"pairs": [PAIR]}) == {"pairs": (0, 1)}


def _container_running() -> bool:
    """True when the database container the dump and restore exec into is running here."""
    if shutil.which("docker") is None:
        return False
    out = subprocess.run(
        ["docker", "inspect", "-f", "{{.State.Running}}", CONTAINER],
        capture_output=True,
        text=True,
        check=False,
    )
    return out.stdout.strip() == "true"


DUMP_SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "backup" / "dump-db.sh"

# A stand-in `docker` whose listing names the schema stamp first and then fills far more than a pipe holds,
# so a check that stops reading at the match always breaks the writer (with the real one, about 2% of runs).
FAKE_DOCKER = """#!/bin/bash
case "$*" in
    inspect*) echo true ;;
    *pg_dump*) echo dump ;;
    *--list*)
        echo '1; 0 1 TABLE DATA public {table} postgres'
        head -c 1000000 /dev/zero
        ;;
esac
"""


def _run_dump_script(tmp_path: Path, table: str) -> subprocess.CompletedProcess:
    """Run the dump script against the fake `docker`, whose dump holds the data of `table` only."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "docker").write_text(FAKE_DOCKER.format(table=table))
    (bin_dir / "docker").chmod(0o755)
    env = {"PATH": f"{bin_dir}:/usr/bin:/bin"}
    return subprocess.run(
        ["bash", str(DUMP_SCRIPT), str(tmp_path / "out")], env=env, capture_output=True, check=False
    )


def test_the_dump_check_reads_the_whole_listing(tmp_path: Path) -> None:
    """A good dump passes however much the listing still has to say after the line the check wants."""
    run = _run_dump_script(tmp_path, "alembic_version")

    assert run.returncode == 0, run.stderr
    assert (tmp_path / "out" / "airdrome.dump").exists()


def test_a_dump_without_the_schema_stamp_is_refused(tmp_path: Path) -> None:
    """A dump whose listing lacks the schema stamp fails the script and leaves no file behind."""
    run = _run_dump_script(tmp_path, "something_else")

    assert run.returncode == 6
    assert list((tmp_path / "out").iterdir()) == []


@pytest.fixture()
def databases() -> Iterator[tuple[str, str]]:
    """A source database with the models' schema and a scratch restore target, both dropped afterwards.

    Its own database, not the suite's: the dump reads committed rows, which the rolled-back test session
    never leaves behind.
    """
    base = str(settings.db_dsn)
    source, target = scratch_name("dump_source"), scratch_name("restore")
    recreate_database(base, source)
    engine = create_engine(sibling_url(base, source))
    with engine.begin() as conn:
        conn.execute(text("CREATE EXTENSION IF NOT EXISTS pg_trgm"))
    AirdromeBase.metadata.create_all(engine)
    engine.dispose()
    command.stamp(build_config(sibling_url(base, source)), "head")  # a real database carries its stamp
    yield source, target
    drop_database(base, source)
    drop_database(base, target)


@pytest.mark.skipif(not _container_running(), reason=f"needs the {CONTAINER} container")
def test_a_dump_restores_with_every_row(databases: tuple[str, str], tmp_path: Path) -> None:
    """The dump script's file restores through `restore_dump` with the same rows in every table."""
    base = str(settings.db_dsn)
    source, target = databases
    engine = create_engine(sibling_url(base, source))
    with Session(engine) as s:
        track = make_track(s, "Song", "Artist")
        s.add(TrackFile(source_path=tmp_path / "a.mp3", library_path=Path("Library/a.mp3"), track=track))
        add_pair(s, track, make_track(s, "Song", "Other"), DecisionKind.SAME)
        s.commit()
    engine.dispose()

    script = Path(__file__).resolve().parent.parent / "scripts" / "backup" / "dump-db.sh"
    env = {"AIRDROME_DB_NAME": source, "PATH": "/usr/bin:/bin"}
    subprocess.run(["bash", str(script), str(tmp_path / "out")], env=env, check=True)

    restore_dump(tmp_path / "out" / "airdrome.dump", base, target)
    restored = table_counts(sibling_url(base, target))
    assert restored == table_counts(sibling_url(base, source))
    assert (restored["trackfile.library_path"], restored["pairdecision"]) == (1, 1)
