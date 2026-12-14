"""The `tag` group: per-artist tagging through a workspace of copies and Picard (#66).

docs/model.md *Tagging workspace*. `fetch` is the only command here that asks MusicBrainz; `plan`
reads the kept answers. `stage` writes only workspace copies and loads them into Picard; after the
owner saves there, `adopt` puts the saves over the sources and re-reads them; `clean` deletes the
replaced originals once that is proven.
"""

import typer
from rich.markup import escape

from airdrome.cloud.musicbrainz.api import MusicBrainz, MusicBrainzError, NotCachedError
from airdrome.conf import settings
from airdrome.console import console, done, is_verbose
from airdrome.library.untagged import untagged_artists
from airdrome.tagging.plan import DEFAULT_TYPES, Plan, make_plan
from airdrome.tagging.workspace import Workspace, WorkspaceError, adopt, clean, stage
from airdrome.wanted.gaps import ArtistNotFoundError

from . import pipeline
from .options import DRY_RUN
from .state import AppState


tag_app = typer.Typer(
    help="Tag one artist at a time: proposals from MusicBrainz, copies for Picard, adopt into sources.",
    pretty_exceptions_show_locals=False,
)

_ARTIST = typer.Argument(..., help="Artist name (as the files' artist or album artist) or MusicBrainz id.")
_TYPES = typer.Option(
    None,
    "--type",
    "-t",
    help="Release group kinds to read (default: album, ep, single; also live, compilation, ..., all).",
)


def _types(types: list[str] | None) -> frozenset[str]:
    """The release group kinds asked for, or the default."""
    return frozenset(t.casefold() for t in types) if types else DEFAULT_TYPES


def _length(seconds: float | None) -> str:
    """m:ss, or ? when unknown."""
    if seconds is None:
        return "?"
    s = round(seconds)
    return f"{s // 60}:{s % 60:02d}"


def _plan(state: AppState, artist: str, types: list[str] | None, mb: MusicBrainz) -> Plan:
    """The plan, or a red line and exit 1 when the artist is unknown or was never fetched."""
    try:
        with console.status("matching editions") as status:
            return make_plan(
                state.session,
                mb,
                artist,
                _types(types),
                progress=lambda g: status.update(f"release group {g}"),
            )
    except NotCachedError:
        console.print(
            f"[red]{escape(artist)} was not fetched from MusicBrainz yet: run `airdrome tag fetch`[/red]"
        )
        raise typer.Exit(1) from None
    except (ArtistNotFoundError, MusicBrainzError) as exc:
        console.print(f"[red]{escape(str(exc))}[/red]")
        raise typer.Exit(1) from None


def _offline() -> MusicBrainz:
    """The cache-only client every command but `fetch` uses."""
    return MusicBrainz(settings.musicbrainz_cache, offline=True)


def _print_plan(plan: Plan) -> None:
    """The plan, edition by edition, then what no edition explains."""
    console.print(f"[bold]{escape(plan.artist)}[/bold] [dim]{plan.artist_mbid}[/dim]  {plan.files} files")
    for r in plan.releases:
        marks = []
        if r.tagged:
            marks.append("[green]tagged[/green]")
        if r.recuts:
            marks.append(f"[yellow]{r.recuts} re-cut[/yellow]")
        if r.ambiguous:
            marks.append("[red]ambiguous: pick an edition[/red]")
        fmt = "+".join(r.formats) or "?"
        console.print(
            f"\n{escape(r.title)}  {r.date or '?'} {r.country} {fmt}  "
            f"{len(r.entries)} files / {r.tracks} tracks  {' '.join(marks)}  [dim]{r.release_mbid}[/dim]"
            + (f" [dim]({escape(r.disambiguation)})[/dim]" if r.disambiguation else "")
        )
        for e in r.entries:
            diff = "" if e.diff is None else f"{e.diff:+.1f}s"
            cut = f" [yellow]re-cut #{e.recut}[/yellow]" if e.recut is not None else ""
            console.print(
                f"   {e.disc}.{e.position:<3} {escape(e.track_title)} {_length(e.length)} "
                f"[dim]{diff}[/dim]{cut}  [dim]{escape(e.path)}[/dim]"
            )
        if r.alternatives and is_verbose():
            console.print(f"   [dim]as good: {', '.join(r.alternatives)}[/dim]")
    for p in plan.unmatched:
        console.print(f"[yellow]no edition[/yellow] {escape(p)}")
    for p in plan.source_gone:
        console.print(f"[dim]source gone, not tagged here: {escape(p)}[/dim]")
    if plan.uncached:
        console.print(
            f"[yellow]{len(plan.uncached)} release groups not fetched yet: run `airdrome tag fetch`[/yellow]"
        )


@tag_app.command()
def fetch(
    ctx: typer.Context,
    artist: str = _ARTIST,
    types: list[str] | None = _TYPES,
    refresh: bool = typer.Option(False, "--refresh", help="Ask again for the artist's release groups."),
) -> None:
    """Fetch every edition of the artist's release groups from MusicBrainz (one request a second; kept)."""
    state: AppState = ctx.obj
    mb = MusicBrainz(settings.musicbrainz_cache, refresh=refresh)
    plan = _plan(state, artist, types, mb)
    done(f"{plan.artist}: {plan.groups} release groups kept ({mb.requests} MusicBrainz requests)")


