import contextlib
from pathlib import Path

import typer
from rich.markup import escape
from sqlalchemy.orm import Session
from typer.core import TyperGroup

from airdrome.conf import settings
from airdrome.console import console, done, set_verbosity, step
from airdrome.ingest import BY_NAME, DataKind, Importer, detect
from airdrome.ingest.sources import MusicFolderImporter
from airdrome.library.dates import refresh_date_added
from airdrome.library.unify import do_unify
from airdrome.migrations import UnknownRevisionError, upgrade_to_head
from airdrome.models import engine
from airdrome.normalize.dedup.mirror import install_mirror
from airdrome.scrobbles.augment_aliases import augment_aliases
from airdrome.scrobbles.copy_plays import copy_plays
from airdrome.scrobbles.match_aliases import match_aliases

from . import pipeline
from .gaps import gaps_app
from .maint import maint_app
from .mcp import mcp
from .navi import navi_app
from .options import DRY_RUN
from .playlists import playlists_app
from .state import AppState
from .status import status
from .sync import sync_app
from .tag import tag_app


_HELP = """Airdrome — migrate your music library and listening history into Navidrome.

\b
Typical flow (run in order):
  import <path>...   ingest exports & music folders
  land               build the canonical library graph
  playlists follow   pick the source playlists to take (or `playlists import` once)
  organize           move/copy files into LIBRARY_DIR
  dedup              collapse duplicate tracks
  sync all           apply followed playlists, reconcile with Navidrome
  navi push          sync play counts & ratings into Navidrome

Run `status` anytime for a read-only snapshot of config and pipeline progress.
Every write command is idempotent and takes --dry-run/-n. Run any command with --help."""

_ARGV_KEY = "airdrome.argv"
_FAILED_KEY = "airdrome.failed"


class _RootGroup(TyperGroup):
    """The root group; keeps the raw command line and whether the command failed in `ctx.meta`."""

    # The base takes Typer's vendored `_click.Context`, a private name; `typer.Context` is its public
    # subclass and the one Typer actually passes, so the narrowing is safe.
    def parse_args(self, ctx: typer.Context, args: list[str]) -> list[str]:  # ty: ignore[invalid-method-override]
        """Record the args before Click splits them: the callback sees none of the subcommand's."""
        ctx.meta[_ARGV_KEY] = list(args)
        return super().parse_args(ctx, args)

    def invoke(self, ctx: typer.Context) -> object:  # ty: ignore[invalid-method-override]
        """Run the command, flagging in `ctx.meta` that it failed so the close hook rolls back.

        The close hook cannot tell on its own: Typer's standalone mode calls `ctx.exit()` after a
        normal return, inside `with ctx:`, so an `Exit(0)` is in flight at close even on success and
        `sys.exc_info()` there says nothing. `Exit(0)` raised by the command itself is a normal finish.
        """
        try:
            return super().invoke(ctx)
        except typer.Exit as exc:
            if exc.exit_code != 0:
                ctx.meta[_FAILED_KEY] = True
            raise
        except BaseException:  # KeyboardInterrupt and Abort too: Typer turns them into an exit code later
            ctx.meta[_FAILED_KEY] = True
            raise


def _wants_help(ctx: typer.Context) -> bool:
    """True when the command line asks for help anywhere (`land --help`, `maint enrich --help`).

    Click runs the root callback before the subcommand parses its own args, and the subcommand's
    eager help option exits only then — so without this check every `<cmd> --help` would open the
    DB and migrate first. Tokens after a `--` are arguments, not options, and do not count.
    """
    argv = ctx.meta.get(_ARGV_KEY, [])
    if "--" in argv:
        argv = argv[: argv.index("--")]
    return any(token in ctx.help_option_names for token in argv)


app = typer.Typer(cls=_RootGroup, help=_HELP, pretty_exceptions_show_locals=False)
app.command("status")(status)
app.command("mcp")(mcp)
pipeline.register(app)
app.add_typer(playlists_app, name="playlists")
app.add_typer(sync_app, name="sync")
app.add_typer(navi_app, name="navi")
app.add_typer(maint_app, name="maint")
app.add_typer(gaps_app, name="gaps")
app.add_typer(tag_app, name="tag")


