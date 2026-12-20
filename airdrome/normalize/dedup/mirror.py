"""Durable mirror of the owner's decisions (`decisions.json`), colocated with the library.

The owner's decisions (pair decisions, canon choices, wanted verdicts, alias rejects and binds, and the
rest of `DECISION_TABLES`) are real human work, but the Postgres DB is disposable — it is recreated on
any schema change. So the DB is the working copy and this JSON file is the durable mirror: one-directional
(DB → file), rewritten in full (a version 3 document, see `decisions.dump_v3`) after every commit that
touched a decision, and read back only into empty tables.
The file was called `duplicates.json` while it held only dedup decisions; that name is still read.

**The snapshot and the write are deliberately split.** `stash_mirror_snapshot` (in `store`) exports
the tables inside the writing transaction, where the pending inserts and updates are already visible;
the `after_commit` listener installed here only serializes that dict to disk. Exporting in the listener
instead would emit SQL with no transaction open — SQLAlchemy would silently start one that nothing
closes — and writing before the commit would let a rollback leave the file ahead of the DB.

The mirror is always the *whole* tables, never a delta, and empty tables write the empty v3 document
rather than skipping: a stale file left behind would re-seed the next empty DB.
"""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path

from sqlalchemy import event, literal, select
from sqlalchemy.orm import Session

from airdrome.console import console
from airdrome.models import Base

from .decisions import Decisions, is_legacy, load_document
from .store import DECISION_TABLES, MIRROR_SNAPSHOT_KEY, PLAYLIST_TABLES, import_decisions


# The mirror's name before it held every decision; read when the new file is absent, never written.
LEGACY_NAME = "duplicates.json"


def readable_mirror(path: Path) -> Path:
    """The file to read the mirror from: `path`, or the old `duplicates.json` beside it when only that exists.

    Writes always go to `path`, so the first commit that touches a decision moves the library onto the
    new name and leaves the old file as it was.
    """
    legacy = path.with_name(LEGACY_NAME)
    if not path.exists() and path.name != LEGACY_NAME and legacy.exists():
        return legacy
    return path


def is_live_mirror(path: Path, live: Path) -> bool:
    """True when `path` is the library's mirror `live` or the old-named file read in its place."""
    return path.resolve() in {live.resolve(), live.with_name(LEGACY_NAME).resolve()}


def write_mirror(data: dict[str, object], path: Path) -> None:
    """Replace `path` with `data`, atomically.

    The temp file goes in the *target* directory on purpose: `os.replace` is only
    atomic within one filesystem, and the system temp dir is usually another one.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".decisions-", suffix=".json")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False, indent=2, sort_keys=True)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def install_mirror(session: Session, path: Path) -> None:
    """Keep `path` in step with every commit that changed a decision."""

    @event.listens_for(session, "after_commit")
    def _write_snapshot(sess: Session) -> None:
        data = sess.info.pop(MIRROR_SNAPSHOT_KEY, None)
        if data is None:  # this commit touched no decision
            return
        try:
            write_mirror(data, path)
        except OSError as exc:
            # The DB commit already landed and the next one rewrites the file, so a
            # failed mirror write is recoverable — warn rather than unwind.
            console.print(f"[yellow]Could not write the decisions mirror {path}: {exc}[/yellow]")

    @event.listens_for(session, "after_soft_rollback")
    def _drop_snapshot(sess: Session, previous_transaction: object) -> None:
        # Otherwise a snapshot that never landed would be written by the next
        # unrelated commit, putting the file ahead of the DB.
        sess.info.pop(MIRROR_SNAPSHOT_KEY, None)


def _empty(session: Session, table: type[Base]) -> bool:
    """True when `table` holds no row."""
    return session.scalar(select(literal(1)).select_from(table).limit(1)) is None


def restore_if_empty(session: Session, path: Path) -> int:
    """Seed empty decision tables from the mirror at `path`; returns the rows restored (every kind).

    Only into empty tables, which is what keeps this from fighting the DB; the case this exists for is
    tables wiped from outside the app — a schema rebuild. The track, alias and file decisions
    (`DECISION_TABLES`) restore together, only when every one of them is empty; the playlist follows and
    the seen sets (`PLAYLIST_TABLES`) each restore whenever their own table is empty, so a DB that already
    had decisions when follows arrived still gets them back. Reads a v2 or v3 document, from the old
    `duplicates.json` when only that exists. A missing file or an empty `{}` is a no-op. Caller commits.

    Loud on anything else it cannot restore faithfully: an unparsable file raises, and so does the old
    version-less group format. Importing nothing from that one would let the next commit overwrite the
    old groups with an empty document, so the file is left untouched and the owner converts it.
    """
    decisions = all(_empty(session, t) for t in DECISION_TABLES)
    follows, seen = (_empty(session, t) for t in PLAYLIST_TABLES)
    if not (decisions or follows or seen):
        return 0
    path = readable_mirror(path)
    if not path.exists():
        return 0
    data = json.loads(path.read_text(encoding="utf-8"))
    if data == {}:
        return 0
    if is_legacy(data):
        raise ValueError(
            f"{path} holds dedup groups in the old version-less format; it was not restored and is left "
            "untouched. Convert them from the OLD database, before recreating it: "
            "`uv run python scripts/migrate_dedup_groups.py OUT`, then move OUT to this path. If the "
            "database is already recreated, restore the old one from its dump (pg_dump) and convert from "
            "that. `airdrome dedup-import <file>` is only for an archived legacy file elsewhere, "
            "never this one"
        )
    d = load_document(data)
    if not decisions:
        d = Decisions(follows=d.follows, seen=d.seen)
    counts = import_decisions(
        session,
        d.pairs,
        d.canons,
        d.verdicts,
        d.rejects,
        d.file_pairs,
        d.labels,
        d.follows if follows else (),
        d.seen if seen else (),
        d.mains,
        d.binds,
    )
    if counts.created:
        console.print(f"[dim]Restored {counts.created} owner decision(s) from {path}[/dim]")
    return counts.created
