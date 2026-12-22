"""The `tag` group: per-artist tagging through a workspace of copies and Picard (#66).

docs/model.md *Tagging workspace*. `fetch` is the only command here that asks MusicBrainz; `plan`
reads the kept answers. `stage` writes only workspace copies and loads them into Picard; after the
owner saves there, `adopt` puts the saves over the sources and re-reads them; `clean` deletes the
replaced originals once that is proven.
"""

from collections import Counter

import typer
from rich.markup import escape

from airdrome.cloud.musicbrainz.api import MusicBrainz, MusicBrainzError, NotCachedError
from airdrome.conf import settings
from airdrome.console import console, done, is_verbose
from airdrome.library.untagged import untagged_artists
from airdrome.tagging.plan import (
    DEFAULT_TYPES,
    EditionOutcome,
    Plan,
    PlanRelease,
    Why,
    WhyUnmatched,
    make_plan,
)
from airdrome.tagging.workspace import Workspace, WorkspaceError, adopt, clean, stage
from airdrome.wanted.gaps import ArtistNotFoundError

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


def _fit_line(side: str, r: PlanRelease, files: int) -> str:
    """One of the two editions the owner picks between: the edition and how well it fits the files."""
    gap = "?" if r.fit is None or r.fit.gap is None else f"{r.fit.gap:.1f}s"
    explained = 0 if r.fit is None else r.fit.explained
    return (
        f"   {side:<7} {explained}/{files} files fit, mean gap {gap}  {escape(r.title)}  {r.date or '?'} "
        f"{r.country} {'+'.join(r.formats) or '?'}  {r.tracks} tracks  [dim]{r.release_mbid}[/dim]"
    )


def _print_entries(r: PlanRelease) -> None:
    """The edition's files on their tracks, then the ones it has no track for."""
    misfits = set(r.misfits)
    for e in r.entries:
        diff = "" if e.diff is None else f"{e.diff:+.1f}s"
        if e.length is None and not e.tagged:
            diff = "[/dim][yellow]length unknown[/yellow][dim]"
        cut = f" [yellow]re-cut #{e.recut}[/yellow]" if e.recut is not None else ""
        bad = (
            " [yellow]fits nowhere[/yellow]" if r.outcome == EditionOutcome.KEPT and e.path in misfits else ""
        )
        new = " [cyan]new[/cyan]" if r.outcome != EditionOutcome.PROPOSED and not e.tagged and not cut else ""
        console.print(
            f"   {e.disc}.{e.position:<3} {escape(e.track_title)} {_length(e.length)} "
            f"[dim]{diff}[/dim]{cut}{bad}{new}  [dim]{escape(e.path)}[/dim]"
        )
    for p in sorted(misfits - {e.path for e in r.entries}):
        console.print(f"   [yellow]no track on this edition[/yellow]  [dim]{escape(p)}[/dim]")


_WHY = {
    WhyUnmatched.NO_ALBUM: "no such album at this artist",
    WhyUnmatched.NO_ALBUM_TAG: "no album tag to look up",
    WhyUnmatched.LENGTHS_UNKNOWN: "found, lengths unknown",
    WhyUnmatched.NOT_FETCHED: "found, not fetched",
    WhyUnmatched.NO_FIT: "found, no track fits",
}


def _why_line(why: Why) -> str:
    """Why a file has no edition, with the album it was found on and how to read it.

    `--type` replaces the default kinds, so they are named too: without them the plan would lose the albums.
    """
    named = f": {escape(why.title)}" if why.title else ""
    types = " ".join(f"--type {t}" for t in [*sorted(DEFAULT_TYPES), why.fetch_type])
    kind = f" ({escape(types)})" if why.fetch_type else ""
    return f"{_WHY[why.reason]}{named}{kind}"


