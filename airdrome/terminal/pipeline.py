"""Top-level pipeline commands: organize, dedup, and the dedup JSON round-trip.

These are stages of the canonical workflow (`import → land → organize → dedup`), so they live
at the top level rather than under a group. They attach to the root app via `register(app)` to
keep `app.py` focused on session lifecycle and the import/land stages.
"""

import json
from datetime import UTC, datetime
from pathlib import Path

import typer
from rich.markup import escape

from airdrome.conf import settings
from airdrome.console import console, done
from airdrome.library.organize import organize_library
from airdrome.normalize.dedup import (
    FIELDS,
    RECOMMENDED_SETS,
    CanonStrategy,
    auto_deduplicate,
    flag_set,
    import_legacy,
)
from airdrome.normalize.dedup.decisions import is_legacy, load_document
from airdrome.normalize.dedup.mirror import is_live_mirror
from airdrome.normalize.dedup.store import import_document

from .options import DRY_RUN
from .state import AppState
from .tables import dedup_table


def _parse_set(spec: str) -> dict[str, bool]:
    """Parse a comma-separated `--set` spec into a compute flag-set."""
    fields = {f.strip() for f in spec.split(",") if f.strip()}
    unknown = fields - set(FIELDS)
    if unknown:
        raise typer.BadParameter(
            f"Unknown field(s): {', '.join(sorted(unknown))}. Valid: {', '.join(sorted(FIELDS))}"
        )
    return flag_set(*fields)


_SET_HELP = (
    'Flag-set as comma-separated fields (repeatable). Example: --set "artist,album,year". '
    "Listed fields are included; title is always implicit. Multiple --sets union-find-merge "
    "their groups."
)
_CANON_HELP = (
    "Which member of each group becomes canon: 'added' (earliest added) or 'year' (oldest release). "
    "Applied after the compilation rule, which leads for every group: the original album wins unless "
    "you own >= 2 tracks of the compilation."
)


def organize(
    ctx: typer.Context,
    move: bool = typer.Option(
        False, "--move", "-m", help="Move files into LIBRARY_DIR instead of copying them."
    ),
    # Not the shared DRY_RUN: this one also skips the filesystem write, it does not undo it.
    dry_run: bool = typer.Option(
        False, "--dry-run", "-n", help="Report what would be transferred; write nothing."
    ),
) -> None:
    """Copy (or --move) bound files into LIBRARY_DIR, picking the best copy as each track's main."""
    state: AppState = ctx.obj
    state.dry_run = dry_run  # rolls the DB back on close; `dry_run` below spares the disk
    organize_library(state.session, dst_dir=settings.library_dir, copy=not move, dry_run=dry_run)


def dedup(
    ctx: typer.Context,
    sets: list[str] = typer.Option(
        None,
        "--set",
        "-s",
        help=f"{_SET_HELP} No --set uses the recommended sets "
        '("artist,duration" + "artist,year" + "album_artist,duration" + "artist,album"; '
        "a blank album never groups).",
    ),
    canon: CanonStrategy = typer.Option(CanonStrategy.ADDED, "--canon", "-c", help=_CANON_HELP),
    dry_run: bool = DRY_RUN,
) -> None:
    """Rebuild Track.canon_id from the manual decisions + recording identity + N flag-sets.

    The batch pass is a clean slate: all canon_ids are reset, the manual "same" decisions form
    groups first, recording identity (shared recording id, close fingerprint match) and each --set
    add their own, and overlapping groups are merged — never across a manual "different" decision.
    A manual canon choice picks a group's canon; otherwise --canon does. With no --set the
    recommended sets are used.

    Manual decisions are made through the MCP tools, not here.
    """
    state: AppState = ctx.obj
    state.dry_run = dry_run  # writes only the DB, so the rollback is enough
    flag_sets = [_parse_set(s) for s in sets] if sets else RECOMMENDED_SETS
    result = auto_deduplicate(state.session, flag_sets=flag_sets, strategy=canon)

    for group in result.groups:
        canons = [None] + [group[0].id] * (len(group) - 1)
        console.print(dedup_table("auto-dedup", group, canons))

    conflicted = (
        f"; {result.conflicted} track(s) with conflicting recording ids left out (-v lists them)"
        if result.conflicted
        else ""
    )
    parts = [
        f"{result.auto_twins} automatic + {result.manual_links} manual twin(s)"
        f" across {len(result.groups)} group(s)"
    ]
    if result.superseded:
        parts.append(f"{result.superseded} superseded decision(s)")
    if result.dead:
        parts.append(f"{result.dead} dead decision(s) (naming a track no longer in the library)")
    if result.ambiguous:
        parts.append(
            f"{result.ambiguous} file-less group(s) left out: their title + artist names 2+ file groups"
        )
    done("; ".join(parts) + conflicted)


def dedup_import(
    ctx: typer.Context,
    path: Path = typer.Argument(..., help="The decisions file to import (v2, v3 or the old group format)."),
    dry_run: bool = DRY_RUN,
) -> None:
    """Load owner decisions from a JSON file into the DB (idempotent; newest wins row by row).

    The one way a decisions file reaches the database: airdrome no longer writes the library's file nor
    restores from it on its own (#84). Use it to seed one library from another's file, or to bring back
    an old file after recreating a pre-squash database (before `land`, so rejects and binds hold when
    aliases are matched). A version 2 or 3 file keeps its timestamps, so a decision newer in the DB is
    kept. An old version-less group file is converted with the migration's conversion rules, each group
    decided now, in file order — except the library's own file, which is refused (convert it from the
    old database with scripts/migrate_dedup_groups.py). PATH has no default: the library's own file is
    frozen since #84, and importing it unasked would bring back what the owner deleted since.
    """
    state: AppState = ctx.obj
    state.dry_run = dry_run
    src = path
    if not src.exists():
        console.print(f"[red]No such file: {escape(str(src))}[/red]")
        raise typer.Exit(1)
    try:
        data = json.loads(src.read_text(encoding="utf-8"))
        if is_legacy(data) and is_live_mirror(src, settings.decisions_file):
            # The library's own old-format file came from the old DB's groups: imported as is, before `land`
            # every member is dropped (no live track), after it the file's label order (not the old DB's
            # group order) decides conflicts. Its source of truth is the old DB.
            raise ValueError(
                f"{src} is this library's decisions file in the old version-less format; it is not imported "
                "as is. Convert it from the old database (before recreating it) with "
                "`uv run python scripts/migrate_dedup_groups.py OUT`, then `airdrome dedup-import OUT`"
            )
        d = None if is_legacy(data) else load_document(data)  # a malformed file fails before any write
        dropped = ""
        if d is None:
            counts, converted = import_legacy(state.session, data, datetime.now(UTC))
            dropped = f"; {converted.dropped} member(s) dropped (no live track)"
        else:
            counts = import_document(state.session, d)
    except ValueError as exc:  # unparsable JSON, a malformed document, a pair listed twice, the old own file
        console.print(f"[red]{escape(str(exc))}[/red]")
        raise typer.Exit(1) from exc
    done(
        f"Imported {counts.created} new + {counts.replaced} replaced"
        f" ({counts.kept} kept (equal or newer in DB)) decision(s) from {escape(str(src))}{dropped}"
    )


def register(app: typer.Typer) -> None:
    """Attach the pipeline commands to the root app (they are top-level, not a group)."""
    app.command("organize")(organize)
    app.command("dedup")(dedup)
    app.command("dedup-import")(dedup_import)
