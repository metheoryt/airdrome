"""playlists are the player's copy

A `playlist` row becomes airdrome's copy of one player playlist, known by the player's id (#96); the hub and
its merge bases (`playlistlink`) go.

Each copy is set to what the player held at the last sync: the link's `synced_track_ids`. So the first sync
after this finds nothing to change unless the player changed since. What only the hub held goes: playlists
the player never had, and entries it had no song for. Their source playlists still list them where they came
from one (`source_playlist`); keep a dump if the rest matters.

Revision ID: e4a7c2d91b36
Revises: b3c1f7a95e20
Create Date: 2026-12-22 13:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op


# revision identifiers, used by Alembic.
revision: str = "e4a7c2d91b36"
down_revision: str | Sequence[str] | None = "b3c1f7a95e20"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema, then make each playlist the player's list as last synced."""
    op.add_column("playlist", sa.Column("player_id", sa.String(), nullable=True))
    op.execute(
        "UPDATE playlist p SET player_id = l.external_id FROM playlistlink l "
        "WHERE l.playlist_id = p.id AND l.remote = 'NAVIDROME'"
    )
    op.execute("DELETE FROM playlist WHERE player_id IS NULL")  # its entries cascade
    op.execute("DELETE FROM playlisttrack")
    # The base is JSON with no foreign key: an id whose track is gone is skipped, one that became a twin
    # since is stored as its canon.
    op.execute(
        "INSERT INTO playlisttrack (playlist_id, track_id, position) "
        "SELECT l.playlist_id, coalesce(t.canon_id, t.id), e.position "
        "FROM playlistlink l "
        "JOIN playlist p ON p.id = l.playlist_id "
        "CROSS JOIN LATERAL json_array_elements_text(l.synced_track_ids) WITH ORDINALITY AS e(track_id, position) "
        "JOIN track t ON t.id = e.track_id::integer "
        "WHERE l.remote = 'NAVIDROME'"
    )
    op.alter_column("playlist", "player_id", nullable=False)
    op.create_unique_constraint("playlist_player_id_key", "playlist", ["player_id"])
    op.drop_index("ix_playlist_name_key", table_name="playlist")
    op.drop_column("playlist", "name_key")
    op.drop_column("playlist", "date_added")
    op.drop_column("playlist", "date_modified")
    op.drop_table("playlistlink")


def downgrade() -> None:
    """Downgrade schema: every copy is a hub playlist again, linked, with its own list as the merge base.

    What the upgrade dropped does not come back; that is in the dump taken before it.
    """
    op.create_table(
        "playlistlink",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("playlist_id", sa.Integer(), nullable=False),
        sa.Column(
            "remote",
            sa.Enum(
                "APPLE_XML",
                "APPLE_MS",
                "SPOTIFY",
                "LASTFM",
                "LISTENBRAINZ",
                "NAVIDROME",
                name="source",
                native_enum=False,
            ),
            nullable=False,
        ),
        sa.Column("external_id", sa.String(), nullable=True),
        sa.Column("synced_track_ids", sa.JSON(), nullable=False),
        sa.Column("synced_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["playlist_id"], ["playlist.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("playlist_id", "remote"),
        sa.UniqueConstraint("remote", "external_id"),
    )
    op.create_index("ix_playlistlink_playlist_id", "playlistlink", ["playlist_id"], unique=False)
    op.execute(
        "INSERT INTO playlistlink (playlist_id, remote, external_id, synced_track_ids, synced_at) "
        "SELECT p.id, 'NAVIDROME', p.player_id, "
        "coalesce((SELECT json_agg(t.track_id ORDER BY t.position) FROM playlisttrack t "
        "WHERE t.playlist_id = p.id), '[]'::json), now() FROM playlist p"
    )
    op.add_column("playlist", sa.Column("date_modified", sa.DateTime(timezone=True), nullable=True))
    op.add_column("playlist", sa.Column("date_added", sa.DateTime(timezone=True), nullable=True))
    op.add_column("playlist", sa.Column("name_key", sa.String(), nullable=True))
    # In Python: SQL's lower() is not the casefold() the code compares with.
    conn = op.get_bind()
    for pid, name in conn.execute(sa.text("SELECT id, name FROM playlist")).all():
        conn.execute(
            sa.text("UPDATE playlist SET name_key = :key WHERE id = :id"),
            {"key": name.strip().casefold(), "id": pid},
        )
    op.alter_column("playlist", "name_key", nullable=False)
    op.create_index("ix_playlist_name_key", "playlist", ["name_key"], unique=False)
    op.drop_constraint("playlist_player_id_key", "playlist", type_="unique")
    op.drop_column("playlist", "player_id")
