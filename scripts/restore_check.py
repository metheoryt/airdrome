"""Restore a database dump into a scratch database and check it against the live library (#84).

Usage: `uv run python scripts/restore_check.py DUMP [--decisions PATH] [--keep]`

DUMP is a file `scripts/backup/dump-db.sh` wrote — for the check that counts, one taken back out of a
real backup snapshot (`restic restore`), not the file still on disk. The check:

1. restores DUMP into `<db>_restore_check` beside DB_DSN's database (recreated; dropped afterwards
   unless `--keep`), and migrates it to head, as airdrome would on first use;
2. exports the restored database's decisions and compares them, entry by entry, with the live
   database's (or, with `--decisions FILE`, with a decisions file: airdrome no longer writes the
   library's, so that only proves a dump from before 2026-12-22 against it);
3. counts every table, and the files with a place on disk, in the restored and the live database.

Read-only against the live database and any decisions file. Exit 0 when the decisions are equal and
every count matches; 1 otherwise, with the differences printed. A live database written to after the
dump was taken differs by exactly those writes: run the check before the next import or edit, or read
each difference against what changed since.
"""

import argparse
import json
import sys
from pathlib import Path

from sqlalchemy import create_engine
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session

from airdrome.backup import decision_diff, drop_database, restore_dump, sibling_url, table_counts
from airdrome.conf import settings
from airdrome.migrations import upgrade_to_head
from airdrome.normalize.dedup.store import export_decisions


def _decisions(url: str) -> dict:
    """The decisions export (a v3 document) of the database at `url`, as JSON would read it back."""
    engine = create_engine(url)
    try:
        with Session(engine) as s:
            # Round-trip through JSON so tuples and lists compare as a file holds them.
            return json.loads(json.dumps(export_decisions(s)))
    finally:
        engine.dispose()


def main() -> int:
    """Run the check; return the exit code."""
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("dump", type=Path)
    ap.add_argument("--decisions", type=Path, default=None, help="compare with this file, not the live DB")
    ap.add_argument("--keep", action="store_true", help="keep the scratch database for inspection")
    args = ap.parse_args()

    live = str(settings.db_dsn)
    scratch_name = f"{make_url(live).database}_restore_check"
    scratch = sibling_url(live, scratch_name)

    print(f"restoring {args.dump} into {scratch_name}")
    restore_dump(args.dump, live, scratch_name)
    try:
        upgrade_to_head(scratch)
        restored = _decisions(scratch)
        if args.decisions:
            against = str(args.decisions)
            kept = json.loads(args.decisions.read_text(encoding="utf-8"))
        else:
            against = "the live database"
            kept = _decisions(live)
        diff = decision_diff(restored, kept)
        counts_restored, counts_live = table_counts(scratch), table_counts(live)
    finally:
        if not args.keep:
            drop_database(live, scratch_name)

    ok = True
    if diff:
        ok = False
        print(f"decisions DIFFER from {against} (section: only restored / only there):")
        for section, (only_a, only_b) in diff.items():
            print(f"  {section}: {only_a} / {only_b}")
    else:
        sections = sum(len(v) for v in restored.values() if isinstance(v, list))
        print(f"decisions equal to {against}: {sections} entries")

    print(f"{'table':32} {'restored':>10} {'live':>10}")
    for table in counts_restored:
        a, b = counts_restored[table], counts_live.get(table)
        # The restored copy is migrated to head; a live database not yet migrated lacks the newer
        # tables, which the migration creates empty: that is no difference.
        same = a == b or (b is None and a == 0)
        mark = "" if same else "  <- differs"
        ok = ok and same
        print(f"{table:32} {a if a is not None else '-':>10} {b if b is not None else '-':>10}{mark}")
    print("OK: the restore is complete" if ok else "NOT OK: see the differences above")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
