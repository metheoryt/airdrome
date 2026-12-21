"""Provider-agnostic source models.

A `SourceTrack`/`SourcePlaylist` is a track/playlist as seen by a single source export
(Apple iTunes XML, Apple Media Services, …). Common, queried fields live in real columns;
everything provider-specific is preserved verbatim in the `extra` JSONB blob. Each row carries
a `provider` marker (a `Source` value) and a `source_id` (the source's native identifier,
stringified), and is later unified into the canonical `Track`/`Playlist`.

Adding a new source is "a `Source` value + a field-mapping table", not a new table.
"""

from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

import sqlalchemy as sa
from sqlalchemy import ForeignKey, Index, UniqueConstraint, select
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, Session, mapped_column, relationship

from airdrome.enums import Source
from airdrome.models import AwareDatetime, AwareDatetimeDefNow, Base, Track

from .apple.models.mixins import AppleFSDiscoverable


def _json_safe(value: Any) -> Any:
    """Coerce a raw export value into something JSON/JSONB can store."""
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, bytes):
        return value.hex()
    return value


class SourceTrack(Base, AppleFSDiscoverable):
    __tablename__ = "source_track"
    __table_args__ = (UniqueConstraint("provider", "source_id"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    provider: Mapped[Source] = mapped_column(sa.Enum(Source, native_enum=False))
    source_id: Mapped[str]
    """The source's native id, stable across exports and stringified: the iTunes XML's Persistent ID, the
    Media Services track identifier, the Spotify URI."""

    track_id: Mapped[int | None] = mapped_column(ForeignKey("track.id", ondelete="CASCADE"), index=True)
    track: Mapped[Track | None] = relationship(back_populates="source_tracks")
    playlist_memberships: Mapped[list[SourcePlaylistTrack]] = relationship(back_populates="track")

    # structured fields consumed downstream (matching, FS-path mixin, unify defaults)
    title: Mapped[str]
    artist: Mapped[str | None]
    album: Mapped[str | None]
    album_artist: Mapped[str | None]
    compilation: Mapped[bool | None]
    track_number: Mapped[int | None]
    disc_number: Mapped[int | None]
    year: Mapped[int | None]
    duration_ms: Mapped[int | None]
    date_added: Mapped[AwareDatetime | None]
    date_modified: Mapped[AwareDatetime | None]
    loved: Mapped[bool] = mapped_column(default=False)
    album_loved: Mapped[bool] = mapped_column(default=False)
    rating: Mapped[int | None]
    rating_computed: Mapped[bool] = mapped_column(default=False)
    album_rating: Mapped[int | None]
    album_rating_computed: Mapped[bool] = mapped_column(default=False)

    # provider-specific long tail (bpm, sort_*, kind, location, apple_music,
    # audio_file_extension, purchase ids, …) — preserved verbatim
    extra: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)

    @classmethod
    def _structured_keys(cls) -> set[str]:
        exclude = {"id", "track_id", "provider", "source_id", "extra"}
        return {c.key for c in cls.__table__.columns} - exclude

    @classmethod
    def from_raw(
        cls,
        provider: Source,
        source_id: Any,
        data: dict,
        *,
        alias_map: dict[str, str],
    ) -> SourceTrack:
        """Build from a raw export dict: rename keys via `alias_map`, split into structured
        columns vs. the `extra` blob. `source_id` is the source's native identifier."""
        structured, extra = cls.split_raw(data, alias_map=alias_map)
        return cls(provider=provider, source_id=str(source_id), extra=extra, **structured)

    @classmethod
    def split_raw(cls, data: dict, *, alias_map: dict[str, str]) -> tuple[dict, dict]:
        """A raw export dict as `(structured columns, extra blob)`, keys renamed via `alias_map`."""
        mapped = {alias_map.get(k, k): v for k, v in data.items()}
        skeys = cls._structured_keys()
        structured = {k: v for k, v in mapped.items() if k in skeys}
        extra = {k: _json_safe(v) for k, v in mapped.items() if k not in skeys}
        return structured, extra


class SourcePlaylist(Base):
    """One export's copy of a playlist, kept whole: exports that say different things are different rows.

    `(provider, source_id)` names the playlist, not the row. Written only by `store_copy`; readers take
    `current_copies` (docs/model.md *Source playlist*).
    """

    __tablename__ = "source_playlist"
    __table_args__ = (Index(None, "provider", "source_id"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    provider: Mapped[Source] = mapped_column(sa.Enum(Source, native_enum=False))
    source_id: Mapped[str]

    name: Mapped[str]
    description: Mapped[str | None]
    date_added: Mapped[AwareDatetime | None]
    date_modified: Mapped[AwareDatetime | None]
    """The copy's date: the playlist's own, else its export's; None when neither is known."""
    imported_at: Mapped[AwareDatetimeDefNow]
    """When an import last brought this copy: orders the copies their dates cannot."""
    # kept structured: the unify gather filters folders out in SQL.
    # master/music (iTunes' internal Library/Music containers) are skipped at import instead.
    folder: Mapped[bool] = mapped_column(default=False)

    extra: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)

    members: Mapped[list[SourcePlaylistTrack]] = relationship(
        back_populates="playlist", cascade="all, delete-orphan"
    )


class SourcePlaylistTrack(Base):
    __tablename__ = "source_playlist_track"

    id: Mapped[int] = mapped_column(primary_key=True)

    playlist_id: Mapped[int] = mapped_column(ForeignKey("source_playlist.id", ondelete="CASCADE"), index=True)
    playlist: Mapped[SourcePlaylist] = relationship(back_populates="members")

    track_id: Mapped[int] = mapped_column(ForeignKey("source_track.id", ondelete="CASCADE"), index=True)
    track: Mapped[SourceTrack] = relationship(back_populates="playlist_memberships")

    position: Mapped[int] = mapped_column(index=True)


def current_copies(rows: Iterable[SourcePlaylist]) -> list[SourcePlaylist]:
    """The current copy of each playlist among `rows` (which hold every copy of theirs), first imported first.

    The latest dated copy; an undated one only when none is dated. Between equal dates (Spotify dates a
    playlist to the day), or with no date at all (Liked Songs), the last imported.
    """
    copies: dict[tuple[Source, str], list[SourcePlaylist]] = {}
    for row in rows:
        copies.setdefault((row.provider, row.source_id), []).append(row)

    def rank(row: SourcePlaylist) -> tuple[bool, float, datetime, int]:
        """The higher, the more current."""
        dated = row.date_modified
        return (dated is not None, dated.timestamp() if dated else 0, row.imported_at, row.id)

    # By each playlist's first copy, so a tie between two playlists does not flip when copies are added.
    first_imported = sorted(copies.values(), key=lambda group: min(row.id for row in group))
    return [max(group, key=rank) for group in first_imported]


def store_copy(s: Session, copy: SourcePlaylist, tracks: list[SourceTrack], result: PlaylistImport) -> None:
    """Store one export's `copy` of a playlist with `tracks` in order, each once; count it on `result`.

    Copies are evidence: a stored one's members are never touched. An export that says exactly what a stored
    copy says (date, name, description, members) is that copy, and only its `imported_at` moves. `copy` is a
    new row, not yet in the session.
    """
    members = list({st.id: st for st in tracks}.values())  # a repeat keeps its first place
    copies = list(
        s.scalars(select(SourcePlaylist).filter_by(provider=copy.provider, source_id=copy.source_id))
    )
    stored = next((row for row in copies if _says_the_same(s, row, copy, [st.id for st in members])), None)
    if stored is not None:
        copy = stored
    else:
        copy.members = [SourcePlaylistTrack(track=st, position=i) for i, st in enumerate(members, start=1)]
        s.add(copy)
        if copies:
            result.copies += 1
        else:
            result.created += 1
        copies.append(copy)
    # Python's clock, not the database's: `now()` stands still inside one import's transaction.
    copy.imported_at = datetime.now(UTC)
    s.flush()
    if current_copies(copies) != [copy]:
        result.older.append(copy.name)


def _says_the_same(s: Session, stored: SourcePlaylist, copy: SourcePlaylist, track_ids: list[int]) -> bool:
    """Whether the `stored` copy has `copy`'s date, name and description and lists exactly `track_ids`."""
    if (stored.date_modified, stored.name, stored.description) != (
        copy.date_modified,
        copy.name,
        copy.description,
    ):
        return False
    listed = select(SourcePlaylistTrack.track_id).filter_by(playlist_id=stored.id)
    return list(s.scalars(listed.order_by(SourcePlaylistTrack.position))) == track_ids


@dataclass
class PlaylistImport:
    """What one export's playlist import did."""

    created: int = 0
    """Playlists stored for the first time."""
    copies: int = 0
    """Further copies of playlists already stored."""
    older: list[str] = field(default_factory=list)
    """Names of the playlists whose current copy is another export's, not this one's."""

    def summary(self) -> str:
        """The import summary's detail: new playlists, further copies, and how many are not current."""
        line = f"[green]{self.created}[/green] new"
        if self.copies:
            line += f", {self.copies} with another copy"
        if self.older:
            line += f" ({len(self.older)} not the current copy)"
        return line
