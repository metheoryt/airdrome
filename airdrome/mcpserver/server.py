"""The FastMCP server: thin tools over the wanted lists, the track card and the manual point edits.

Each tool opens its own `tool_session`, calls one domain function and returns plain JSON data, so a tool
call is one transaction: it commits when the call succeeds and rolls back when it raises. An `EditError`
or any other `ValueError` (unknown id, bad cursor) reaches the client as a tool error
carrying its message.
"""

import contextlib
import threading
from collections.abc import Callable
from dataclasses import asdict

from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from pydantic_core import to_jsonable_python
from sqlalchemy import Engine
from sqlalchemy.orm import Session

from airdrome.cloud.musicbrainz.api import MusicBrainz, NotCachedError
from airdrome.conf import settings
from airdrome.enums import DecisionOrigin, Verdict, VerdictTarget
from airdrome.library import card, edits, review, search
from airdrome.normalize.dedup.recording import MatchCache
from airdrome.normalize.dedup.store import resolve_library
from airdrome.playlists import edits as playlists, mirrors
from airdrome.playlists.build import import_playlists
from airdrome.playlists.release import build_release_playlist
from airdrome.playlists.source_remote import SERVICE_PROVIDERS, SourcePlaylistRemote
from airdrome.subsonic.adapter import SubsonicAdapter
from airdrome.subsonic.client import SubsonicError, client_from_settings
from airdrome.tagging.plan import DEFAULT_TYPES, Plan, make_plan
from airdrome.tagging.workspace import Workspace, WorkspaceError, adopt, stage
from airdrome.terminal.status import pipeline_counts
from airdrome.wanted import gaps, lists, verdicts
from airdrome.wanted.paging import window

from .session import tool_session


INSTRUCTIONS = """Airdrome is the owner's music library hub (it migrates a library and listening history
into Navidrome). Use these tools to help the owner decide which missing tracks to acquire and to fix
track identity by hand; `search_music` answers "do I have this anywhere?". Every list except
`search_music` is paged: pass the previous `next_cursor` back as `cursor`; it is None at the end.
Ids are Airdrome track ids and alias ids. Every edit commits at once and survives later `land` and
`dedup` runs. The `player_playlist*` / `playlist_*` tools edit the owner's playlists in the library player
(Navidrome) directly: their ids are the player's own playlist and song ids, positions count from 0, and
each edit reaches the player at once or fails with the reason (nothing is queued). A streaming service's
playlist (`source_playlists`) goes into the player once (`playlist_import`) or as a mirror airdrome keeps
(`playlist_mirror`)."""

# Writes run one at a time. Sync tools run in a threadpool, and an edit replans the whole library from
# what it reads: two overlapping edits would each plan without the other's decision.
WRITE_LOCK = threading.Lock()


def _offline() -> MusicBrainz:
    """The MusicBrainz client the tools use: the disk cache only, never the network (docs/model.md *Gap*)."""
    return MusicBrainz(settings.musicbrainz_cache, offline=True)


def _gap_target(
    recording_mbid: str | None, release_mbid: str | None, release_group_mbid: str | None
) -> tuple[VerdictTarget, str] | None:
    """The one gap target given (kind, id), None when none is; a `ToolError` when several are."""
    given = [
        (kind, mbid)
        for kind, mbid in (
            (VerdictTarget.RECORDING, recording_mbid),
            (VerdictTarget.RELEASE, release_mbid),
            (VerdictTarget.RELEASE_GROUP, release_group_mbid),
        )
        if mbid is not None
    ]
    if len(given) > 1:
        raise ToolError("give one MusicBrainz id: recording_mbid, release_mbid or release_group_mbid")
    return given[0] if given else None


