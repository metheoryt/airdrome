"""One-off carry-over of the wanted verdicts and alias rejects from the OLD schema into a v3 decisions file.

Usage: `uv run python scripts/carry_over_decisions.py OUT [--mirror PATH] [--dsn DSN]`.

Before #14 a wanted verdict pointed at a track or alias row id, and a reject was only an alias with no track
and `match_method = 'MANUAL'`; both exist only in that database and die with it. Run this against the old
database BEFORE recreating it. It reads the verdicts (joined to their track or alias, so each is named by
key) and the rejects with raw SQL, merges them into the current mirror (`--mirror`, default the library's
`decisions.json`, else the old `duplicates.json`; v2 or v3) and writes the result to OUT as a v3 document.
Rejects had no time in the old schema: they are decided now. Every carried row has origin `migrated`.

Read-only against the DB: the first statement is `SET TRANSACTION READ ONLY`, nothing is committed and the
transaction is rolled back. It never applies migrations. `OUT` must not exist and must not be the live
mirror path (either name); review the printed report, then move OUT to the mirror path by hand.
"""

import argparse
import json
import sys
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

from sqlalchemy import Connection, create_engine, text

from airdrome.conf import settings
from airdrome.enums import DecisionOrigin, Verdict, VerdictTarget
from airdrome.normalize.dedup.decisions import (
    Decisions,
    Reject,
    VerdictDecision,
    dump_v3,
    key_text,
    load_document,
)
from airdrome.normalize.dedup.legacy import check_out
from airdrome.normalize.dedup.mirror import readable_mirror, write_mirror


TRACK_VERDICTS = text(
    "SELECT t.title, t.artist, t.album, t.album_artist, v.verdict, v.note, v.decided_at"
    " FROM wantedverdict v JOIN track t ON t.id = v.track_id"
)
ALIAS_VERDICTS = text(
    "SELECT a.title, a.artist, a.album, v.verdict, v.note, v.decided_at"
    " FROM wantedverdict v JOIN trackalias a ON a.id = v.alias_id"
)
# SQLAlchemy stores a non-native enum by member NAME ('MANUAL'); the value spelling is accepted too.
REJECTS = text(
    "SELECT title, artist, album FROM trackalias"
    " WHERE track_id IS NULL AND match_method IN ('MANUAL', 'manual')"
)


@dataclass
class CarryOver:
    """What the carry-over read and merged."""

    decisions: Decisions
    track_verdicts: int = 0
    alias_verdicts: int = 0
    rejects: int = 0
    collapsed: int = 0  # rows naming a key another row already named (aliases may share a key)
    kept_from_mirror: list[str] = field(default_factory=list)


def _verdict(raw: str) -> Verdict:
    """A `Verdict` from its stored name ('SKIP') or value ('skip')."""
    return Verdict[raw] if raw in Verdict.__members__ else Verdict(raw)


def is_old_schema(conn: Connection) -> bool:
    """True when `wantedverdict` still has the row-id columns of the old schema."""
    cols = conn.execute(
        text(
            "SELECT column_name FROM information_schema.columns"
            " WHERE table_name = 'wantedverdict' AND table_schema = current_schema()"
        )
    ).scalars()
    return "track_id" in set(cols)


def _newest(rows: list[VerdictDecision]) -> tuple[list[VerdictDecision], int]:
    """One verdict per target: the newest, `skip` on a tie; returns them and how many were collapsed."""
    best: dict[tuple[VerdictTarget, str], VerdictDecision] = {}
    for v in rows:
        k = (v.kind, v.key)
        old = best.get(k)
        if old is None or (v.decided_at, v.verdict == Verdict.SKIP) > (
            old.decided_at,
            old.verdict == Verdict.SKIP,
        ):
            best[k] = v
    return list(best.values()), len(rows) - len(best)


