"""playlists are not their names

Several playlists may share a name (#93), so `playlist.name_key` is no longer unique. What found a source
playlist's hub playlist by that name now reads `playlist.source_key`; it is filled here for every playlist
named like a source playlist taken before (a seen set) or followed, which until now was the same thing.

Revision ID: 6f4fe1415f61
Revises: 24aa65ea14fc
Create Date: 2026-12-22 01:53:20.516741

"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op


# revision identifiers, used by Alembic.
revision: str = "6f4fe1415f61"
down_revision: str | Sequence[str] | None = "24aa65ea14fc"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema, then tie each playlist to the source playlist that feeds it."""
    op.add_column("playlist", sa.Column("source_key", sa.String(), nullable=True))
    op.drop_constraint("playlist_name_key_key", "playlist", type_="unique")
    op.create_index("ix_playlist_name_key", "playlist", ["name_key"], unique=False)
    op.create_unique_constraint("playlist_source_key_key", "playlist", ["source_key"])
    op.execute(
        "UPDATE playlist SET source_key = name_key WHERE name_key IN "
        "(SELECT name_key FROM playlistseen UNION SELECT name_key FROM followedplaylist)"
    )


def downgrade() -> None:
    """Downgrade schema; fails, changing nothing, once two playlists share a name."""
    op.drop_constraint("playlist_source_key_key", "playlist", type_="unique")
    op.drop_index("ix_playlist_name_key", table_name="playlist")
    op.create_unique_constraint("playlist_name_key_key", "playlist", ["name_key"])
    op.drop_column("playlist", "source_key")