@tag_app.command()
def plan(
    ctx: typer.Context,
    artist: str | None = typer.Argument(None, help="Artist name or id; omitted, the artists to tag next."),
    types: list[str] | None = _TYPES,
) -> None:
    """The proposed edition and track of each of the artist's files (offline, from `tag fetch`)."""
    state: AppState = ctx.obj
    if artist is None:
        for a in untagged_artists(state.session)[:20]:
            console.print(f"{a.untagged:>5} untagged  {a.plays:>6} plays  {escape(a.artist)}")
        done("artists with untagged files, most played first")
        return
    p = _plan(state, artist, types, _offline())
    _print_plan(p)
    recuts = sum(r.recuts for r in p.releases)
    done(
        f"{len(p.releases)} editions, {p.files - len(p.unmatched)}/{p.files} files placed, "
        f"{recuts} to re-cut, {sum(r.ambiguous for r in p.releases)} ambiguous"
    )


@tag_app.command("stage")
def stage_(
    ctx: typer.Context,
    artist: str = _ARTIST,
    releases: list[str] | None = typer.Option(
        None, "--release", "-r", help="Stage only this edition (repeatable; default: every untagged one)."
    ),
    include_tagged: bool = typer.Option(
        False, "--all", help="Also stage editions already tagged as proposed."
    ),
    no_picard: bool = typer.Option(False, "--no-picard", help="Do not send the files to Picard."),
    types: list[str] | None = _TYPES,
    dry_run: bool = DRY_RUN,
) -> None:
    """Copy the planned files into the workspace, re-cut wrong cuts, and load them into Picard.

    The sources are only read. In Picard keep Move files and Rename files off: saves stay in the workspace.
    """
    state: AppState = ctx.obj
    state.dry_run = dry_run
    p = _plan(state, artist, types, _offline())
    try:
        r = stage(
            p,
            releases=set(releases) if releases else None,
            include_tagged=include_tagged,
            open_picard=not no_picard,
            dry_run=dry_run,
        )
    except WorkspaceError as exc:
        console.print(f"[red]{escape(str(exc))}[/red]")
        raise typer.Exit(1) from None
    for f in r.failed:
        console.print(f"[yellow]re-cut failed, staged uncut: {escape(f)}[/yellow]")
    if r.already_open:
        console.print(f"[dim]{r.already_open} files already staged and not adopted: left as they are[/dim]")
    if r.tagged:
        console.print(f"[dim]{r.tagged} editions already tagged as proposed (--all stages them)[/dim]")
    verb = "would stage" if dry_run else "staged"
    picard_note = " and sent to Picard" if r.picard else ""
    done(
        f"{verb} {r.staged} files ({r.recut} re-cut) of {len(r.releases)} editions{picard_note}"
        f" → {r.workspace}"
    )


def _workspace(state: AppState, artist: str) -> Workspace:
    """The artist's workspace, or a red line and exit 1 when the artist cannot be resolved."""
    try:
        return Workspace.find(state.session, _offline(), artist)
    except (ArtistNotFoundError, MusicBrainzError) as exc:
        console.print(f"[red]{escape(str(exc))}[/red]")
        raise typer.Exit(1) from None


@tag_app.command("adopt")
def adopt_(ctx: typer.Context, artist: str = _ARTIST, dry_run: bool = DRY_RUN) -> None:
    """Put each copy saved in Picard over its source, then re-read those files (your decisions follow)."""
    state: AppState = ctx.obj
    state.dry_run = dry_run
    pipeline.restore_or_exit(state)  # decisions move: on rebuilt, empty tables the mirror would be emptied
    ws = _workspace(state, artist)
    try:
        r = adopt(state.session, ws, dry_run=dry_run)
    except WorkspaceError as exc:
        console.print(f"[red]{escape(str(exc))}[/red]")
        raise typer.Exit(1) from None
    for what, paths in (
        ("source changed since staging, left alone", r.changed),
        ("saved without a recording and release id", r.no_ids),
        ("copy not found in the workspace", r.missing),
        ("copy matches more than one file by audio", r.ambiguous),
        ("in the workspace, no entry claims it", r.strays),
    ):
        for p in paths:
            console.print(f"[yellow]{what}:[/yellow] {escape(p)}")
    if r.resumed:
        console.print(f"re-read {r.resumed} files adopted earlier whose re-read had not been saved")
    if r.enrich:
        console.print(
            f"re-read {r.enrich.updated}, library copies refreshed {r.enrich.copies_refreshed}, "
            f"decisions moved {r.enrich.decisions_moved}"
        )
    verb = "would adopt" if dry_run else "adopted"
    done(f"{verb} {len(r.adopted)} files, {r.not_saved} not saved in Picard yet")


@tag_app.command("clean")
def clean_(ctx: typer.Context, artist: str = _ARTIST, dry_run: bool = DRY_RUN) -> None:
    """Delete the replaced originals whose new file airdrome has proven picked up (source, row, copy)."""
    state: AppState = ctx.obj
    state.dry_run = dry_run
    ws = _workspace(state, artist)
    try:
        r = clean(state.session, ws, dry_run=dry_run)
    except WorkspaceError as exc:
        console.print(f"[red]{escape(str(exc))}[/red]")
        raise typer.Exit(1) from None
    for path, why in r.unproven:
        console.print(f"[yellow]kept[/yellow] {escape(path)}: {why}")
    verb = "would delete" if dry_run else "deleted"
    done(f"{verb} {len(r.deleted)} replaced originals, kept {len(r.unproven)}")
