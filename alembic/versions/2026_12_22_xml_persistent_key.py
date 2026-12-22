"""iTunes XML tracks are keyed by their Persistent ID

The import has keyed them so since #42; the rows stored before it still hold the `Track ID`, so the next
import would find none of them and store every song again (#105). Here each such row gets its persistent id
(`extra.persistent_id`) as its key.

Where an import already did that, a song has two rows: the old one and one keyed by the persistent id. The
second holds what the import would have written over the first had it found it, so it stays
and takes the first one's playlist links and track. A song renamed between the exports may have landed on a
second track: that track loses this source and nothing else, as a re-import never moves a song's track.

A row with no persistent id keeps its key: the import never looks for it. What this does not understand stops
it with nothing changed (`_REFUSALS`).

Revision ID: c8d2f05b7a14
Revises: e4a7c2d91b36
Create Date: 2026-12-22 16:30:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op


# revision identifiers, used by Alembic.
revision: str = "c8d2f05b7a14"
down_revision: str | Sequence[str] | None = "e4a7c2d91b36"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


# Every row still keyed by its `Track ID`; an empty persistent id is none, as for the import.
_OLD = (
    "SELECT id, source_id, track_id, extra->>'persistent_id' AS pid, extra->>'apple_track_id' AS number "
    "FROM source_track WHERE provider = 'APPLE_XML' "
    "AND extra->>'persistent_id' <> '' AND source_id <> extra->>'persistent_id'"
)
# The old rows whose song also has a row keyed by the persistent id.
_PAIRS = (
    f"SELECT old.id AS old_id, old.track_id AS old_track, new.id AS new_id "
    f"FROM ({_OLD}) old JOIN source_track new ON new.provider = 'APPLE_XML' AND new.source_id = old.pid"
)

_REFUSALS = {
    "keyed by neither their Track ID nor their Persistent ID": (
        f"SELECT id FROM ({_OLD}) old WHERE source_id IS DISTINCT FROM number ORDER BY id"
    ),
    # Nothing says which of them is the current one.
    "sharing one Persistent ID under two Track IDs": (
        f"SELECT id FROM (SELECT id, count(*) OVER (PARTITION BY pid) AS n FROM ({_OLD}) old) o "
        "WHERE n > 1 ORDER BY id"
    ),
    # The old row would be deleted in favour of a row that may not be its song.
    "due a Persistent ID that a row without that id holds as its key": (
        f"SELECT p.old_id FROM ({_PAIRS}) p JOIN source_track new ON new.id = p.new_id "
        "WHERE new.extra->>'persistent_id' IS DISTINCT FROM new.source_id ORDER BY p.old_id"
    ),
}


def upgrade() -> None:
    """Merge the songs stored twice, then key every row left by its persistent id."""
    conn = op.get_bind()
    for what, query in _REFUSALS.items():
        if ids := conn.scalars(sa.text(query)).all():
            raise RuntimeError(
                f"{len(ids)} iTunes XML source tracks are {what} "
                f"(source_track ids {', '.join(map(str, ids[:10]))}{', …' if len(ids) > 10 else ''}): "
                "resolve them by hand, then migrate again; nothing was changed"
            )
    # The links move before the old rows go: deleting a source track cascades to its links.
    op.execute(
        f"UPDATE source_playlist_track m SET track_id = p.new_id FROM ({_PAIRS}) p WHERE m.track_id = p.old_id"
    )
    op.execute(
        f"UPDATE source_track st SET track_id = p.old_track FROM ({_PAIRS}) p "
        "WHERE st.id = p.new_id AND p.old_track IS NOT NULL"
    )
    op.execute(f"DELETE FROM source_track st USING ({_PAIRS}) p WHERE st.id = p.old_id")
    op.execute(f"UPDATE source_track st SET source_id = old.pid FROM ({_OLD}) old WHERE st.id = old.id")


def downgrade() -> None:
    """Nothing to undo: the code before this revision looks these rows up by persistent id too."""
