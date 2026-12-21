"""Checking a database dump by restoring it (#84): the backup is trusted only once a restore was checked.

`scripts/backup/dump-db.sh` writes the dump; `scripts/restore_check.py` restores one into a scratch
database with these functions and compares it with the live one. Postgres client tools run inside the
database's container (`docker exec`), as in the dump script, so the host needs none.
"""

import json
import os
import subprocess
from pathlib import Path

from sqlalchemy import create_engine, func, select, text
from sqlalchemy.engine import make_url

from airdrome.models import AirdromeBase, TrackFile


CONTAINER = os.environ.get("AIRDROME_DB_CONTAINER", "airdrome-db-1")


def sibling_url(url: str, name: str) -> str:
    """`url` with its database swapped for `name` (same server, same credentials)."""
    return make_url(url).set(database=name).render_as_string(hide_password=False)


def recreate_database(url: str, name: str) -> None:
    """Drop the database `name` on `url`'s server, if there, and create it empty."""
    admin = create_engine(url, isolation_level="AUTOCOMMIT")
    try:
        with admin.connect() as conn:
            conn.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
            conn.execute(text(f'CREATE DATABASE "{name}"'))
    finally:
        admin.dispose()


def drop_database(url: str, name: str) -> None:
    """Drop the database `name` on `url`'s server, if there."""
    admin = create_engine(url, isolation_level="AUTOCOMMIT")
    try:
        with admin.connect() as conn:
            conn.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
    finally:
        admin.dispose()


def restore_dump(dump: Path, url: str, name: str, container: str = CONTAINER) -> None:
    """Restore the custom-format `dump` into a fresh database `name` on `url`'s server; raise on any error."""
    recreate_database(url, name)
    user = make_url(url).username or "postgres"
    with dump.open("rb") as fh:
        subprocess.run(
            [
                "docker",
                "exec",
                "-i",
                container,
                "pg_restore",
                "-U",
                user,
                "-d",
                name,
                "--no-owner",
                "--exit-on-error",
            ],
            stdin=fh,
            check=True,
        )


def table_counts(url: str) -> dict[str, int | None]:
    """Rows in every model table at `url` (None for a table the database lacks), plus placed files.

    `trackfile.library_path` is the one record of where each file sits on disk, so the files that have
    one are counted on their own line.
    """
    engine = create_engine(url)
    try:
        with engine.connect() as conn:
            counts: dict[str, int | None] = {}
            for table in AirdromeBase.metadata.sorted_tables:
                exists = conn.execute(text("SELECT to_regclass(:t)"), {"t": table.name}).scalar()
                counts[table.name] = (
                    conn.execute(select(func.count()).select_from(table)).scalar() if exists else None
                )
            counts["trackfile.library_path"] = conn.execute(
                select(func.count()).where(TrackFile.library_path.is_not(None))
            ).scalar()
            return counts
    finally:
        engine.dispose()


def decision_diff(restored: dict, kept: dict) -> dict[str, tuple[int, int]]:
    """Per decisions-file section, (entries only in `restored`, entries only in `kept`); empty when equal.

    Both are v3 documents; an entry is compared whole, as its canonical JSON text. A section one side
    lacks is empty there: v3 sections are optional, and a file written before a section existed has none.
    """
    out: dict[str, tuple[int, int]] = {}
    for section in sorted(set(restored) | set(kept)):
        a, b = restored.get(section, []), kept.get(section, [])
        if not isinstance(a, list) or not isinstance(b, list):
            if a != b:
                out[section] = (1, 1)
            continue
        texts_a = {json.dumps(e, sort_keys=True, ensure_ascii=False) for e in a}
        texts_b = {json.dumps(e, sort_keys=True, ensure_ascii=False) for e in b}
        if texts_a != texts_b:
            out[section] = (len(texts_a - texts_b), len(texts_b - texts_a))
    return out