@app.callback(invoke_without_command=True)
def main(
    ctx: typer.Context,
    verbose: bool = typer.Option(False, "--verbose", "-v", help="Show per-item detail (file picks, misses)."),
    quiet: bool = typer.Option(False, "--quiet", "-q", help="Suppress non-essential output."),
) -> None:
    """Open the DB session shared by every subcommand and commit (or roll back) on exit."""
    set_verbosity(1 if verbose else -1 if quiet else 0)
    if ctx.invoked_subcommand is None:
        console.print(ctx.get_help())
        return
    # `status` is a read-only diagnostic that opens its own (defensive) session, so it can
    # report an unreachable DB or un-applied migrations instead of crashing in the setup below.
    # `mcp` opens one session per tool call and must never migrate (it refuses unless at head).
    # A help request prints and exits in the subcommand's own parsing, after this callback.
    if ctx.invoked_subcommand in ("status", "mcp") or _wants_help(ctx):
        return
    try:
        upgrade_to_head()
    except UnknownRevisionError as exc:
        console.print(f"[red]{escape(str(exc))}[/red]")
        raise typer.Exit(1) from exc
    # expire_on_commit=False keeps ORM objects populated after a commit; without it, reading a
    # track after `auto_deduplicate` commits would re-load it one row at a time (an N+1 storm that
    # looks like a freeze on a large library).
    session = ctx.with_resource(Session(engine, expire_on_commit=False))
    ctx.obj = AppState(session=session, dry_run=False)
    # Wired for every command, not just `dedup`: the mirror follows commits, and the
    # listener is inert unless one of them actually touched a dedup decision.
    install_mirror(session, settings.decisions_file)

    def _finalize() -> None:
        """Commit a command that finished normally; roll back a dry run or a command that failed."""
        if ctx.meta.get(_FAILED_KEY):
            # Commit only what a command finished: a raise midway leaves a half-applied pass flushed
            # into the transaction. Never raise from here either — the command's own exception (or
            # exit code) is what the user must see, and on a failed flush a commit would replace it
            # with a `PendingRollbackError`.
            with contextlib.suppress(Exception):
                session.rollback()
        elif ctx.obj.dry_run:
            session.rollback()
            console.print("[yellow]Dry run — rolled back; nothing was committed.[/yellow]")
        else:
            try:
                session.commit()
            except Exception as exc:
                session.rollback()
                # The command has already printed its summary; say plainly that none of it was saved,
                # and fail the exit code so a script chaining commands stops here.
                console.print(f"[red]Commit failed — nothing was saved: {escape(str(exc))}[/red]")
                raise typer.Exit(1) from exc

    ctx.call_on_close(_finalize)


def _resolve_importer(path: Path, as_: str | None) -> type[Importer]:
    """Pick the Importer class for ``path``: honor ``--as``, else auto-detect. Exits on failure."""
    if as_ is not None:
        if as_ not in BY_NAME:
            console.print(f"[red]Unknown source '{as_}'. Choose from: {', '.join(BY_NAME)}[/red]")
            raise typer.Exit(1)
        forced = BY_NAME[as_]
        if forced.forced_needs_detect and not forced.detect(path):
            console.print(f"[red]{path} is not a {forced.label} export this version reads.[/red]")
            raise typer.Exit(1)
        return forced

    matches = detect(path)
    if not matches:
        console.print(
            f"[red]Couldn't recognize {path}.[/red] Force a source with --as ({', '.join(BY_NAME)})."
        )
        raise typer.Exit(1)
    if len(matches) > 1:
        names = ", ".join(m.name for m in matches)
        console.print(f"[red]Ambiguous: {path} matched {names}.[/red] Disambiguate with --as.")
        raise typer.Exit(1)
    return matches[0]


