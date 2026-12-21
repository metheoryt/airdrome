"""The `gaps` group: what the library lacks of its releases and of an artist's discography (#56).

docs/model.md *Gap* and *Release playlist*. These are the only commands that ask MusicBrainz (one
request a second); every answer is kept under `MUSICBRAINZ_CACHE_DIR`, so a rerun asks nothing again and
the AI tools can read the same answers offline. The owner's wanted / skip calls are made through the AI
tools (`set_verdict`); `release` and `artist` only read.
"""

import typer
from rich.markup import escape
from rich.table import Table

from airdrome.cloud.musicbrainz.api import MusicBrainz, MusicBrainzError
from airdrome.conf import settings
from airdrome.console import console, done, is_verbose
from airdrome.enums import Verdict
from airdrome.playlists.release import build_release_playlist
from airdrome.wanted.gaps import ArtistNotFoundError, artist_gaps, release_gaps, resolve_artist

from .options import DRY_RUN, YES
from .player import check_player, open_player
from .state import AppState


gaps_app = typer.Typer(
    help="What the library lacks: tracks of its releases, release groups of an artist (MusicBrainz).",
    pretty_exceptions_show_locals=False,
)

_REFRESH = typer.Option(False, "--refresh", help="Ask MusicBrainz again for lists kept less than a week.")
_VERDICT = typer.Option(None, "--verdict", help="Only rows with this verdict (default: hide skipped).")


def _client(refresh: bool = False) -> MusicBrainz:
    """The online MusicBrainz client over the library's cache."""
    return MusicBrainz(settings.musicbrainz_cache, refresh=refresh)


def _length(seconds: float | None) -> str:
    """m:ss, or empty when unknown."""
    if seconds is None:
        return ""
    s = round(seconds)
    return f"{s // 60}:{s % 60:02d}"


@gaps_app.command("release")
def release(
    ctx: typer.Context,
    release_mbids: list[str] | None = typer.Argument(
        None, help="Release ids to check (default: every release the library has a file of)."
    ),
    artist: str | None = typer.Option(None, "--artist", "-a", help="Only owned releases of this artist."),
    include_complete: bool = typer.Option(
        False, "--all", help="Also list complete releases (and complete by group)."
    ),
    one_track: bool = typer.Option(
        False, "--one-track", help="Also list releases with gaps where only one track is owned."
    ),
    verdict: Verdict | None = _VERDICT,
) -> None:
    """Per release: owned / total, and the tracks with no file in any group."""
    state: AppState = ctx.obj
    mb = _client()
    with console.status("") as status:
        report = release_gaps(
            state.session,
            mb,
            release_mbids=release_mbids or None,
            artist=artist,
            include_complete=include_complete,
            one_track=one_track,
            verdict=verdict,
            progress=lambda m: status.update(f"reading release {m}"),
        )
    for r in report.releases:
        mark = {"gaps": "[yellow]gaps[/yellow]", "complete": "[green]complete[/green]"}.get(
            r.status, "[green]complete by group[/green]"
        )
        own = f" [dim]({r.verdict.value})[/dim]" if r.verdict else ""
        console.print(
            f"{escape(r.artist)} — [bold]{escape(r.title)}[/bold]  {r.here + r.by_group}/{r.total}"
            f" ({r.by_group} by group) {mark}{own}  [dim]{r.release_mbid}[/dim]"
        )
        for e in r.entries:
            v = f" [dim]({e.verdict.value})[/dim]" if e.verdict else ""
            state_ = "" if e.state == "missing" else f" [dim]{e.state}[/dim]"
            console.print(
                f"   {e.disc}.{e.position:<3} {escape(e.title)} [dim]{escape(e.artist)} {_length(e.length)}"
                f"[/dim]{state_}{v}" + (f" [dim]{e.recording_mbid}[/dim]" if is_verbose() else "")
            )
    for mbid, err in report.failed.items():
        console.print(f"[red]{mbid}: {escape(err)}[/red]")
    hidden = (
        f", {report.hidden_one_track} with one track owned hidden (--one-track shows them)"
        if report.hidden_one_track
        else ""
    )
    done(
        f"{len(report.releases)} releases listed, {sum(r.missing for r in report.releases)} tracks missing"
        f"{hidden} ({mb.requests} MusicBrainz requests)"
    )


@gaps_app.command("artist")
def artist(
    ctx: typer.Context,
    name: str = typer.Argument(
        ..., help="Artist name (as the files' album artist) or MusicBrainz artist id."
    ),
    types: list[str] | None = typer.Option(
        None,
        "--type",
        "-t",
        help="Also show this release group type (single, live, compilation, soundtrack, demo, ...; 'all').",
    ),
    verdict: Verdict | None = _VERDICT,
    refresh: bool = _REFRESH,
) -> None:
    """The artist's release groups with no file: the discography (albums, EPs), other types on request."""
    state: AppState = ctx.obj
    mb = _client(refresh)
    try:
        mbid, known = resolve_artist(state.session, mb, name)
        with console.status("reading MusicBrainz"):
            g = artist_gaps(
                state.session, mb, mbid, types=frozenset(types or ()), verdict=verdict, name=known
            )
    except (ArtistNotFoundError, MusicBrainzError) as exc:
        console.print(f"[red]{escape(str(exc))}[/red]")
        raise typer.Exit(1) from exc
    table = Table(box=None, pad_edge=False)
    for col in ("date", "release group", "type", "credit", "verdict", "id"):
        table.add_column(col)
    for r in g.missing:
        kind = " + ".join([r.primary_type or "Other", *r.secondary_types])
        table.add_row(
            r.first_release_date,
            escape(r.title),
            kind,
            escape(r.artist),
            r.verdict.value if r.verdict else "",
            f"[dim]{r.release_group_mbid}[/dim]",
        )
    console.print(f"[bold]{escape(g.name)}[/bold] [dim]{g.artist_mbid}[/dim]")
    if g.missing:
        console.print(table)
    hidden = f", {g.hidden_singles} singles of skipped release groups hidden" if g.hidden_singles else ""
    done(
        f"{g.owned}/{g.shown} release groups owned, {len(g.missing)} missing{hidden} ({mb.requests} requests)"
    )


@gaps_app.command("playlist")
def playlist(
    ctx: typer.Context,
    release_mbid: str = typer.Argument(..., help="The release (a soundtrack, a compilation) to play whole."),
    name: str | None = typer.Option(None, "--name", help="Playlist name (default: the release's title)."),
    dry_run: bool = DRY_RUN,
    yes: bool = YES,
) -> None:
    """Make a release a playlist in Navidrome, once: each track's group, in tracklist order."""
    state: AppState = ctx.obj
    state.dry_run = dry_run
    check_player(yes)
    try:
        with open_player(state) as player:
            res = build_release_playlist(
                state.session, player, _client(), release_mbid, name, dry_run=dry_run
            )
    except (ValueError, MusicBrainzError) as exc:
        console.print(f"[red]{escape(str(exc))}[/red]")
        raise typer.Exit(1) from exc
    for t in res.missing:
        where = f"{t.disc}.{t.position}"
        console.print(f"   [yellow]missing[/yellow] {where} {escape(t.title)} [dim]{escape(t.artist)}[/dim]")
    left_out = f", {len(res.built.no_song)} not in the player yet" if res.built.no_song else ""
    done(
        f"playlist {escape(res.built.name)} created: {res.built.songs} tracks{left_out}, "
        f"{len(res.missing)} missing"
    )
