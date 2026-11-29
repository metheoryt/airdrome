"""The live play pull: new ListenBrainz listens in, matched and copied to plays (docs/model.md *Where plays
come from*).

Only the aliases that got a new scrobble go through `land`'s alias steps (augment, match, copy plays), so a
pull costs as much as the listens it brings, not as much as the whole history.
"""

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from airdrome.cloud.listenbrainz.scrobble import ListenBrainzListParser, ListenBrainzScrobble
from airdrome.enums import Source
from airdrome.library.dates import refresh_date_added
from airdrome.models import TrackAlias, TrackAliasScrobble, TrackPlay

from .augment_aliases import maybe_complete_alias
from .copy_plays import copy_alias_plays
from .match_aliases import do_match_aliases


# A listen can reach ListenBrainz after newer ones did (Spotify's import runs behind, Navidrome retries
# a failed submission later with the original time), and the API filters by listen time, not arrival.
# Re-reading a few days back catches those; the moments already stored are skipped, so it costs nothing.
REFETCH = timedelta(days=3)

# Every scrobble that came through ListenBrainz: its own, and Navidrome's (kept apart, *Play*).
LIVE_PLATFORMS = (Source.LISTENBRAINZ, Source.NAVIDROME)


@dataclass
class PullStats:
    """What one pull did."""

    after: datetime | None = None  # listens strictly after this moment were fetched
    fetched: int = 0
    stored: int = 0  # new scrobbles
    known: int = 0  # moments already stored (the refetch window, or another service's listen)
    from_navidrome: int = 0  # of the stored, listens Navidrome made
    aliases_created: int = 0
    matched: int = 0  # of the aliases that were unbound before this pull
    unmatched: int = 0
    plays: int = 0  # new plays copied from the stored scrobbles
    dates_moved: int = 0


def latest_live_scrobble(s: Session) -> datetime | None:
    """The newest stored scrobble that came through ListenBrainz, if any."""
    return s.scalars(
        select(func.max(TrackAliasScrobble.date)).where(TrackAliasScrobble.platform.in_(LIVE_PLATFORMS))
    ).one()


def pull_start(s: Session) -> datetime | None:
    """Where a pull starts: `REFETCH` before the newest stored ListenBrainz scrobble; None fetches all."""
    latest = latest_live_scrobble(s)
    return latest - REFETCH if latest else None


def store_listens(s: Session, listens: Iterable[ListenBrainzScrobble], threshold: float = 0.4) -> PullStats:
    """Store the listens whose moment is new, then match their aliases and copy their plays. Flushes only."""
    listens = list(listens)
    stats = PullStats(fetched=len(listens))
    imported = ListenBrainzListParser(listens).import_aliases_scrobbles(s)
    stats.stored = imported.scrobbles_created
    # Stored already, or a second listen at a moment of this batch: either way, not stored again.
    stats.known = stats.fetched - stats.stored
    stats.aliases_created = imported.aliases_created
    if not imported.alias_ids:
        return stats

    stats.from_navidrome = s.scalars(
        select(func.count(TrackAliasScrobble.id)).where(
            TrackAliasScrobble.id.in_(imported.scrobble_ids),
            TrackAliasScrobble.platform == Source.NAVIDROME,
        )
    ).one()

    aliases = s.scalars(select(TrackAlias).where(TrackAlias.id.in_(imported.alias_ids))).all()
    for alias in aliases:  # land step 2, scoped: blank artist/album borrowed from sibling aliases
        maybe_complete_alias(alias, s)
    stats.matched, stats.unmatched = do_match_aliases(s, threshold=threshold, only_ids=imported.alias_ids)

    # Every scrobble of a touched alias, not only the new ones: an alias bound just now brings its
    # older scrobbles along, as `land`'s copy step would. The upsert keeps it idempotent.
    for alias in aliases:
        if alias.track_id is not None:
            copy_alias_plays(s, alias)
    s.flush()
    stats.plays = s.scalars(
        select(func.count(TrackPlay.id)).where(TrackPlay.source_scrobble_id.in_(imported.scrobble_ids))
    ).one()
    stats.dates_moved = refresh_date_added(s, {a.track_id for a in aliases if a.track_id is not None})
    return stats