def read_old(conn: Connection, now: datetime) -> CarryOver:
    """The old schema's verdicts and rejects, named by key, one per target."""
    if not is_old_schema(conn):
        raise ValueError(
            "this database already has the keyed wantedverdict table (the new schema); its verdicts and "
            "rejects are mirrored to decisions.json already, there is nothing to carry over"
        )
    migrated = DecisionOrigin.MIGRATED
    track = [
        VerdictDecision(VerdictTarget.TRACK, key_text(tuple(r[:4])), _verdict(r[4]), r[5], r[6], migrated)
        for r in conn.execute(TRACK_VERDICTS)
    ]
    alias = [
        VerdictDecision(VerdictTarget.ALIAS, key_text(tuple(r[:3])), _verdict(r[3]), r[4], r[5], migrated)
        for r in conn.execute(ALIAS_VERDICTS)
    ]
    verdicts, collapsed = _newest(track + alias)
    reject_keys = [key_text(tuple(r)) for r in conn.execute(REJECTS)]
    rejects = [Reject(k, now, migrated) for k in dict.fromkeys(reject_keys)]
    collapsed += len(reject_keys) - len(rejects)
    return CarryOver(
        Decisions(verdicts=verdicts, rejects=rejects),
        track_verdicts=len(track),
        alias_verdicts=len(alias),
        rejects=len(reject_keys),
        collapsed=collapsed,
    )


def merge(mirror: Decisions, old: CarryOver) -> CarryOver:
    """`mirror` plus the carried rows; on a key both name, the strictly newer wins (the mirror on a tie)."""
    verdicts = {(v.kind, v.key): v for v in mirror.verdicts}
    for v in old.decisions.verdicts:
        cur = verdicts.get((v.kind, v.key))
        if cur is None or v.decided_at > cur.decided_at:
            verdicts[(v.kind, v.key)] = v
        else:
            old.kept_from_mirror.append(f"verdict {v.kind.value} {v.key}")
    rejects = {r.alias: r for r in mirror.rejects}
    for r in old.decisions.rejects:
        cur = rejects.get(r.alias)
        if cur is None or r.decided_at > cur.decided_at:
            rejects[r.alias] = r
        else:
            old.kept_from_mirror.append(f"reject {r.alias}")
    old.decisions = Decisions(mirror.pairs, mirror.canons, list(verdicts.values()), list(rejects.values()))
    return old


def format_report(c: CarryOver, mirror: Path | None) -> str:
    """The human-readable summary printed after OUT is written."""
    d = c.decisions
    lines = [
        f"mirror read: {mirror if mirror else '(none)'}",
        f"old database: {c.track_verdicts} track verdict(s), {c.alias_verdicts} alias verdict(s), "
        f"{c.rejects} reject(s); {c.collapsed} row(s) collapsed onto a key already named",
        f"written: {len(d.pairs)} pair(s), {len(d.canons)} canon(s), {len(d.verdicts)} verdict(s), "
        f"{len(d.rejects)} reject(s)",
    ]
    lines += [f"kept the mirror's newer or equal row: {k}" for k in c.kept_from_mirror]
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    """Read the old verdicts and rejects read-only, merge them into the mirror, write OUT; exit status."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("out", type=Path, help="v3 document to write (must not exist)")
    parser.add_argument(
        "--mirror", type=Path, default=None, help="mirror to merge into (default: the library's)"
    )
    parser.add_argument("--dsn", default=None, help="SQLAlchemy DSN of the OLD database (default: DB_DSN)")
    args = parser.parse_args(argv)
    try:
        check_out(args.out)  # before connecting
        src = args.mirror or readable_mirror(settings.decisions_file)
        mirror = Decisions()
        if src.exists():
            data = json.loads(src.read_text(encoding="utf-8"))
            mirror = load_document(data) if data != {} else Decisions()
    except ValueError as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 2
    engine = create_engine(args.dsn or str(settings.db_dsn))
    try:
        with engine.connect() as conn:
            conn.execute(text("SET TRANSACTION READ ONLY"))  # first statement of the only transaction
            try:
                carried = merge(mirror, read_old(conn, datetime.now(UTC)))
            except ValueError as exc:
                print(f"refused: {exc}", file=sys.stderr)
                return 2
            finally:
                conn.rollback()
    finally:
        engine.dispose()
    write_mirror(dump_v3(carried.decisions), args.out)
    print(format_report(carried, src if src.exists() else None))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
