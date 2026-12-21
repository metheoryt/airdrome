"""playlist mirrors

A follow becomes a mirror (#95): one rule with the player's id of the playlist it keeps. 'New only' goes,
and with it the seen sets and `playlist.source_key`.

Every follow becomes a mirror with no player playlist yet, whatever its mode was: its first run makes a
playlist of its own, and the one the follow fed stays, as an ordinary playlist of the owner's. No playlist,
track or link changes here.

Revision ID: b3c1f7a95e20
Revises: d79fbe016767
Create Date: 2026-12-22 03:10:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op


# revision identifiers, used by Alembic.
revision: str = "b3c1f7a95e20"
down_revision: str | Sequence[str] | None = "d79fbe016767"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _rename(old: str, new: str) -> None:
    """Rename the table with the names Postgres derived from its name."""
    op.rename_table(old, new)
    op.execute(f"ALTER INDEX {old}_pkey RENAME TO {new}_pkey")
    op.execute(f"ALTER INDEX {old}_service_name_key_key RENAME TO {new}_service_name_key_key")
    op.execute(f"ALTER SEQUENCE {old}_id_seq RENAME TO {new}_id_seq")


def upgrade() -> None:
    """Upgrade schema."""
    _rename("followedplaylist", "playlistmirror")
    op.drop_column("playlistmirror", "mode")
    op.add_column("playlistmirror", sa.Column("player_id", sa.String(), nullable=True))
    op.create_unique_constraint("playlistmirror_player_id_key", "playlistmirror", ["player_id"])
    op.drop_constraint("playlist_source_key_key", "playlist", type_="unique")
    op.drop_column("playlist", "source_key")
    op.drop_table("playlistseen")


def downgrade() -> None:
    """Downgrade schema, with no follow left.

    A follow found its playlist by name: as a mirror it would overwrite the owner's playlist of that name,
    and as 'new only', with the seen sets gone, bring back every track the owner removed. Follow again by
    hand, or restore the dump taken before the upgrade.
    """
    op.create_table(
        "playlistseen",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("service", sa.String(), nullable=False),
        sa.Column("name_key", sa.String(), nullable=False),
        sa.Column("track_ids", sa.JSON(), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("service", "name_key"),
    )
    op.add_column("playlist", sa.Column("source_key", sa.String(), nullable=True))
    op.create_unique_constraint("playlist_source_key_key", "playlist", ["source_key"])
    op.execute("DELETE FROM playlistmirror")
    op.drop_constraint("playlistmirror_player_id_key", "playlistmirror", type_="unique")
    op.drop_column("playlistmirror", "player_id")
    op.add_column("playlistmirror", sa.Column("mode", sa.String(length=8), nullable=False))
    _rename("playlistmirror", "followedplaylist")
