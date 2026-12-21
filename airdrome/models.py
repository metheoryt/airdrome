from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Any, TypeVar

import sqlalchemy as sa
from sqlalchemy import ForeignKey, Index, UniqueConstraint, create_engine, select, text
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.engine import Dialect
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column, relationship, validates
from sqlalchemy.types import TypeDecorator

from .cloud.apple.utils import generate_path
from .conf import settings
from .enums import (
    Advisory,
    BindMethod,
    DecisionKind,
    DecisionOrigin,
    FollowMode,
    Source,
    Verdict,
    VerdictTarget,
)
from .library import MAIN_SUBDIR
from .library.tags import LOSSLESS_CODECS, file_md5, read_tags
from .normalize.norm import normalize_name, playlist_key as playlist_key


if TYPE_CHECKING:
    from airdrome.cloud.sources import SourceTrack


T = TypeVar("T", bound="Base")


AwareDatetime = Annotated[datetime, mapped_column(sa.DateTime(timezone=True))]

AwareDatetimeDefNow = Annotated[
    datetime,
    mapped_column(sa.DateTime(timezone=True), nullable=False, default=lambda: datetime.now(UTC)),
]


class PathType(TypeDecorator):
    impl = sa.String
    cache_ok = True

    def process_bind_param(self, value: Path | str | None, dialect: Dialect) -> str | None:
        if value is None:
            return None
        if isinstance(value, str):
            return value
        return value.as_posix()

    def process_result_value(self, value: str | None, dialect: Dialect) -> Path | None:
        if value is None:
            return None
        return Path(value)


class AirdromeBase(DeclarativeBase):
    pass


class Base(AirdromeBase):
    __abstract__ = True

    @classmethod
    def get_or_create(
        cls: type[T], session: Session, defaults: dict[str, Any] | None = None, **lookups: Any
    ) -> tuple[T, bool]:
        instance = session.scalars(select(cls).filter_by(**lookups)).one_or_none()

        if instance:
            return instance, False

        params = {**lookups, **(defaults or {})}
        instance = cls(**params)
        session.add(instance)
        session.flush([instance])
        return instance, True

    def fill_nulls(self, data: dict[str, Any]) -> bool:
        """Set any field in *data* where the current value is None. Returns True if any field changed."""
        changed = False
        for field, value in data.items():
            if value is not None and getattr(self, field, None) is None:
                setattr(self, field, value)
                changed = True
        return changed

    @classmethod
    def truncate_cascade(cls, session: Session) -> None:
        session.execute(text(f"TRUNCATE TABLE {cls.__tablename__} RESTART IDENTITY CASCADE;"))
        session.commit()