@app.command("import")
def import_(
    ctx: typer.Context,
    paths: list[Path] = typer.Argument(..., exists=True, help="One or more files/folders to import"),
    as_: str = typer.Option(
        None,
        "--as",
        help=f"Force a source instead of auto-detecting (applies to every path): {', '.join(BY_NAME)}",
    ),
    no_tracks: bool = typer.Option(False, "--no-tracks", help="Skip importing tracks"),
    no_playlists: bool = typer.Option(False, "--no-playlists", help="Skip importing playlists"),
    no_scrobbles: bool = typer.Option(False, "--no-scrobbles", help="Skip importing scrobbles"),
    dry_run: bool = DRY_RUN,
) -> None:
    """Auto-detect the source at each PATH and import its tracks, playlists, and scrobbles.

    Music folders are classified against the library first: each recording is reported as new, have,
    upgrade or unsure, and everything but `have` is imported (with -n, only reported). Import binds no
    file: `land` does.
    """
    state: AppState = ctx.obj
    state.dry_run = dry_run

    wanted = DataKind(0)
    if not no_tracks:
        wanted |= DataKind.TRACKS
    if not no_playlists:
        wanted |= DataKind.PLAYLISTS
    if not no_scrobbles:
        wanted |= DataKind.SCROBBLES

    # Resolve every importer up front so an unrecognized/ambiguous path fails before we write anything.
    plan = [(path, _resolve_importer(path, as_)) for path in paths]

    # Music folders go in as one batch at the first folder's place: `classify` collapses repeats
    # across all of them, so a song copied into two of the given folders is reported once.
    folders = [path for path, cls in plan if cls is MusicFolderImporter]
    if folders:
        # The owner's decisions first, as `land` does: on a rebuilt DB they live only in the mirror, and
        # a folder import is often the first command after the rebuild.
        pipeline.restore_or_exit(state)
    importers: list[Importer] = []
    for path, cls in plan:
        if cls is not MusicFolderImporter:
            importers.append(cls(path))
        elif path is folders[0]:
            importers.append(MusicFolderImporter(*folders))

    for importer in importers:
        importer_cls = type(importer)
        path = ", ".join(map(str, getattr(importer, "roots", [importer.path])))
        kinds = importer_cls.provides & wanted
        if not kinds:
            console.print(
                f"[yellow]{importer_cls.name} provides nothing matching your filters "
                f"for {path}; skipping.[/yellow]"
            )
            continue
        console.print(
            f"[bold]Importing {importer_cls.label}[/bold] "
            f"[dim]{path} ({', '.join(k.name.lower() for k in kinds)})[/dim]"
        )
        importer.ingest(state.session, kinds)


@app.command("land")
def land(
    ctx: typer.Context,
    threshold: float = typer.Option(0.4, "--threshold", "-t", help="Fuzzy alias-match similarity threshold."),
    dry_run: bool = DRY_RUN,
) -> None:
    """Build the canonical graph from everything imported.

    Runs the full post-import resolution in dependency order: unify source tracks into canonical
    records, then augment, fuzzy-match, and materialize scrobbles into play history. Makes no
    playlist: `playlists import` / `follow` take them from a source.
    Requires all imports to be done first (see the file-binding / playlist-resolution notes in
    library.unify) and is idempotent — re-running only fills gaps.
    """
    state: AppState = ctx.obj
    state.dry_run = dry_run
    # Before matching: on a rebuilt DB the alias rejects exist only in the mirror, and without them
    # `match_aliases` would bind rejected aliases and `copy_plays` copy their plays.
    pipeline.restore_or_exit(state)
    step(1, 5, "Unify source data into canonical records")
    do_unify(state.session)
    step(2, 5, "Augment aliases with missing artist/album")
    augment_aliases(state.session)
    step(3, 5, "Match aliases to canonical tracks")
    match_aliases(state.session, threshold=threshold)
    step(4, 5, "Copy plays into history")
    copy_plays(state.session)
    # Last: it reads the plays step 4 just copied as evidence.
    step(5, 5, "Date added from earliest evidence")
    done(f"{refresh_date_added(state.session)} dates moved earlier")
    done("Resolve complete")


@navi_app.callback(invoke_without_command=True)
@maint_app.callback(invoke_without_command=True)
def sub_callback(ctx: typer.Context) -> None:
    """Show the sub-app's help when invoked without a subcommand."""
    if ctx.invoked_subcommand is None:
        console.print(ctx.get_help())


if __name__ == "__main__":
    app()
