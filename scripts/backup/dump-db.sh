#!/bin/bash
# scripts/backup/dump-db.sh — dump the airdrome database to one file, for a file backup to carry (#84).
#
# Usage: dump-db.sh OUT_DIR
#   Writes OUT_DIR/airdrome.dump (mode 600), replacing the previous one only once the new one is proven
#   readable. Meant as the pre-backup step of a scheduled file backup (restic's run-before), so the
#   backup stores a consistent dump instead of the database's live files.
#
# Environment (defaults fit the repo's docker-compose.yml started from a checkout named `airdrome`):
#   AIRDROME_DB_CONTAINER  container running Postgres     (airdrome-db-1)
#   AIRDROME_DB_NAME       database to dump                (airdrome)
#   AIRDROME_DB_USER       role pg_dump connects as        (postgres)
#
# WHY THE WHOLE DATABASE. Only evidence and the owner's decisions must survive (docs/model.md); the
# projection can be rebuilt. But the dump takes ~2 s and ~210 MB (2026-12-21), while a rebuild of the
# projection is `land` + `dedup`, about an hour. A whole dump is the superset and restores ready to use.
#
# WHY pg_dump INSIDE THE CONTAINER. The host need not have Postgres client tools, and the container's
# pg_dump always matches its server's version. pg_dump reads one transaction snapshot, so the dump is
# consistent even while airdrome writes.
#
# WHY -Fc -Z0. The custom format lets pg_restore check the file and restore table by table;
# no compression keeps unchanged rows byte-identical from one day to the next, so the backup's
# deduplication stores only what changed (restic compresses on its own).
#
# RESTORE: scripts/restore_check.py restores a dump into a scratch database and checks it; README
# *Backup and restore* has the recipe for putting one back as the live database.
#
# FAILS LOUDLY (set -e): a failed dump must fail the backup run, never leave yesterday's file looking
# like today's. Exit codes: 2 usage · 5 the container is not running · 6 the dump failed its check.
set -euo pipefail

[ $# -eq 1 ] || { echo "usage: $0 OUT_DIR" >&2; exit 2; }
OUT_DIR=$1
CONTAINER=${AIRDROME_DB_CONTAINER:-airdrome-db-1}
DB=${AIRDROME_DB_NAME:-airdrome}
DB_USER=${AIRDROME_DB_USER:-postgres}

running=$(docker inspect -f '{{.State.Running}}' "$CONTAINER" 2>/dev/null || true)
[ "$running" = true ] || { echo "container $CONTAINER is not running" >&2; exit 5; }

install -d -m 0700 "$OUT_DIR"
tmp=$(mktemp "$OUT_DIR/.airdrome-XXXXXX.dump")
trap 'rm -f "$tmp"' EXIT

docker exec "$CONTAINER" pg_dump -U "$DB_USER" --format=custom --compress=0 "$DB" >"$tmp"

# The check reads the whole file back through pg_restore (to SQL, thrown away: ~0.5 s), and the table of
# contents must hold the schema stamp. `--list` alone reads only the table of contents at the head of
# the file and passes a truncated dump (measured 2026-12-21); a full read fails on it.
#
# The listing is taken whole before it is searched: piped into `grep -q`, which leaves at the first match,
# pg_restore died of SIGPIPE on its next write and pipefail failed a good dump (35 of 2000, 2026-12-22).
if ! docker exec -i "$CONTAINER" pg_restore --file=/dev/null <"$tmp" ||
    ! toc=$(docker exec -i "$CONTAINER" pg_restore --list <"$tmp") ||
    [[ $toc != *'TABLE DATA public alembic_version'* ]]; then
    echo "the dump of $DB failed its check (pg_restore --list)" >&2
    exit 6
fi

chmod 600 "$tmp"
mv -f "$tmp" "$OUT_DIR/airdrome.dump"
trap - EXIT
echo "dumped $DB to $OUT_DIR/airdrome.dump ($(du -h "$OUT_DIR/airdrome.dump" | cut -f1))"
