"""The migrations are the only way the schema changes (#84): they build the models' schema, in one line.

The rest of the suite builds its schema with `create_all`, so without these tests a model change with
no revision, or a revision edited after a database applied it, passes every other test and breaks
only the live database (#88 did the second: the live DB stayed stamped at head without `aliasbind`).
"""

import hashlib
from collections.abc import Iterator
from pathlib import Path

import pytest
from alembic.autogenerate import compare_metadata
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy import create_engine, text

from airdrome.conf import settings
from airdrome.migrations import build_config
from airdrome.models import AirdromeBase
from alembic import command


VERSIONS = Path(__file__).resolve().parent.parent / "alembic" / "versions"

# Every revision file as it was when it shipped. A revision a database has applied is never edited:
# a change goes into a new revision on top. Adding a revision means adding its line here.
SHIPPED = {
    "2026_12_01_initial_schema.py": "7000aaaf391b689dda90566cabbfe728d320f01b3272f834d58e3471ebf08e0c",
    "2026_12_21_alias_bind.py": "3b11fde171b58ed2ea6bdf2d1ba757ec0259258a06b04e6363684c7451ae1c72",
    "2026_12_22_playlist_source_key.py": "c99cb0e98a089b2c29d8b32736beb4d58e24dc2ce61c61d1cbb3ffc302146070",
    "2026_12_22_playlist_copies.py": "38c830a6199648a17dff56e5c807d8914afece12752a12bf57e3a1bb3b27abf8",
}


@pytest.fixture(scope="module")
def scratch_url() -> Iterator[str]:
    """A fresh, empty database beside DB_DSN's, dropped afterwards."""
    base, db_name = str(settings.db_dsn).rsplit("/", 1)
    name = f"{db_name}_migrations"
    admin = create_engine(str(settings.db_dsn), isolation_level="AUTOCOMMIT")
    with admin.connect() as conn:
        conn.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
        conn.execute(text(f'CREATE DATABASE "{name}"'))
    yield f"{base}/{name}"
    with admin.connect() as conn:
        conn.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
    admin.dispose()


def _diff(url: str) -> list:
    """What autogenerate would still add to bring the database at `url` to the models."""
    engine = create_engine(url)
    try:
        with engine.connect() as conn:
            return compare_metadata(
                MigrationContext.configure(conn, opts={"compare_type": True}), AirdromeBase.metadata
            )
    finally:
        engine.dispose()


def test_upgrade_head_builds_the_models_schema(scratch_url: str) -> None:
    """An empty database upgraded to head has exactly the models' schema: no model change lacks a revision."""
    command.upgrade(build_config(scratch_url), "head")
    assert _diff(scratch_url) == []


def test_downgrade_to_base_and_back(scratch_url: str) -> None:
    """Every revision's downgrade runs, and upgrading again lands on the models' schema."""
    cfg = build_config(scratch_url)
    command.upgrade(cfg, "head")
    command.downgrade(cfg, "base")
    command.upgrade(cfg, "head")
    assert _diff(scratch_url) == []


def test_playlists_fed_by_a_source_are_named_by_the_migration(scratch_url: str) -> None:
    """The step to #93 ties each playlist named like a seen set or a follow to that source, and no other."""
    cfg = build_config(scratch_url)
    command.downgrade(cfg, "base")
    command.upgrade(cfg, "24aa65ea14fc")
    engine = create_engine(scratch_url)
    try:
        with engine.begin() as conn:
            conn.execute(
                text(
                    "insert into playlist (name, name_key)"
                    " values ('Liked','liked'),('Mix','mix'),('Own','own')"
                )
            )
            conn.execute(
                text(
                    "insert into playlistseen (service, name_key, track_ids)"
                    " values ('apple','mix','[]'),('spotify','mix','[]'),('apple','mix1','[]')"
                )
            )
            conn.execute(
                text(
                    "insert into followedplaylist (service, name_key, name, mode, decided_at, origin)"
                    " values ('spotify','liked','Liked','NEW_ONLY', now(), 'CLI')"
                )
            )
        command.upgrade(cfg, "head")
        with engine.connect() as conn:
            rows = conn.execute(text("select name, source_key from playlist order by name")).all()
        assert [tuple(r) for r in rows] == [("Liked", "liked"), ("Mix", "mix"), ("Own", None)]
    finally:
        engine.dispose()
        command.downgrade(cfg, "base")
        command.upgrade(cfg, "head")


def test_revisions_form_one_line() -> None:
    """One head: two revisions on the same parent would leave a database unable to say where it stands."""
    assert len(ScriptDirectory.from_config(build_config("postgresql://unused")).get_heads()) == 1


def test_shipped_revisions_are_never_edited() -> None:
    """Every revision file matches the hash it shipped with, and every one has a hash."""
    found = {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in VERSIONS.glob("*.py")}
    assert set(found) == set(SHIPPED), (
        "a new revision adds its sha256 to SHIPPED; a shipped one is never removed"
    )
    edited = sorted(name for name, digest in found.items() if digest != SHIPPED[name])
    assert edited == [], "a shipped revision was edited: put the change in a new revision on top"