def build_server(engine: Engine) -> FastMCP:
    """The `airdrome` MCP server, every tool running in its own session on `engine`."""
    # Masked: an unexpected exception (SQL text, bound params) reaches the client as a generic error;
    # the expected ones are raised as `ToolError`, whose message always comes through.
    mcp = FastMCP("airdrome", instructions=INSTRUCTIONS, mask_error_details=True)
    # The recording scan's fingerprint matches, kept for the server's lifetime: a same/different/canon
    # edit and `review_pairs` replan the whole library, and the matches are nearly all of that time. Keyed
    # by the fingerprints' content, so no writer (this server or the CLI) can leave it stale.
    matches = MatchCache()

    def call(s: Session, fn: Callable[[Session], dict]) -> dict:
        """Run `fn` on `s` and serialize its result; a `ValueError` becomes a tool error (and rolls back)."""
        try:
            # Serialize inside the session: the result may still read lazy attributes.
            return to_jsonable_python(fn(s))
        except ValueError as exc:  # EditError is a ValueError
            raise ToolError(str(exc)) from exc

    def run(fn: Callable[[Session], dict]) -> dict:
        """Run `fn` in one committed session."""
        with tool_session(engine, matches) as s:
            return call(s, fn)

    def write(fn: Callable[[Session], dict]) -> dict:
        """Run `fn` in one committed session under the write lock, held through the commit."""
        with WRITE_LOCK, tool_session(engine, matches) as s:
            return call(s, fn)

    @mcp.tool
    def wanted_library(
        cursor: str | None = None, limit: int = 50, verdict: Verdict | None = None, query: str | None = None
    ) -> dict:
        """List part 1 of the wanted list: tracks in the owner's library that have no audio file yet.

        The library is what the owner deliberately collected (the iTunes/Apple Music library XML, later
        Spotify liked songs and own playlists); scrobble-only tracks are not in it. Rows are canon groups
        (duplicates collapsed, plays summed over the group), oldest `date_added` first. Each row has
        plays, first/last played, months played, `playlists` (how many source playlists list it), loved,
        rating, sources, the owner's `verdict` and `similar_with_file` (a similar track that already has a
        file — maybe the same song).
        `verdict` filters: "wanted" or "skip"; omitted, rows marked "skip" are hidden. `query` matches
        title/artist/album. `limit` defaults to 50, max 200.
        """
        return run(lambda s: asdict(lists.wanted_library(s, cursor, limit, verdict, query)))

    @mcp.tool
    def wanted_scrobbled(
        cursor: str | None = None,
        limit: int = 50,
        verdict: Verdict | None = None,
        query: str | None = None,
        include_unmatched: bool = True,
    ) -> dict:
        """List part 2 of the wanted list: what the owner listened to (scrobbles) but has no file for.

        Rows of kind "track" are file-less canon groups with plays; rows of kind "unmatched" are scrobbled
        aliases bound to no track, collapsed on artist + title (`alias_ids` lists them; `rejected: true`
        when the owner marked one as matching nothing, false on track rows). Most played first. Same
        signals and filters as `wanted_library`; "skip" rows are hidden unless `verdict` asks for them.
        `include_unmatched=false` keeps only track rows. `limit` defaults to 50, max 200.
        """
        return run(
            lambda s: asdict(lists.wanted_scrobbled(s, cursor, limit, verdict, query, include_unmatched))
        )

    @mcp.tool
    def track_card(track_id: int) -> dict:
        """Everything about the canon group of `track_id` (any member id works).

        Returns the canon, every member with its sources and files (path, bitrate, which one is main),
        bound aliases (top 50 by scrobbles, plus `aliases_total`), summed plays, `playlists` (the player's
        that hold it, by the player's id), `source_playlists` (the streaming services' that list it), the
        group's verdict, and `decisions`: `pairs` (every manual same/different decision naming a member,
        newest first, each end with its key and live `track_id`, and a `status` — accepted, superseded by a
        newer decision, or dead because an end names no track in the library) and `canons` (manual canon
        choices among the members). Use it before any edit to check identity.
        """
        return run(lambda s: card.track_card(s, track_id))

    @mcp.tool
    def search_music(query: str, limit: int = 20) -> dict:
        """Find music by words, in the library and in the music folders on disk.

        Words match whole, in any order, ignoring case, accents and punctuation; the last word may be
        cut short. `tracks` lists canon groups with a matching member (title, artist, album, album artist),
        most played first, each with its files (`has_file`), plays, `in_library` and verdict; pass its
        `track_id` to `track_card`. `disk` walks the configured music folders: a `folder` row is a folder
        whose path matches, with its audio count, how many of those are imported, and its subfolders with
        no audio at all (often only cover art left: a file that was there once); a `file` row is an audio
        file whose path matches, `track_id` null when it was never imported. Each section returns at most
        `limit` rows (default 20, max 200) and its `total`; narrow the query rather than paging.
        """
        return run(lambda s: search.search(s, query, limit))

    @mcp.tool
    def unmatched_aliases(cursor: str | None = None, limit: int = 50, query: str | None = None) -> dict:
        """Scrobbled aliases bound to no track, collapsed on artist + title, each with bind candidates.

        Every row carries up to 5 candidate canon tracks with a similarity score (looser than `land`'s
        own matching, so check each by hand). Bind the right one with `bind_aliases`, or mark the row
        as matching nothing with `reject_aliases` (rejected rows say `rejected: true`).
        `limit` defaults to 50, max 200.
        """
        return run(lambda s: card.unmatched_aliases(s, cursor, limit, query))

    @mcp.tool
    def library_status() -> dict:
        """Per-stage counts of the pipeline: imported, canonical, files, dedup, synced and wanted verdicts."""
        return run(pipeline_counts)

    @mcp.tool
    def release_gaps(
        release_mbids: list[str] | None = None,
        artist: str | None = None,
        include_complete: bool = False,
        one_track: bool = False,
        verdict: Verdict | None = None,
        cursor: str | None = None,
        limit: int = 50,
    ) -> dict:
        """Missing tracks of releases: for each release, owned/total and the tracklist entries with no file.

        A release (one edition of an album, single or compilation, by MusicBrainz release id) is compared
        with the library's files by recording id. Each entry is "here" (a file tagged from this release),
        "by_group" (the library has the recording from another release: not a gap), "missing" or "removed"
        (the owner took it out of the library: not a gap, never suggest it). A release's `status` is
        "gaps", "complete" or "complete_by_group" (every entry owned, some only on other releases — an
        expected partial). Without `release_mbids`, every release the library holds a
        file of is checked (only those of `artist`, a name or MusicBrainz artist id, when given) and only
        releases with a gap are listed unless `include_complete`; with `release_mbids`, those are listed
        with every entry. Of the checked releases, one with a gap where only one track is owned (almost
        always a song from a playlist, not a collected album) is left out unless `one_track`, or unless
        the owner gave it, its release group or a missing entry a verdict; `hidden_one_track` counts
        those left out. `verdict` filters like the wanted lists: omitted, skipped releases (or release
        groups) and skipped tracks are hidden. Reads MusicBrainz answers kept on disk only: `uncached`
        lists releases not fetched yet — the owner runs `airdrome gaps release` to fetch them. Mark a
        missing entry, a release or a release group with `set_verdict`. `limit` defaults to 50, max 200.
        """

        def go(s: Session) -> dict:
            """Compute the gaps from the cache and page the releases."""
            report = gaps.release_gaps(
                s,
                _offline(),
                release_mbids=release_mbids,
                artist=artist,
                include_complete=include_complete,
                one_track=one_track,
                verdict=verdict,
            )
            page = window(
                "release_gaps",
                report.releases,
                lambda r: (r.artist.casefold(), r.title.casefold(), r.release_mbid),
                cursor,
                limit,
            )
            return {
                **asdict(page),
                "uncached": report.uncached,
                "failed": report.failed,
                "hidden_one_track": report.hidden_one_track,
            }

        return run(go)

    @mcp.tool
    def artist_gaps(
        artist: str,
        types: list[str] | None = None,
        verdict: Verdict | None = None,
        cursor: str | None = None,
        limit: int = 50,
    ) -> dict:
        """Missing releases of an artist: the MusicBrainz release groups no file of the library is from.

        `artist` is a name (as the files' album artist) or a MusicBrainz artist id. By default only the
        discography is shown: release groups of type Album or EP with no secondary type or Remix only. A
        release group credited to several artists counts for each. `types` adds other kinds (single, live,
        compilation, soundtrack, demo, mixtape, dj-mix, interview, spokenword, audiobook, other, or "all").
        A missing single whose recordings all sit on a skipped release group is hidden (`hidden_singles`).
        `shown` / `owned` count the release groups of the view. `verdict` filters like the wanted lists:
        omitted, skipped release groups are hidden. Reads MusicBrainz answers kept on disk only: an artist
        never fetched is an error naming `airdrome gaps artist`. Mark a release group with `set_verdict`.
        `limit` defaults to 50, max 200.
        """

        def go(s: Session) -> dict:
            """Resolve the artist and compute the gaps from the cache."""
            mb = _offline()
            mbid, name = gaps.resolve_artist(s, mb, artist)
            try:
                g = gaps.artist_gaps(s, mb, mbid, types=frozenset(types or ()), verdict=verdict, name=name)
            except NotCachedError:
                raise ValueError(
                    f"artist {artist!r} was not fetched from MusicBrainz yet: run `airdrome gaps artist`"
                ) from None
            page = window(
                "artist_gaps",
                g.missing,
                lambda r: (r.first_release_date or "9999", r.title.casefold(), r.release_group_mbid),
                cursor,
                limit,
            )
            body = asdict(g)
            body["missing"] = [asdict(r) for r in page.items]
            return {**body, "total": page.total, "next_cursor": page.next_cursor}

        return run(go)

    @mcp.tool
    def set_verdict(
        verdict: Verdict,
        track_id: int | None = None,
        alias_ids: list[int] | None = None,
        recording_mbid: str | None = None,
        release_mbid: str | None = None,
        release_group_mbid: str | None = None,
        note: str | None = None,
    ) -> dict:
        """Record the owner's verdict on a wanted row: "wanted" (acquire it) or "skip" (never ask again).

        Give exactly one target: `track_id` (the whole canon group gets the verdict, replacing older
        verdicts on its members) or `alias_ids` (an unmatched row; one verdict per alias) — or, for a gap
        (`release_gaps`, `artist_gaps`), a MusicBrainz id: `recording_mbid` (a missing tracklist entry),
        `release_mbid` (a whole release) or `release_group_mbid` (every edition of it; a skipped release
        group also hides its singles in `artist_gaps`). "skip" hides the row and beats "wanted" wherever
        both apply. `note` is free text kept with the verdict. Verdicts survive `land`, `dedup` and a
        rebuilt database: they are kept in the library's decisions file by the tracks' and aliases' titles,
        artists and albums, or by the MusicBrainz id.
        """
        gap = _gap_target(recording_mbid, release_mbid, release_group_mbid)
        if sum(x is not None for x in (track_id, gap)) + bool(alias_ids) != 1:
            raise ToolError("give exactly one target: track_id, alias_ids or one MusicBrainz id")

        def go(s: Session) -> dict:
            """Apply the verdict to the one target given."""
            if gap is not None:
                mbid = verdicts.set_gap_verdict(s, gap[0], gap[1], verdict, note)
                return {"verdict": verdict, gap[0].value: mbid}
            if track_id is not None:
                canon = verdicts.set_track_verdict(s, track_id, verdict, note)
                return {"verdict": verdict, "track_id": canon.id, "alias_ids": []}
            aliases = verdicts.set_alias_verdict(s, alias_ids or [], verdict, note)
            return {"verdict": verdict, "track_id": None, "alias_ids": [a.id for a in aliases]}

        return write(go)

    @mcp.tool
    def clear_verdict(
        track_id: int | None = None,
        alias_ids: list[int] | None = None,
        recording_mbid: str | None = None,
        release_mbid: str | None = None,
        release_group_mbid: str | None = None,
    ) -> dict:
        """Remove verdicts so the row shows again as undecided.

        `track_id` clears the whole group's verdicts (members and their bound aliases); `alias_ids`
        clears those aliases'; a MusicBrainz id (`recording_mbid`, `release_mbid`, `release_group_mbid`)
        clears that gap's verdict. Returns how many verdict rows were deleted. The clearing is kept in the
        library's decisions file too, so a rebuilt database does not bring the verdicts back.
        """
        gap = _gap_target(recording_mbid, release_mbid, release_group_mbid)
        if gap is not None:
            if track_id is not None or alias_ids:
                raise ToolError("give a MusicBrainz id alone, or track_id and/or alias_ids")
            return write(lambda s: {"deleted": verdicts.clear_gap_verdict(s, gap[0], gap[1])})
        if track_id is None and not alias_ids:
            raise ToolError("give track_id and/or alias_ids, or one MusicBrainz id")
        return write(lambda s: {"deleted": verdicts.clear_verdict(s, track_id=track_id, alias_ids=alias_ids)})

    @mcp.tool
    def review_pairs(cursor: str | None = None, limit: int = 50) -> dict:
        """The pairs Airdrome is unsure about, for the owner to settle with "same" or "different".

        Rows of kind "file": an `unsure` file — imported beside a file of the same track (or group) whose
        audio it does not surely match — against the file it would have to replace. `reason` says why:
        `tags_only` (the audio differs), `duration_gap` (same audio, different length: a cut, radio or
        extended version), `no_fingerprint`, `recording_id` or `advisory` (same audio, a different
        explicit/clean marking); `score` is the fingerprint similarity. Settle one with `mark_same_files`
        (one track, both files kept, the better may play) or `set_version_label` (a different version:
        the file gets its own track). Rows of kind "tracks": two tracks with matching
        audio but different lengths; settle with `mark_same_track` or `mark_different_tracks`. Every side
        shows its duration, bitrate, path and `advisory` (explicit / clean / unmarked). A row leaves the
        list once a decision covers it. Computed on every call; `limit` defaults to 50, max 200.
        """
        return run(lambda s: review.review_pairs(s, cursor, limit))

    @mcp.tool
    def mark_same_files(file_id_a: int, file_id_b: int) -> dict:
        """Mark two files of one group as the same recording: an unsure pair kept as one track.

        Stored by the files' content hashes, so it survives `land` and a rebuilt database. The unsure flag
        clears and the group's main file is re-picked, so the better file may now play. Returns the card of
        the group. Two tracks are joined with `mark_same_track` instead.
        """

        def go(s: Session) -> dict:
            """Store the decision and read the group's card back."""
            fa, _fb = edits.mark_same_files(s, file_id_a, file_id_b)
            assert fa.track_id is not None
            return card.track_card(s, fa.track_id)

        return write(go)

    @mcp.tool
    def choose_main_file(file_id: int, clear: bool = False) -> dict:
        """Choose the file that plays for its group: "this file plays", whatever its quality.

        The group (a track with its twins) plays one main file, normally its best copy (explicit before
        clean, then lossless, then bitrate). Use this when the owner wants another file of the group to
        play — e.g. the long album version over a higher-bitrate shortened edit. The chosen file beats the
        ranking, an unsure flag and a manual fold, for as long as it stays in the group; the group's other
        choices are dropped. A review row with the chosen file on either side leaves `review_pairs`. Stored
        by the file's content hash in the library's decisions file, so it survives `land`, `dedup` and a
        rebuilt database. Takes effect in the player after `organize` (the old main moves to Copies/) and
        `navi push`. `clear` true drops every choice in the file's group instead, so the best copy plays
        again. Returns the card of the group, whose files show `chosen`.
        """

        def go(s: Session) -> dict:
            """Store or clear the choice and read the group's card back."""
            tf = edits.clear_main_choice(s, file_id) if clear else edits.choose_main_file(s, file_id)
            assert tf.track_id is not None
            return card.track_card(s, tf.track_id)

        return write(go)

    @mcp.tool
    def set_version_label(file_id: int, label: str | None) -> dict:
        """Mark one file as a different version of its track: "<label>" (e.g. "acoustic", "clean", "live").

        The answer to an unsure pair whose two files are NOT the same recording. The file (with every
        file of the same bytes) moves to its own track — the same title, artist and album, with this
        version — which is kept apart from the old one by a "different" decision; both re-pick their main
        file. Stored by the file's content hash in the library's decisions file, so the split survives
        `land`, `dedup` and a rebuilt database. `label` null removes the label and moves the file back.
        Returns the card of the track the file ends on.
        """

        def go(s: Session) -> dict:
            """Label the file and read its track's card back."""
            tf = edits.set_version_label(s, file_id, label)
            assert tf.track_id is not None
            return card.track_card(s, tf.track_id)

        return write(go)

    @mcp.tool
    def mark_same_track(track_id_a: int, track_id_b: int, canon_track_id: int | None = None) -> dict:
        """Mark two tracks as the same track: their canon groups merge into one.

        `canon_track_id` (one of the two) is the track to make the merged group's canon: the one the group
        is shown as, and whose file plays (a censored or otherwise marked copy never takes over by quality).
        Give it whenever the two differ in explicit/clean marking. When it is omitted and they differ, the
        result's `suggested_canon` is the id of the explicit one (never picked silently): call again with it
        as `canon_track_id` to set it.

        Stored as a manual decision (the newest decision wins), so it survives `land` and `dedup` and
        outranks automatic grouping, recording ids included: it can fold one recording into the one the
        owner listens to. An older "different" decision it contradicts is superseded. The result is what
        a following `dedup` run gives; returns the card of the group `track_id_a` ends in, whose
        `decisions` show what was accepted.
        """

        def go(s: Session) -> dict:
            """Store the decision; suggest a canon when none was named and the markings differ."""
            a, b = edits.check_pair(s, track_id_a, track_id_b)
            suggested = edits.suggest_canon(a, b) if canon_track_id is None else None
            canon = edits.mark_same(s, track_id_a, track_id_b, canon_track_id)
            return {
                **card.track_card(s, canon.id),
                "suggested_canon": suggested.id if suggested is not None else None,
            }

        return write(go)

    @mcp.tool
    def choose_canon(track_id: int) -> dict:
        """Make `track_id` the canon of its group: the track the group is shown as and whose file plays.

        The file that plays may instead be a better copy from a track airdrome itself joined to the canon,
        or the one the owner named with `choose_main_file`.

        Stored as a manual canon choice, the newest one, so it beats every older choice in the group and
        survives `land`, `dedup` and a rebuilt database (the library's decisions file). The other members
        stay in the group as its twins; the group's main file is re-picked. On a track in no group the
        choice is kept and applies once the track joins one. Returns the group's card.
        """

        def go(s: Session) -> dict:
            """Store the choice and read the group's card back."""
            return card.track_card(s, edits.choose_canon(s, track_id).id)

        return write(go)

    @mcp.tool
    def mark_different_tracks(track_id_a: int, track_id_b: int) -> dict:
        """Mark two tracks as different tracks: they are kept in separate groups.

        Stored as a manual decision (the newest decision wins) that survives `land` and `dedup` and blocks
        automatic grouping of the two. Older "same" decisions it contradicts are superseded, so when the
        two were joined through a chain of manual decisions, the resolution decides which track leaves:
        read both returned cards (`a` and `b`) for the outcome. For two files of one track use
        `set_version_label` (they differ) or `mark_same_files` (they are the same).
        """

        def go(s: Session) -> dict:
            """Split the pair and read both cards back."""
            edits.mark_different(s, track_id_a, track_id_b)
            res = resolve_library(s)  # one resolution for both cards
            return {"a": card.track_card(s, track_id_a, res), "b": card.track_card(s, track_id_b, res)}

        return write(go)

    @mcp.tool
    def bind_aliases(alias_ids: list[int], track_id: int) -> dict:
        """Bind scrobbled aliases to a track by hand, moving their plays into its history.

        A manual bind outranks automatic matching and survives `land`, even on a rebuilt database: it is
        kept in the library's decisions file under the alias's title, artist and album and the track's
        names. It withdraws a reject of those aliases; `reject_aliases` withdraws the bind. Returns the
        track's card.
        """
        return write(lambda s: card.track_card(s, edits.bind_aliases(s, alias_ids, track_id).id))

    @mcp.tool
    def reject_aliases(alias_ids: list[int]) -> dict:
        """Mark aliases as matching no track: unbound for good, their plays removed from any track.

        `land` will not match them again, even on a rebuilt database: the reject is kept in the library's
        decisions file under the alias's title, artist and album. Undo by binding them with `bind_aliases`.
        """

        def go(s: Session) -> dict:
            """Reject the aliases and echo their ids."""
            edits.reject_aliases(s, alias_ids)
            return {"rejected": alias_ids}

        return write(go)

    # -- the tagging workspace (#66) --------------------------------------------------------------------

    def _plan(s: Session, artist: str, types: list[str] | None) -> Plan:
        """The artist's plan from the kept MusicBrainz answers; never fetched is a tool error."""
        try:
            return make_plan(s, _offline(), artist, frozenset(t.casefold() for t in types or DEFAULT_TYPES))
        except NotCachedError:
            raise ValueError(
                f"artist {artist!r} was not fetched from MusicBrainz yet: the owner runs `airdrome tag fetch`"
            ) from None

    @mcp.tool
    def tagging_plan(artist: str, types: list[str] | None = None) -> dict:
        """Proposals for tagging one artist in Picard: each of their files on a MusicBrainz edition and track.

        `artist` is a name (as the files' artist or album artist) or a MusicBrainz artist id. The artist's
        files are matched by title and track length against every edition of their release groups (album,
        EP, single by default; `types` adds live, compilation, ... or "all"); the edition that explains most
        files is taken, then the next for the rest. Among equally fitting editions the original wins
        (official, the files' medium — CD for a rip, digital for AAC — then the earliest date):
        `alternatives` lists the editions that lost only on that, `ambiguous` says the owner must pick.
        An entry with `recut` is a file cut at the wrong track boundary; `tag stage` re-cuts it losslessly.
        A file marked explicit is never put on a clean track, nor a clean one on an explicit track. An
        edition with a `rival` whose `outcome` is not "review" is explicit-or-clean: unmarked files fit both
        alike, so show both and let the owner pick.

        Files already tagged from an edition are not proposed another: that edition is compared, over those
        files, with the others of its release group. `outcome` "kept": none clearly fits better (`misfits`
        are files no edition fits better; `tagged` is true when nothing on it needs staging). "review":
        `rival` fits better; `fit` on both sides says how many files each explains and the mean length gap
        in seconds. Show the owner both and let them pick; never pick for them. "proposed": for files with no
        edition in their tags. An entry whose `length` is null sits on a track MusicBrainz lists without a
        length: it matched by recording id or by its folder's titles only, so tell the owner to check it in
        Picard. `uncompared` are files whose edition is not fetched yet or gone from
        MusicBrainz, left alone. `unmatched` are files no edition explains;
        `why` says for each: `no_album` (the artist has no such album), `lengths_unknown` (that edition has
        the title but no length: not sure enough to propose), `not_fetched` (this plan did not read that
        release group; `fetch_type` is the kind to add in `tag fetch` and in `types` here, beside album,
        ep and single, since `types` replaces them), `no_fit` (read, no track fits), `no_album_tag`.
        `source_gone` files that cannot be tagged here, `uncached` release groups `airdrome tag fetch` has
        not kept yet. Reads only MusicBrainz answers kept on disk.
        """

        def go(s: Session) -> dict:
            """Build the plan."""
            p = _plan(s, artist, types)
            body = asdict(p)
            for r, out in zip(p.releases, body["releases"], strict=True):
                out["tagged"], out["recuts"] = r.tagged, r.recuts
            return body

        return run(go)

    @mcp.tool
    def tagging_stage(
        artist: str,
        release_mbids: list[str] | None = None,
        include_tagged: bool = False,
        open_picard: bool = True,
        types: list[str] | None = None,
    ) -> dict:
        """Stage the artist's planned files for Picard: workspace copies, then Picard loads them.

        Copies the files that need work (or, with `release_mbids`, those editions whole; files already tagged
        only with `include_tagged`) into `LIBRARY_DIR/.airdrome/tagging/<artist>/work/`,
        re-cuts the wrong cuts losslessly, writes the release id and release track id into the copies so
        Picard places each onto its track, and sends them to the running Picard (`open_picard`). The
        sources are only read. An edition under review (counted in `review`) or explicit-or-clean
        (`either`) is skipped until the owner picks a side: pass that side's id in `release_mbids`. A file
        already staged and not adopted is left as it is. The owner then checks and saves in Picard;
        `tagging_adopt` takes the saves back.
        """

        def go(s: Session) -> dict:
            """Plan, then stage."""
            p = _plan(s, artist, types)
            try:
                r = stage(
                    p,
                    releases=set(release_mbids) if release_mbids else None,
                    include_tagged=include_tagged,
                    open_picard=open_picard,
                )
            except WorkspaceError as exc:  # both sides of a review named: the reason must reach the client
                raise ValueError(str(exc)) from None
            return asdict(r)

        return write(go)

    @mcp.tool
    def tagging_adopt(artist: str) -> dict:
        """Put the copies the owner saved in Picard over their sources, then re-read those files.

        A copy is adopted when Picard saved it with a recording and a release id and its source is unchanged
        since staging (`changed` lists the ones left alone). The original is kept in the workspace's
        `replaced/` folder until the owner runs `airdrome tag clean`, which deletes it only after proving
        the new file is picked up. The owner's decisions on a file follow it, a re-cut one too.
        `not_saved` counts copies Picard has not saved yet; `missing` / `ambiguous` / `strays` report copies
        that cannot be paired with their source.
        """

        def go(s: Session) -> dict:
            """Find the workspace and adopt."""
            return asdict(adopt(s, Workspace.find(s, _offline(), artist)))

        return write(go)

    # ── the player's playlists (#92) ─────────────────────────────────────────

    def player(fn: Callable[[Session, SubsonicAdapter], dict], *, edit: bool, several: bool = False) -> dict:
        """Run `fn` on the player's playlists through its API, under the write lock when it edits.

        The player is reached on every call and nothing is queued: a player that cannot be reached is a
        tool error naming it (never a credential), and the session rolls back. `several`: `fn` writes and
        commits playlist by playlist, so the ones before a failure are done.
        """
        try:
            client = client_from_settings()
        except ValueError as exc:
            raise ToolError(str(exc)) from exc
        lock = WRITE_LOCK if edit else contextlib.nullcontext()
        adapter: SubsonicAdapter | None = None
        try:
            with lock, tool_session(engine, matches) as s:
                adapter = SubsonicAdapter(s, client, settings.navidrome_music_root)
                with adapter:
                    return call(s, lambda s: fn(s, adapter))
        except SubsonicError as exc:  # a RuntimeError: masked unless turned into a ToolError here
            sent = adapter.write_calls if adapter is not None else 0
            # Airdrome saved nothing either way (the session rolled back). Whether the player did depends on
            # what was sent: no write, or one the player refused outright, changed nothing; a write whose
            # answer was lost may have landed, and a retry would then add the tracks twice.
            if several and sent:
                raise ToolError(
                    f"the player: {exc}; the playlists finished before it are done, and the one it failed on "
                    f"may have reached the player: read the playlists before trying again"
                ) from exc
            if sent == 0 or (sent == 1 and exc.answered):
                raise ToolError(f"the player: {exc}; nothing was changed") from exc
            raise ToolError(
                f"the player: {exc}; the edit may have reached the player, and airdrome saved nothing: "
                f"read the playlist before trying again"
            ) from exc

    @mcp.tool
    def player_playlists() -> dict:
        """The owner's playlists in the library player (Navidrome), by name.

        Each has the player's `id` (what the other playlist tools take), `name`, `song_count`, `readonly`
        (smart or file-synced: not editable) and `mirror_of` ("spotify: Liked Songs" for a playlist airdrome
        keeps as a mirror: it is rewritten from its source on every run, so its tracks cannot be edited here).
        """
        return player(playlists.list_playlists, edit=False)

    @mcp.tool
    def player_playlist(playlist_id: str, offset: int = 0, limit: int = 200) -> dict:
        """One player playlist with its entries, in order, from `offset` (at most `limit`, max 500).

        Each entry has `index` (its position from 0, what `playlist_remove` takes), `song_id` (the player's
        own id, what `playlist_reorder` takes), title/artist/album, and `track_id`: the Airdrome track it is,
        or null for a song Airdrome does not index (it stays put through every edit). `next_offset` is null
        at the end.
        """
        return player(lambda s, a: playlists.show(s, a, playlist_id, offset, limit), edit=False)

    @mcp.tool
    def playlist_add(
        playlist_id: str,
        track_ids: list[int] | None = None,
        song_ids: list[str] | None = None,
        index: int | None = None,
    ) -> dict:
        """Add to a player playlist: Airdrome tracks (`track_ids`, played as their group's main file) and/or
        player songs (`song_ids`), in that order, inserted before `index` (from 0), or at the end.

        A track with no song in the player, or an unknown song id, refuses the whole call. The edit is
        written into the player at once, then Airdrome's copy refreshes; a mirrored playlist is refused.
        """
        return player(lambda s, a: playlists.add(s, a, playlist_id, track_ids, song_ids, index), edit=True)

    @mcp.tool
    def playlist_remove(playlist_id: str, indexes: list[int], song_ids: list[str]) -> dict:
        """Remove the entries at `indexes` (positions from 0, as `player_playlist` shows them) from a player
        playlist; `song_ids[i]` is the song expected at `indexes[i]`. If the playlist changed since it was
        read (positions move with every edit, the owner's in the player too), the whole call is refused:
        read it again. Returns the entries removed."""
        return player(lambda s, a: playlists.remove(s, a, playlist_id, indexes, song_ids), edit=True)

    @mcp.tool
    def playlist_reorder(playlist_id: str, song_ids: list[str]) -> dict:
        """Reorder a player playlist: `song_ids` is its whole new order and must hold exactly the entries it
        has, each as often (read every page of `player_playlist` first); anything else is refused, so no
        entry is ever dropped by a reorder. Use `playlist_add` / `playlist_remove` to change what it holds."""
        return player(lambda s, a: playlists.reorder(s, a, playlist_id, song_ids), edit=True)

    @mcp.tool
    def playlist_rename(playlist_id: str, name: str) -> dict:
        """Rename a player playlist (Airdrome's copy is renamed with it; a mirror goes on being
        rewritten from its source). A name another playlist already has is refused."""
        return player(lambda s, a: playlists.rename(s, a, playlist_id, name), edit=True)

    @mcp.tool
    def playlist_create(
        name: str, track_ids: list[int] | None = None, song_ids: list[str] | None = None
    ) -> dict:
        """Create a player playlist named `name` holding Airdrome tracks (`track_ids`) and/or player songs
        (`song_ids`), in that order; returns its player `id`. A name already taken is refused."""
        return player(lambda s, a: playlists.create(s, a, name, track_ids, song_ids), edit=True)

    @mcp.tool
    def playlist_delete(playlist_id: str) -> dict:
        """Delete a player playlist and Airdrome's copy. Returns the entries it held, to rebuild it from if
        the owner changes their mind. Deleting a mirror's playlist ends the mirror."""
        return player(lambda s, a: playlists.delete(s, a, playlist_id), edit=True)

    # ── building playlists from a source (#95) ───────────────────────────────

    @mcp.tool
    def source_playlists() -> dict:
        """The playlists the owner's streaming services list, as their last imported exports have them.

        Each has `service` and `name` (what `playlist_import` and `playlist_mirror` take), `tracks`,
        `not_landed` (tracks airdrome has not taken in yet: a build waits for them, `airdrome land` does it)
        and `mirrored`.
        """

        def go(s: Session) -> dict:
            """Every service's playlists, by name."""
            mirrored = {(m.service, m.name_key) for m in mirrors.list_mirrors(s)}
            return {
                "playlists": [
                    {
                        "service": service,
                        "name": view.name,
                        "tracks": len(view.track_ids),
                        "not_landed": view.track_ids.count(None),
                        "mirrored": (service, key) in mirrored,
                    }
                    for service in SERVICE_PROVIDERS
                    for key, view in sorted(SourcePlaylistRemote(s, service).playlists().items())
                ]
            }

        return run(go)

    @mcp.tool
    def playlist_import(service: str, name: str) -> dict:
        """Build a streaming service's playlist in the player once; it is an ordinary playlist of the owner's
        from then on, and nothing updates it. Refused when the player already has a playlist of that name, or
        while a track of it is not landed yet. `no_song` lists the tracks left out because the player has no
        song for them."""

        def go(s: Session, a: SubsonicAdapter) -> dict:
            """Build the one playlist."""
            [built] = import_playlists(s, a, service, [name])
            return asdict(built)

        return player(go, edit=True)

    @mcp.tool
    def playlist_mirror(service: str, name: str) -> dict:
        """Keep a streaming service's playlist in the player as a mirror: a playlist of its own, named "🛬 "
        and the source's name, rebuilt now and on every run to be exactly the source's newest copy. The
        owner's edits there are overwritten; a playlist of the owner's with the source's name is left alone.
        `state` "stuck" means the mirror is recorded but not built yet, with the `reason`."""

        def go(s: Session, a: SubsonicAdapter) -> dict:
            """Record the mirror and run it."""
            [run] = mirrors.run_mirrors(s, a, mirrors.add_mirrors(s, service, [name], DecisionOrigin.MCP))
            return asdict(run)

        return player(go, edit=True)

    @mcp.tool
    def playlist_unmirror(service: str, name: str) -> dict:
        """End a mirror, by the service and the source playlist's name. Its playlist stays in the player as it
        is, an ordinary playlist of the owner's."""
        return write(lambda s: {"ended": mirrors.remove_mirrors(s, service, [name])})

    @mcp.tool
    def mirrors_run() -> dict:
        """Rebuild every mirror in the player now, instead of waiting for the schedule or a sync. Each has a
        `state`: built, unchanged, stuck (with the `reason`; the others still run) or ended (the owner deleted
        its playlist in the player, so the mirror is gone)."""
        return player(
            lambda s, a: {"mirrors": [asdict(r) for r in mirrors.run_mirrors(s, a, mirrors.list_mirrors(s))]},
            edit=True,
            several=True,
        )

    @mcp.tool
    def playlist_from_release(release_mbid: str, name: str | None = None) -> dict:
        """Build a playlist of a release (a soundtrack, a compilation) in the player once: its tracks in
        tracklist order, each played from whatever album the library has it on. Named by the release unless
        `name` is given; a name the player has is refused. `missing` lists the tracks the library lacks.
        Reads only releases already asked from MusicBrainz (`airdrome gaps release` asks)."""

        def go(s: Session, a: SubsonicAdapter) -> dict:
            """Build it from the cached release."""
            try:
                return asdict(build_release_playlist(s, a, _offline(), release_mbid, name))
            except NotCachedError as exc:
                raise ToolError(
                    f"release {release_mbid} is not cached: run `airdrome gaps release {release_mbid}` first"
                ) from exc

        return player(go, edit=True)

    return mcp