def _print_plan(plan: Plan) -> None:
    """The plan, edition by edition, then what no edition explains."""
    console.print(f"[bold]{escape(plan.artist)}[/bold] [dim]{plan.artist_mbid}[/dim]  {plan.files} files")
    for r in plan.releases:
        marks = []
        if r.outcome == EditionOutcome.KEPT:
            marks.append("[green]tagged[/green]")
        if r.outcome == EditionOutcome.REVIEW:
            marks.append("[red]review: another edition fits better[/red]")
        if r.recuts:
            marks.append(f"[yellow]{r.recuts} re-cut[/yellow]")
        if r.untimed:
            marks.append(f"[yellow]{r.untimed} lengths unknown: check in Picard[/yellow]")
        either = r.rival is not None and r.outcome != EditionOutcome.REVIEW
        if either:
            marks.append("[red]ambiguous: explicit or clean, pick an edition[/red]")
        elif r.ambiguous:
            marks.append("[red]ambiguous: pick an edition[/red]")
        fmt = "+".join(r.formats) or "?"
        console.print(
            f"\n{escape(r.title)}  {r.date or '?'} {r.country} {fmt}  "
            f"{len(r.entries)} files / {r.tracks} tracks  {' '.join(marks)}  [dim]{r.release_mbid}[/dim]"
            + (f" [dim]({escape(r.disambiguation)})[/dim]" if r.disambiguation else "")
        )
        if r.rival is not None:
            judged = len({e.path for e in r.rival.entries} | set(r.rival.misfits))
            console.print(_fit_line("this" if either else "tagged", r, len(r.entries) if either else judged))
            if r.rival.disambiguation:
                console.print(f"   [dim]the other is ({escape(r.rival.disambiguation)})[/dim]")
            console.print(_fit_line("other" if either else "better", r.rival, judged))
            console.print("   [dim]stage the one you pick with -r <release id>[/dim]")
        _print_entries(r)
        if r.alternatives and is_verbose():
            console.print(f"   [dim]as good: {', '.join(r.alternatives)}[/dim]")
    for p in plan.unmatched:
        why = f" [dim]({_why_line(plan.why[p])})[/dim]" if p in plan.why else ""
        console.print(f"[yellow]no edition[/yellow]{why} {escape(p)}")
    for p in plan.source_gone:
        console.print(f"[dim]source gone, not tagged here: {escape(p)}[/dim]")
    _print_missing(plan)


def _print_missing(plan: Plan) -> None:
    """What could not be read from the kept MusicBrainz answers."""
    for rid, paths in plan.uncompared.items():
        console.print(
            f"[yellow]not compared, left as tagged:[/yellow] {len(paths)} files of {rid}: not fetched yet "
            "(`airdrome tag fetch`), or gone from MusicBrainz"
        )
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
    _print_missing(plan)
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
    outcomes = Counter(r.outcome for r in p.releases)
    left_alone = sum(len(paths) for paths in p.uncompared.values())
    done(
        f"{len(p.releases)} editions ({outcomes[EditionOutcome.KEPT]} tagged, "
        f"{outcomes[EditionOutcome.REVIEW]} to review), "
        f"{p.files - len(p.unmatched) - left_alone}/{p.files} files placed, {p.unfit} fit nowhere, "
        f"{recuts} to re-cut, {sum(r.ambiguous for r in p.releases)} ambiguous"
    )


@tag_app.command("stage")
def stage_(
    ctx: typer.Context,
    artist: str = _ARTIST,
    releases: list[str] | None = typer.Option(
        None,
        "--release",
        "-r",
        help="Stage only this edition, whole (repeatable; the way to pick a side of a review or of an "
        "explicit-or-clean tie). Default: the files that need work.",
    ),
    include_tagged: bool = typer.Option(
        False,
        "--all",
        help="Also stage the files already tagged (a review or explicit-or-clean still needs -r).",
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
        console.print(f"[dim]{r.tagged} editions already tagged (--all stages them)[/dim]")
    if r.review:
        console.print(f"[yellow]{r.review} editions to review: see `tag plan`, stage one with -r[/yellow]")
    if r.either:
        console.print(
            f"[yellow]{r.either} editions explicit or clean alike: see `tag plan`, stage one with -r[/yellow]"
        )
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
