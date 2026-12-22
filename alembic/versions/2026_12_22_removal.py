"""The owner's removals

`removal` holds the tracks the owner took out of the library, by key (#126); `trackfile.removed` is computed
from it and starts false on every file. A downgrade forgets the removals, so it refuses while there is one:
the files in the quarantine would be left there with nothing saying why.

Revision ID: a3f61c0d9e52
Revises: c8d2f05b7a14
Create Date: 2026-12-22 23:40:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op


# revision identifiers, used by Alembic.
revision: str = "a3f61c0d9e52"
down_revision: str | Sequence[str] | None = "c8d2f05b7a14"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Add the empty table and the flag."""
    op.create_table(
        "removal",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("key", sa.String(), nullable=False),
        sa.Column("decided_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "origin",
            sa.Enum("MCP", "CLI", "IMPORT", "MIGRATED", "PLAYER", name="decisionorigin", native_enum=False),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("key"),
    )
    op.add_column("trackfile", sa.Column("removed", sa.Boolean(), server_default=sa.false(), nullable=False))


def downgrade() -> None:
    """Drop both, unless a removal would be forgotten."""
    if op.get_bind().scalar(sa.text("select count(*) from removal")):
        raise RuntimeError("there are removed tracks: `airdrome trash undo` them first")
    op.drop_column("trackfile", "removed")
    op.drop_table("removal")
