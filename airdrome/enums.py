from enum import StrEnum


class Source(StrEnum):
    """A concrete ingestion source: the export (or service) a record was read from.

    Apple ships two distinct exports — the iTunes Library XML and the Media Services
    package — and the same track legitimately appears in both, so Apple has two values.
    `.service` collapses them back to the coarse service identity ("apple") for the few
    places that care about the platform rather than the export.
    """

    APPLE_XML = "apple_xml"
    APPLE_MS = "apple_ms"
    SPOTIFY = "spotify"
    LASTFM = "lastfm"
    LISTENBRAINZ = "listenbrainz"
    NAVIDROME = "navidrome"

    @property
    def service(self) -> str:
        return _SERVICE[self]


_SERVICE: dict[Source, str] = {
    Source.APPLE_XML: "apple",
    Source.APPLE_MS: "apple",
    Source.SPOTIFY: "spotify",
    Source.LASTFM: "lastfm",
    Source.LISTENBRAINZ: "listenbrainz",
    Source.NAVIDROME: "navidrome",
}


class BindMethod(StrEnum):
    """How an identity link (file->track, alias->track, twin->canon) was established.

    The rungs of the identity ladder, strongest evidence first, plus the manual override.
    On `TrackFile.mbid_source` only MBID (read from a tag) and ACOUSTID (looked up) occur.
    """

    MBID = "mbid"
    ACOUSTID = "acoustid"
    FINGERPRINT = "fingerprint"
    TAGS_EXACT = "tags_exact"
    TAGS_FUZZY = "tags_fuzzy"
    APPLE_PATH = "apple_path"
    DEDUP_FLAGS = "dedup_flags"
    MANUAL = "manual"


class Advisory(StrEnum):
    """A file's parental-advisory marking: the original (`explicit`) or a censored `clean` cut.

    None on a file means unmarked: neither tag nor title says which.
    """

    EXPLICIT = "explicit"
    CLEAN = "clean"


class Verdict(StrEnum):
    """The owner's call on a track or alias that is not in the library: want it, or never ask again."""

    WANTED = "wanted"
    SKIP = "skip"


class VerdictTarget(StrEnum):
    """What a wanted verdict is about: a track (stored on its group's canon), one alias, or a gap (#56).

    The gap kinds name a MusicBrainz id: a missing recording, a release or a release group.
    """

    TRACK = "track"
    ALIAS = "alias"
    RECORDING = "recording"
    RELEASE = "release"
    RELEASE_GROUP = "release_group"

    @property
    def musicbrainz(self) -> bool:
        """Whether the target is named by a MusicBrainz id (a gap) rather than by a library key."""
        return self not in (VerdictTarget.TRACK, VerdictTarget.ALIAS)


class FollowMode(StrEnum):
    """How a followed source playlist flows into airdrome on every sync (docs/model.md)."""

    NEW_ONLY = "new_only"
    """Append only tracks the source playlist never listed before."""
    MIRROR = "mirror"
    """The hub playlist is exactly the source's: tracks and order; Navidrome edits are overwritten."""


class DecisionKind(StrEnum):
    """What a manual pair decision says about two tracks: one recording, or two."""

    SAME = "same"
    DIFFERENT = "different"


class DecisionOrigin(StrEnum):
    """Where a decision came from (informational): MCP server, CLI, a file import, or the migration."""

    MCP = "mcp"
    CLI = "cli"
    IMPORT = "import"
    MIGRATED = "migrated"
