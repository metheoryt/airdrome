"""source playlist copies

A `source_playlist` row becomes one export's copy of a playlist (#94): several rows may share
`(provider, source_id)`, and `imported_at` orders the copies their dates cannot. No row is moved or
deleted: every stored playlist becomes its own first copy.

Revision ID: d79fbe016767
Revises: 6f4fe1415f61
Create Date: 2026-12-22 01:51:17.017235

"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op


# revision identifiers, used by Alembic.
revision: str = "d79fbe016767"
down_revision: str | Sequence[str] | None = "6f4fe1415f61"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    # When the stored rows were imported is not known; the migration's own time stands in. Each is its
    # playlist's only copy, so no order depends on it, and every later import comes after it.
    op.add_column(
        "source_playlist",
        sa.Column("imported_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )
    op.alter_column("source_playlist", "imported_at", server_default=None)
    op.drop_constraint("source_playlist_provider_source_id_key", "source_playlist", type_="unique")
    op.create_index(
        op.f("ix_source_playlist_provider"), "source_playlist", ["provider", "source_id"], unique=False
    )


def downgrade() -> None:
    """Downgrade schema.

    Fails, changing nothing, while a playlist has several copies: which to delete is not a migration's call.
    """
    op.drop_index(op.f("ix_source_playlist_provider"), table_name="source_playlist")
    op.create_unique_constraint(
        "source_playlist_provider_source_id_key", "source_playlist", ["provider", "source_id"]
    )
    op.drop_column("source_playlist", "imported_at")
