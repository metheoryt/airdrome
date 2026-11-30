"""The `maint` group: rare housekeeping that isn't a pipeline stage.

Grouped by *kind* (maintenance), not by pipeline position, so it stays out of the top-level
flow. The reconcile roadmap will add siblings here (reconcile, recompute-main-files).
"""

from pathlib import Path

import typer
from rich.markup import escape

from airdrome.cloud.acoustid import AcoustIDKeyError, identify
from airdrome.conf import settings
from airdrome.console import console, done
from airdrome.library.enrich import reenrich
from airdrome.library.untagged import path_list, picard_commands, untagged_folders
from airdrome.normalize.names import normalize_alias_names, normalize_track_file_names, normalize_track_names

from . import pipeline
from .options import DRY_RUN
from .state import AppState


maint_app = typer.Typer(help="Maintenance tasks", pretty_exceptions_show_locals=False)


@maint_app.command()
def renormalize(ctx: typer.Context, dry_run: bool = DRY_RUN) -> None:
    """Recompute the normalized `_norm` fields on tracks, aliases, and files.

    The escape hatch for a normalization-rule change: recompute in place instead of a full
    reimport.
    """
    state: AppState = ctx.obj
    state.dry_run = dry_run
    normalize_track_names(state.session)
    normalize_alias_names(state.session)
    normalize_track_file_names(state.session)
    done("Renormalized tracks, aliases, and files")


@maint_app.command()
def enrich(
    ctx: typer.Context,
    force: bool = typer.Option(False, "--force", help="Re-read every file, even if its hash is unchanged."),
    workers: int = typer.Option(4, "--workers", min=1, help="Parallel fpcalc processes."),
    dry_run: bool = DRY_RUN,
) -> None:
    """Re-read tags, ids, md5 and fingerprint of every existing file (evidence for identity binding).

    Reads the copy the owner tags: the source while it exists. This is how a source re-tagged in
    Picard is picked up: its library copy is refreshed from it, and the owner's decisions on its old
    bytes follow it. Run it by hand after tagging. `--dry-run` rolls back the database and also skips
    the library copy refresh (a rollback cannot undo a file write).
    """
    state: AppState = ctx.obj
    state.dry_run = dry_run
    # A re-tag moves decisions, which rewrites the mirror: on rebuilt, empty tables that would be empty.
    pipeline.restore_or_exit(state)
    stats = reenrich(state.session, force=force, workers=workers, dry_run=dry_run)
    console.print(f"recording id: {stats.with_mbid}/{stats.seen} files")
    console.print(f"fingerprint:  {stats.with_fp}/{stats.seen} files")
    console.print(
        f"updated {stats.updated}, missing/unreadable {stats.missing}, fingerprint failed {stats.fp_failed}"
    )
    refreshed = "would refresh" if dry_run else "refreshed"
    console.print(
        f"tags changed {stats.tags_changed}, recording ids gained {stats.ids_gained}, "
        f"library copies {refreshed} {stats.copies_refreshed}"
    )
    if stats.source_gone:
        console.print(
            f"source gone, read from the library copy {stats.source_gone} "
            "(organize --move, or a source Picard moved or renamed)"
        )
    if stats.decisions_moved or stats.audio_changed:
        console.print(
            f"decisions moved to re-tagged files {stats.decisions_moved}, "
            f"files with new audio (decisions stay on the old bytes) {stats.audio_changed}"
        )
    done("Re-enriched existing files")


@maint_app.command()
def untagged(
    ctx: typer.Context,
    limit: int = typer.Option(
        30, "--limit", min=0, help="Folders to print (0: all); the files written are all."
    ),
    files: Path | None = typer.Option(None, "--files", help="Write every path, one per line, to this file."),
    picard: Path | None = typer.Option(
        None, "--picard", help="Write a command file for `picard -e FROM_FILE <file>` (loads every file)."
    ),
) -> None:
    """List the files with no recording id, by folder, most played first: the files to tag in Picard.

    Each path is the copy to tag: the source while it exists. Read-only.
    """
    state: AppState = ctx.obj
    folders = untagged_folders(state.session)
    shown = folders if limit == 0 else folders[:limit]
    for f in shown:
        console.print(f"{f.plays:>7} plays  {len(f.files):>4} files  {escape(str(f.folder))}", soft_wrap=True)
    if len(shown) < len(folders):
        console.print(f"… {len(folders) - len(shown)} more folders (--limit 0 prints all)")
    total = sum(len(f.files) for f in folders)
    console.print(f"{total} files without a recording id in {len(folders)} folders")
    if files is not None:
        files.write_text(path_list(folders), encoding="utf-8")
        console.print(f"paths written to {escape(str(files))}", soft_wrap=True)
    if picard is not None:
        picard.write_text(picard_commands(folders), encoding="utf-8")
        console.print(
            f"Picard commands written to {escape(str(picard))}: picard -e FROM_FILE <that file>",
            soft_wrap=True,
        )


@maint_app.command()
def acoustid(
    ctx: typer.Context,
    limit: int | None = typer.Option(None, "--limit", min=1, help="Look up at most this many files."),
    dry_run: bool = DRY_RUN,
) -> None:
    """Look up fingerprinted files without a recording id on AcoustID; store confident matches.

    Needs `ACOUSTID_CLIENT_KEY`. Writes only the database, so the session rollback under
    `--dry-run` is enough; the network calls still happen.
    """
    key = settings.acoustid_client_key
    if not key:
        console.print("ACOUSTID_CLIENT_KEY is not set; register an application key at acoustid.org.")
        raise typer.Exit(1)
    state: AppState = ctx.obj
    state.dry_run = dry_run
    if dry_run:
        console.print("dry run: lookups still go to the network; nothing is saved")
    try:
        stats = identify(state.session, key, limit=limit)
    except AcoustIDKeyError as exc:
        console.print(f"{exc}; aborting.")
        raise typer.Exit(1) from None
    console.print(f"stored {stats.stored}/{stats.seen} recording ids, ambiguous {stats.ambiguous}")
    console.print(
        f"missing {stats.missing}, fingerprint failed {stats.fp_failed}, lookup failed {stats.failed}"
    )
    done("AcoustID lookup finished")