class Track(Base):
    """A representation of a single track in a library."""

    __tablename__ = "track"
    __table_args__ = (
        # NULLS NOT DISTINCT: a key with NULL fields is still one key, so get_or_create and the
        # decision tables (which name tracks by this key) see exactly one row per key.
        UniqueConstraint(
            "title", "artist", "album", "album_artist", "version", postgresql_nulls_not_distinct=True
        ),
        # trigram indexes for matching
        Index(
            "ix_track_title_norm_trgm",
            "title_norm",
            postgresql_using="gin",
            postgresql_ops={"title_norm": "gin_trgm_ops"},
        ),
        Index(
            "ix_track_artist_norm_trgm",
            "artist_norm",
            postgresql_using="gin",
            postgresql_ops={"artist_norm": "gin_trgm_ops"},
            postgresql_where=text("artist_norm <> ''"),
        ),
        Index(
            "ix_track_album_norm_trgm",
            "album_norm",
            postgresql_using="gin",
            postgresql_ops={"album_norm": "gin_trgm_ops"},
            postgresql_where=text("album_norm <> ''"),
        ),
        Index(
            "ix_track_album_artist_norm_trgm",
            "album_artist_norm",
            postgresql_using="gin",
            postgresql_ops={"album_artist_norm": "gin_trgm_ops"},
            postgresql_where=text("album_artist_norm <> ''"),
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)

    # basic metadata
    title: Mapped[str]
    artist: Mapped[str | None]
    album_artist: Mapped[str | None]
    album: Mapped[str | None]
    # The owner's version label ("acoustic", "clean"), part of the natural key; "" for every track he did
    # not split off (docs/model.md, *Track*). Never NULL, so "" is the one unversioned key.
    version: Mapped[str] = mapped_column(default="", server_default="")

    # anything we would need for other things
    track_n: Mapped[int | None]
    disc_n: Mapped[int | None]
    compilation: Mapped[bool | None]
    year: Mapped[int | None]
    duration: Mapped[int | None]
    """Duration in seconds."""
    date_added: Mapped[AwareDatetimeDefNow]
    loved: Mapped[bool | None]
    album_loved: Mapped[bool | None]
    rating: Mapped[int | None]
    album_rating: Mapped[int | None]

    title_norm: Mapped[str] = mapped_column(default="")
    artist_norm: Mapped[str] = mapped_column(default="")
    album_artist_norm: Mapped[str] = mapped_column(default="")
    album_norm: Mapped[str] = mapped_column(default="")

    # duplicates
    # Invariant: canon_id is terminal — a canon is never itself a twin, so
    # canon_id chains (A->B->C) never exist. Enforced at write time by
    # flatten_canon_chains(); all readers may resolve with a single hop.
    canon_id: Mapped[int | None] = mapped_column(ForeignKey("track.id", ondelete="SET NULL"), index=True)
    # How the twin->canon link was made; meaningful only while canon_id is set.
    canon_method: Mapped[BindMethod | None] = mapped_column(sa.Enum(BindMethod, native_enum=False))
    canon_confidence: Mapped[float | None]
    # True for a twin outside its canon's core (written by the dedup apply step, read by sync).
    canon_folded: Mapped[bool] = mapped_column(default=False, server_default=sa.false())
    canon: Mapped[Track | None] = relationship(
        "Track",
        foreign_keys=[canon_id],
        back_populates="twins",
        remote_side=[id],
    )
    twins: Mapped[list[Track]] = relationship(
        "Track",
        foreign_keys=[canon_id],
        back_populates="canon",
    )

    # Other relations.
    # A Track can have multiple source records (across providers, or duplicate ids within
    #   a provider). This is rare and unrelated to deduplication.
    source_tracks: Mapped[list[SourceTrack]] = relationship(
        back_populates="track", cascade="all, delete-orphan"
    )
    aliases: Mapped[list[TrackAlias]] = relationship(back_populates="track", cascade="all, delete-orphan")
    files: Mapped[list[TrackFile]] = relationship(back_populates="track", cascade="all, delete-orphan")
    plays: Mapped[list[TrackPlay]] = relationship(back_populates="track", cascade="all, delete-orphan")
    playlist_memberships: Mapped[list[PlaylistTrack]] = relationship(
        back_populates="track", cascade="all, delete-orphan"
    )

    def __repr__(self) -> str:
        return f"<Track {self.title} by {self.artist} on {self.album}>"

    @validates("title", "artist", "album_artist", "album")
    def _populate_norm(self, key: str, value: Any) -> Any:
        setattr(self, f"{key}_norm", normalize_name(value))
        return value

    @validates("year")
    def _known_year(self, key: str, value: int | None) -> int | None:
        """Store a year of 0 (a tag without a date) as no year: it says nothing about the release (#39)."""
        return value or None

    @property
    def table_row(self) -> tuple[str, str | None, str | None, str | None]:
        return self.title, self.artist, self.album_artist, self.album

    @property
    def main_file(self) -> TrackFile | None:
        return next((t for t in self.files if t.is_main), None)

    @property
    def group(self) -> TrackGroup:
        """This track's dedup group, viewed through it as the main-file owner."""
        return TrackGroup.of(self)

    @property
    def path_artist(self) -> str:
        if self.compilation:
            return "Compilations"
        elif self.album_artist:
            return self.album_artist
        elif self.artist:
            return self.artist
        else:
            return "Unknown Artist"

    @property
    def path_album(self) -> str:
        return self.album or "Unknown Album"

    def generate_relative_path(self, ext: str, suffix: int = 0) -> Path:
        """Keep the main path consistent with Apple Library paths."""
        return generate_path(
            artist=self.path_artist,
            album=self.path_album,
            title=self.title,
            ext=ext,
            track_n=self.track_n,
            disc_n=self.disc_n,
            suffix=suffix,
        )


class TrackFile(Base):
    __tablename__ = "trackfile"
    __table_args__ = (
        # trigram indexes for matching
        Index(
            "ix_trackfile_title_norm_trgm",
            "title_norm",
            postgresql_using="gin",
            postgresql_ops={"title_norm": "gin_trgm_ops"},
        ),
        Index(
            "ix_trackfile_artist_norm_trgm",
            "artist_norm",
            postgresql_using="gin",
            postgresql_ops={"artist_norm": "gin_trgm_ops"},
            postgresql_where=text("artist_norm <> ''"),
        ),
        Index(
            "ix_trackfile_album_norm_trgm",
            "album_norm",
            postgresql_using="gin",
            postgresql_ops={"album_norm": "gin_trgm_ops"},
            postgresql_where=text("album_norm <> ''"),
        ),
        Index(
            "ix_trackfile_album_artist_norm_trgm",
            "album_artist_norm",
            postgresql_using="gin",
            postgresql_ops={"album_artist_norm": "gin_trgm_ops"},
            postgresql_where=text("album_artist_norm <> ''"),
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)

    # absolute path of the original file
    source_path: Mapped[Path] = mapped_column(PathType(), nullable=False, unique=True)
    # relative path of the file in the library (after organizing)
    library_path: Mapped[Path | None] = mapped_column(PathType(), nullable=True, unique=True)
    is_main: Mapped[bool] = mapped_column(default=False)
    # Bound next to files it is not surely the same as (tags or an id only, a long gap): the owner's
    # review list shows it, and it is never main while its group has another file. Set from evidence at
    # bind (`land`), cleared by the owner's file-pair "same"; not a queue.
    unsure: Mapped[bool] = mapped_column(default=False)
    # The earliest date of the copies folder import collapsed into this file and did not store: they are
    # date-added evidence of its track (docs/model.md), and import no longer knows that track.
    copies_date: Mapped[AwareDatetime | None]

    track_id: Mapped[int | None] = mapped_column(ForeignKey("track.id", ondelete="CASCADE"), index=True)
    track: Mapped[Track | None] = relationship(back_populates="files")

    # Identity-ladder evidence. mbid_source: MBID = read from a tag, ACOUSTID = looked up.
    recording_mbid: Mapped[str | None] = mapped_column(index=True)
    mbid_source: Mapped[BindMethod | None] = mapped_column(sa.Enum(BindMethod, native_enum=False))
    acoustid_id: Mapped[str | None]
    # MusicBrainz release (edition) and release group the file was tagged from, and its album artists'
    # ids ("; "-joined): what the gaps read (docs/model.md *Gap*, #56). Tags only, never looked up.
    release_mbid: Mapped[str | None] = mapped_column(index=True)
    release_group_mbid: Mapped[str | None] = mapped_column(index=True)
    album_artist_mbids: Mapped[str | None]
    content_hash: Mapped[str | None] = mapped_column(index=True)  # md5 hex of the file bytes
    # chromaprint values stored as signed int32 (uint32 does not fit Postgres INTEGER)
    fingerprint: Mapped[list[int] | None] = mapped_column(ARRAY(sa.Integer))
    fp_duration: Mapped[float | None]
    bind_method: Mapped[BindMethod | None] = mapped_column(sa.Enum(BindMethod, native_enum=False))
    bind_confidence: Mapped[float | None]

    duration: Mapped[float | None]
    bitrate: Mapped[int | None]
    # Normalized audio codec (`tags.CODECS`); None when the container is not one we recognize.
    codec: Mapped[str | None]
    # Parental advisory from tags or title; None = unmarked (ranks between explicit and clean).
    advisory: Mapped[Advisory | None] = mapped_column(sa.Enum(Advisory, native_enum=False))
    date: Mapped[str | None]

    title: Mapped[str | None]
    artist: Mapped[str | None]
    album_artist: Mapped[str | None]
    album: Mapped[str | None]

    title_norm: Mapped[str] = mapped_column(default="")
    artist_norm: Mapped[str] = mapped_column(default="")
    album_artist_norm: Mapped[str] = mapped_column(default="")
    album_norm: Mapped[str] = mapped_column(default="")

    @validates("title", "artist", "album_artist", "album")
    def _populate_norm(self, key: str, value: Any) -> Any:
        setattr(self, f"{key}_norm", normalize_name(value))
        return value

    @property
    def lossless(self) -> bool:
        """Whether the codec keeps every sample (FLAC, ALAC, PCM, WMA Lossless); unknown counts as lossy."""
        return self.codec in LOSSLESS_CODECS

    @property
    def navidrome_path(self) -> str | None:
        """Path relative to the Navidrome root (Library/), used for MediaFile matching."""
        if self.library_path and self.library_path.parts[0] == MAIN_SUBDIR:
            return self.library_path.relative_to(MAIN_SUBDIR).as_posix()
        return None

    @property
    def duration_str(self) -> str:
        if self.duration is None:
            return ""
        d = int(self.duration)
        return f"{d // 60:02d}:{d % 60:02d}"

    @property
    def absolute_path(self) -> Path:
        """
        Returns the current usable absolute path of the file.
        Prefers the library_path (joined with settings) if it exists,
        otherwise falls back to source_path.
        """
        if self.library_path:
            return settings.library_dir / self.library_path
        return self.source_path

    @property
    def tag_path(self) -> Path:
        """The copy the owner tags (docs/model.md *File*): the source while it exists, else the library copy.

        The source is the truth: the library is rebuilt from it. Only a file moved into the library
        (`organize --move`) has no source left, and then its library copy is the one to tag.
        """
        if self.library_path is None or self.source_path.is_file():
            return self.source_path
        return self.absolute_path

    def enrich(self) -> None:
        """Read tags, ids and the md5 of the file at `tag_path` into this row (no fingerprint)."""
        path = self.tag_path
        t = read_tags(path)
        self.artist = t.artist
        self.album = t.album
        self.album_artist = t.album_artist
        self.title = t.title
        self.date = t.date
        self.duration = t.duration
        self.bitrate = t.bitrate
        self.codec = t.codec
        self.advisory = t.advisory
        self.acoustid_id = t.acoustid_id
        self.release_mbid = t.release_mbid
        self.release_group_mbid = t.release_group_mbid
        self.album_artist_mbids = t.album_artist_mbids
        if t.recording_mbid:
            self.recording_mbid = t.recording_mbid
            self.mbid_source = BindMethod.MBID
        elif self.mbid_source != BindMethod.ACOUSTID:
            # No tag id: keep an AcoustID lookup result across a re-read, drop anything else.
            self.recording_mbid = None
            self.mbid_source = None
        self.content_hash = file_md5(path)


# Advisory tier (owner, 2026-11-28): the original first, a censored cut last, unmarked in between.
ADVISORY_TIER: dict[Advisory | None, int] = {Advisory.EXPLICIT: 2, None: 1, Advisory.CLEAN: 0}
# Last tie-break at equal quality: the richer container. Unknown extensions rank 0 instead of raising.
_CONTAINER_RANK = {"flac": 3, "m4a": 2, "mp3": 1}


def file_rank(tf: TrackFile) -> tuple[int, bool, int, int]:
    """The one ordering of copies (higher is better): advisory tier, lossless, kbps, container.

    Every place that picks a best copy compares this key — the main file, organize's upgrade swap,
    import's upgrade verdict. A lossless file beats any lossy one whatever its bitrate; an unknown
    bitrate counts as 0.
    """
    return (
        ADVISORY_TIER[tf.advisory],
        tf.lossless,
        (tf.bitrate or 0) // 1000,
        _CONTAINER_RANK.get(tf.source_path.suffix[1:].lower(), 0),
    )


@dataclass(frozen=True)
class TrackGroup:
    """A dedup group viewed through its organized main file.

    `main` owns the `is_main` TrackFile (the entry point when syncing) and need
    not be the canon; `canon` is the group root. Plays and ratings aggregate
    across `members` (canon + twins), while the synced MediaFile is keyed off
    `main`. canon_id is terminal (flatten_canon_chains), so one hop reaches the
    root.
    """

    main: Track  # owner of the is_main file
    canon: Track  # group root
    members: list[Track]  # [canon, *canon.twins]

    @classmethod
    def of(cls, track: Track) -> TrackGroup:
        canon = track.canon or track
        return cls(main=track, canon=canon, members=[canon, *canon.twins])

    @staticmethod
    def select_main_file(files: list[TrackFile]) -> TrackFile:
        """Pick the best copy among `files` by `file_rank`: advisory tier first, then quality.

        Shared by organize (placing the main vs copies on disk), dedup's main-file recompute and
        import's `classify`, so all agree on which file leads a group. `max` keeps the first of equals.
        """
        return max(files, key=file_rank)

    @property
    def core_members(self) -> list[Track]:
        """The canon plus the twins automatic grouping alone would have joined (`canon_folded` False)."""
        return [m for m in self.members if m is self.canon or not m.canon_folded]

    def main_candidates(self) -> list[TrackFile]:
        """The files the group's main may come from: the core's, or all of them when the core has none.

        A manual fold must not hand the group a different recording's file (owner: the main file is
        always the canon's own version); the fallback keeps a group with files from playing nothing.
        An `unsure` file is left out of either set while any other file remains in it (model, *Main
        file*): a same-tag copy nobody confirmed must not displace the file the owner has.
        """

        def sure(files: list[TrackFile]) -> list[TrackFile]:
            """`files` without the unsure ones, unless that leaves nothing."""
            return [f for f in files if not f.unsure] or files

        core = sure([f for m in self.core_members for f in m.files])
        return core or sure([f for m in self.members for f in m.files])

    def pick_main(self, choices: Mapping[str, datetime] | None = None) -> TrackFile | None:
        """The file the group plays: the owner's newest chosen file in it, else the best main candidate.

        `choices` maps a content hash to the time the owner chose it (`MainFileChoice`, model *Main file
        choice*). A chosen file outranks `file_rank`, the core and the unsure flag; it counts only while it is
        in this group, so a choice on a file gone or elsewhere is ignored here. Two chosen files (two groups
        each with a choice, joined later) go to the newer choice, then by `file_rank` (identical bytes).
        None when the group owns no files. Every writer of `is_main` picks through here.
        """
        files = [f for m in self.members for f in m.files]
        if not files:
            return None
        if choices:
            chosen = [f for f in files if f.content_hash in choices]
            if chosen:
                return max(chosen, key=lambda f: (choices[f.content_hash or ""], file_rank(f)))
        return self.select_main_file(self.main_candidates())

    def recompute_main(self, choices: Mapping[str, datetime] | None = None) -> TrackFile | None:
        """Re-mark the file `pick_main` gives as the single `is_main`, clearing every other file of the group.

        Returns the chosen file, or None when the group owns no files. Run after the canon graph changes so
        a merged or re-rooted group never keeps a stale or duplicate main.
        """
        files = [f for m in self.members for f in m.files]
        best = self.pick_main(choices)
        if best is None:
            return None
        for f in files:
            f.is_main = f is best  # identity, not id: files may be unflushed
        return best

    @property
    def ids(self) -> list[int]:
        return [m.id for m in self.members]

    @property
    def main_file(self) -> TrackFile | None:
        return self.main.main_file

    @property
    def date_added(self) -> datetime:
        """When the group first appeared: its earliest member's added date."""
        return min(m.date_added for m in self.members)

    @property
    def rating(self) -> int | None:
        return self._max_rating("rating")

    @property
    def album_rating(self) -> int | None:
        return self._max_rating("album_rating")

    @property
    def loved(self) -> bool:
        return any(m.loved for m in self.members)

    @property
    def album_loved(self) -> bool:
        return any(m.album_loved for m in self.members)

    def _max_rating(self, attr: str) -> int | None:
        """Highest non-zero rating for `attr` across the group, or None if unrated."""
        ratings = [r for m in self.members if (r := getattr(m, attr))]
        return max(ratings) if ratings else None


class TrackAlias(Base):
    __tablename__ = "trackalias"
    __table_args__ = (
        UniqueConstraint("title", "album", "artist"),
        # trigram indexes for matching
        Index(
            "ix_trackalias_title_norm_trgm",
            "title_norm",
            postgresql_using="gin",
            postgresql_ops={"title_norm": "gin_trgm_ops"},
        ),
        Index(
            "ix_trackalias_artist_norm_trgm",
            "artist_norm",
            postgresql_using="gin",
            postgresql_ops={"artist_norm": "gin_trgm_ops"},
            postgresql_where=text("artist_norm <> ''"),
        ),
        Index(
            "ix_trackalias_album_norm_trgm",
            "album_norm",
            postgresql_using="gin",
            postgresql_ops={"album_norm": "gin_trgm_ops"},
            postgresql_where=text("album_norm <> ''"),
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)

    artist: Mapped[str | None]
    title: Mapped[str | None]
    album: Mapped[str | None]

    artist_norm: Mapped[str] = mapped_column(default="")
    title_norm: Mapped[str] = mapped_column(default="")
    album_norm: Mapped[str] = mapped_column(default="")

    track_id: Mapped[int | None] = mapped_column(ForeignKey("track.id"), index=True)
    track: Mapped[Track | None] = relationship(back_populates="aliases")
    match_method: Mapped[BindMethod | None] = mapped_column(sa.Enum(BindMethod, native_enum=False))
    match_confidence: Mapped[float | None]

    scrobbles: Mapped[list[TrackAliasScrobble]] = relationship(
        back_populates="alias", cascade="all, delete-orphan"
    )

    @validates("title", "artist", "album")
    def _populate_norm(self, key: str, value: Any) -> Any:
        setattr(self, f"{key}_norm", normalize_name(value))
        return value

    @property
    def repr(self) -> str:
        return f"[{self.title} / {self.artist or ''} / {self.album or ''}]"


class TrackAliasScrobble(Base):
    __tablename__ = "trackaliasscrobble"

    id: Mapped[int] = mapped_column(primary_key=True)
    alias_id: Mapped[int] = mapped_column(ForeignKey("trackalias.id", ondelete="CASCADE"), index=True)
    alias: Mapped[TrackAlias] = relationship(back_populates="scrobbles")
    date: Mapped[datetime] = mapped_column(sa.DateTime(timezone=True), unique=True)
    platform: Mapped[Source] = mapped_column(sa.Enum(Source, native_enum=False))
    # MusicBrainz ids carried by the scrobble: what the player submitted vs what the service mapped.
    submitted_mbid: Mapped[str | None]
    mapped_mbid: Mapped[str | None]


class TrackPlay(Base):
    """A play event linked directly to a canonical Track (no alias matching required)."""

    __tablename__ = "trackplay"
    __table_args__ = (
        UniqueConstraint("track_id", "played_at"),
        UniqueConstraint(
            "source_scrobble_id",
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    track_id: Mapped[int] = mapped_column(ForeignKey("track.id", ondelete="CASCADE"), index=True)
    track: Mapped[Track] = relationship(back_populates="plays")
    played_at: Mapped[AwareDatetime]
    platform: Mapped[Source] = mapped_column(sa.Enum(Source, native_enum=False))
    source_scrobble_id: Mapped[int | None] = mapped_column(
        ForeignKey("trackaliasscrobble.id", ondelete="SET NULL")
    )


class Playlist(Base):
    """A hub playlist. Its name is only what the owner calls it: several may share one (#93).

    What ties it to anything else is an id or a key: `PlaylistLink` to the player's playlist, `source_key`
    to the source playlist that feeds it.
    """

    __tablename__ = "playlist"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str]  # the player's, once linked: a rename there is taken on the next sync
    name_key: Mapped[str] = mapped_column(index=True)
    # Name key of the source playlist whose tracks come in here (a follow or an import), set by the first
    # take; a rename leaves it alone, so the source goes on feeding the renamed playlist.
    source_key: Mapped[str | None] = mapped_column(unique=True)
    description: Mapped[str | None]
    date_added: Mapped[AwareDatetime | None]
    date_modified: Mapped[AwareDatetime | None]

    tracks: Mapped[list[PlaylistTrack]] = relationship(
        back_populates="playlist", cascade="all, delete-orphan"
    )

    @validates("name")
    def _populate_key(self, key: str, value: str) -> str:
        """Keep `name_key` in step with `name`, through the one helper every lookup uses."""
        self.name_key = playlist_key(value)
        return value

    @property
    def comment(self) -> str:
        """The text a remote's comment field carries: the description alone."""
        return self.description or ""


class PlaylistTrack(Base):
    __tablename__ = "playlisttrack"

    id: Mapped[int] = mapped_column(primary_key=True)
    playlist_id: Mapped[int] = mapped_column(ForeignKey("playlist.id", ondelete="CASCADE"), index=True)
    playlist: Mapped[Playlist] = relationship(back_populates="tracks")
    track_id: Mapped[int] = mapped_column(ForeignKey("track.id", ondelete="CASCADE"), index=True)
    track: Mapped[Track] = relationship(back_populates="playlist_memberships")
    position: Mapped[int] = mapped_column(index=True)


class PlaylistLink(Base):
    """Reconcile state for a canonical Airdrome `Playlist` against one remote.

    One row per (Airdrome playlist, remote) pair, where a *remote* is any peer —
    a read-write backend (Navidrome) or a read-only source (Apple, …). Sources gain
    a base for the first time here. `synced_track_ids` is the snapshot of canonical
    track IDs reconciled on both sides at the last sync — the merge base for the next
    3-way merge. Tracks Airdrome holds but the remote can't represent, and tracks the
    remote holds that Airdrome can't resolve, are deliberately excluded from this
    snapshot so they read as steady-state rather than one-sided deletions.

    `external_id` is the remote-side playlist id — a server id for backends, a
    `SourcePlaylist.source_id` for sources. Nullable to cover the window before a
    backend playlist has been lazily created.
    """

    __tablename__ = "playlistlink"
    __table_args__ = (
        UniqueConstraint("playlist_id", "remote"),
        UniqueConstraint("remote", "external_id"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    playlist_id: Mapped[int] = mapped_column(ForeignKey("playlist.id", ondelete="CASCADE"), index=True)
    remote: Mapped[Source] = mapped_column(sa.Enum(Source, native_enum=False))
    external_id: Mapped[str | None]
    synced_track_ids: Mapped[list[int]] = mapped_column(sa.JSON, nullable=False)
    synced_at: Mapped[datetime] = mapped_column(sa.DateTime(timezone=True), nullable=False)


class PairDecision(Base):
    """A manual same/different decision about two tracks, named by their natural-key text (`key_a < key_b`).

    No DB check on the ordering: Postgres collation is not Python's, so `decisions.pair()` orders the ends.
    """

    __tablename__ = "pairdecision"
    __table_args__ = (UniqueConstraint("key_a", "key_b"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    key_a: Mapped[str]
    key_b: Mapped[str]
    kind: Mapped[DecisionKind] = mapped_column(sa.Enum(DecisionKind, native_enum=False))
    decided_at: Mapped[AwareDatetime]
    origin: Mapped[DecisionOrigin] = mapped_column(sa.Enum(DecisionOrigin, native_enum=False))


class CanonChoice(Base):
    """A manual pick of one track (natural-key text) as the main version of its group."""

    __tablename__ = "canonchoice"

    id: Mapped[int] = mapped_column(primary_key=True)
    key: Mapped[str] = mapped_column(unique=True)
    decided_at: Mapped[AwareDatetime]
    origin: Mapped[DecisionOrigin] = mapped_column(sa.Enum(DecisionOrigin, native_enum=False))


class FilePairDecision(Base):
    """The owner's "these two files are the same recording", named by content hashes (`hash_a < hash_b`).

    Answers an unsure pair kept as one track: the unsure flag clears and stays cleared on a rebuilt DB.
    No FKs: a hash naming no live file is simply dead.
    """

    __tablename__ = "filepairdecision"
    __table_args__ = (UniqueConstraint("hash_a", "hash_b"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    hash_a: Mapped[str]
    hash_b: Mapped[str]
    kind: Mapped[DecisionKind] = mapped_column(sa.Enum(DecisionKind, native_enum=False))
    decided_at: Mapped[AwareDatetime]
    origin: Mapped[DecisionOrigin] = mapped_column(sa.Enum(DecisionOrigin, native_enum=False))


class VersionLabel(Base):
    """The owner's "this file is a different version: <label>", named by the file's content hash.

    The file's track is the one with its tags and this version (`Track.version`). No FK: a label naming no
    live file is simply dead, and it outlives a rebuilt DB through the mirror.
    """

    __tablename__ = "versionlabel"

    id: Mapped[int] = mapped_column(primary_key=True)
    content_hash: Mapped[str] = mapped_column(unique=True)
    label: Mapped[str]
    decided_at: Mapped[AwareDatetime]
    origin: Mapped[DecisionOrigin] = mapped_column(sa.Enum(DecisionOrigin, native_enum=False))


class MainFileChoice(Base):
    """The owner's "this file plays in its group", named by its content hash (model, *Main file choice*).

    Outranks `file_rank`, the core and the unsure flag while the file is in the group; the newest choice in a
    group wins. No FK: a choice naming no live file is simply dead, and it outlives a rebuilt DB through the
    mirror.
    """

    __tablename__ = "mainfilechoice"

    id: Mapped[int] = mapped_column(primary_key=True)
    content_hash: Mapped[str] = mapped_column(unique=True)
    decided_at: Mapped[AwareDatetime]
    origin: Mapped[DecisionOrigin] = mapped_column(sa.Enum(DecisionOrigin, native_enum=False))


class WantedVerdict(Base):
    """The owner's verdict on a track group (named by its canon's key) or on one alias (by its key).

    `key` is key text (`decisions.key_text` of `track_key` / `alias_key`), never a row id, so it outlives a
    rebuilt DB; a key naming no live track or alias is simply dead. No FKs: nothing cascades.
    """

    __tablename__ = "wantedverdict"
    __table_args__ = (UniqueConstraint("kind", "key"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    kind: Mapped[VerdictTarget] = mapped_column(sa.Enum(VerdictTarget, native_enum=False))
    key: Mapped[str]
    verdict: Mapped[Verdict] = mapped_column(sa.Enum(Verdict, native_enum=False))
    note: Mapped[str | None]
    decided_at: Mapped[AwareDatetime]
    origin: Mapped[DecisionOrigin] = mapped_column(sa.Enum(DecisionOrigin, native_enum=False))


class AliasReject(Base):
    """The owner's "this alias is not a song of my library", named by the alias's key text.

    The alias stays unbound for good: matching skips any alias whose key has a row here.
    """

    __tablename__ = "aliasreject"

    id: Mapped[int] = mapped_column(primary_key=True)
    key: Mapped[str] = mapped_column(unique=True)
    decided_at: Mapped[AwareDatetime]
    origin: Mapped[DecisionOrigin] = mapped_column(sa.Enum(DecisionOrigin, native_enum=False))


class AliasBind(Base):
    """The owner's "this alias is this track": the alias's key text and the bound canon's track key text.

    Matching applies it ahead of the ladder (`do_match_aliases`). No FKs, no row ids: it outlives a rebuilt
    DB through the mirror; a track key naming no live track is dead (ignored, kept). An alias key holds a
    bind or an `AliasReject`, never both.
    """

    __tablename__ = "aliasbind"

    id: Mapped[int] = mapped_column(primary_key=True)
    key: Mapped[str] = mapped_column(unique=True)
    track_key: Mapped[str]
    decided_at: Mapped[AwareDatetime]
    origin: Mapped[DecisionOrigin] = mapped_column(sa.Enum(DecisionOrigin, native_enum=False))


class FollowedPlaylist(Base):
    """The owner's "take this source playlist on every sync, in this mode", named by service + name key.

    `service` is `Source.service` (`apple` covers both Apple exports). No FK to `Playlist` or
    `SourcePlaylist`: a follow outlives a rebuilt DB through the decisions mirror.
    """

    __tablename__ = "followedplaylist"
    __table_args__ = (UniqueConstraint("service", "name_key"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    service: Mapped[str]
    name_key: Mapped[str]
    name: Mapped[str]
    """The name as the owner picked it, for display."""
    mode: Mapped[FollowMode] = mapped_column(sa.Enum(FollowMode, native_enum=False))
    decided_at: Mapped[AwareDatetime]
    origin: Mapped[DecisionOrigin] = mapped_column(sa.Enum(DecisionOrigin, native_enum=False))


class PlaylistSeen(Base):
    """Every track a source playlist (service + name key) ever listed, as the source's own track ids.

    The "never had before" of new-only (docs/model.md). `track_ids` holds `[provider, native id]` pairs
    (`playlists.take.native_id`), sorted; it only grows. Not `Track.id`s: a rebuilt DB renumbers those, and
    this set is mirrored to the decisions file so a recreate brings back nothing the owner removed.
    """

    __tablename__ = "playlistseen"
    __table_args__ = (UniqueConstraint("service", "name_key"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    service: Mapped[str]
    name_key: Mapped[str]
    track_ids: Mapped[list[list[str]]] = mapped_column(sa.JSON, nullable=False, default=list)


class ScanCache(Base):
    """Per-path memo of expensive file analysis, valid while (size, mtime) are unchanged."""

    __tablename__ = "scancache"

    id: Mapped[int] = mapped_column(primary_key=True)
    path: Mapped[str] = mapped_column(unique=True)
    size: Mapped[int] = mapped_column(sa.BigInteger)
    mtime: Mapped[float]
    content_hash: Mapped[str | None]
    fingerprint: Mapped[list[int] | None] = mapped_column(ARRAY(sa.Integer))
    fp_duration: Mapped[float | None]
    recording_mbid: Mapped[str | None]


engine = create_engine(str(settings.db_dsn), echo=settings.db_echo)
