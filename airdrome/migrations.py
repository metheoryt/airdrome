from pathlib import Path
from typing import Literal

from alembic.config import Config
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
from alembic.util.exc import CommandError
from sqlalchemy import create_engine

from airdrome.conf import settings
from alembic import command


_REPO_ROOT = Path(__file__).resolve().parent.parent
_SCRIPT_LOCATION = _REPO_ROOT / "alembic"


def build_config(url: str | None = None) -> Config:
    """An alembic config on the repo's revisions, pointed at `url` (default: DB_DSN)."""
    cfg = Config()
    cfg.set_main_option("script_location", str(_SCRIPT_LOCATION))
    cfg.set_main_option("sqlalchemy.url", url or str(settings.db_dsn))
    return cfg


# Since #84 the schema only moves forward through revisions, so an unknown stamp has two causes: a
# newer airdrome migrated this DB (update the code), or the DB predates the 2026-12-01 squash, the one
# case still answered by recreating it.
RECREATE_HINT = (
    "the DB is stamped with a schema revision this airdrome does not know: if a newer airdrome migrated "
    "it, update airdrome; if it predates the 2026-12-01 squash, recreate it (see *Recreating the "
    'database* in README) — first keep a pg_dump of this DB and, if the mirror has no "version", '
    "convert its dedup groups with scripts/migrate_dedup_groups.py"
)


class UnknownRevisionError(RuntimeError):
    """The DB is stamped with an alembic revision the scripts don't know; no upgrade can reach head."""


def upgrade_to_head(url: str | None = None) -> None:
    """Apply pending migrations; raise `UnknownRevisionError` instead of alembic's traceback when none can."""
    # Asked first rather than catching alembic's CommandError: that error class also covers a broken
    # script directory, and only `schema_state` tells an unknown stamp from any other failure.
    state = schema_state(url)
    if state == "unknown":
        raise UnknownRevisionError(RECREATE_HINT)
    if state == "behind":
        command.upgrade(build_config(url), "head")


SchemaState = Literal["head", "behind", "unknown"]


def schema_state(url: str | None = None) -> SchemaState:
    """Where the DB's alembic revision stands against the script directory, without migrating.

    `behind` can be fixed by `alembic upgrade head` (including a DB with no revision at all);
    `unknown` is a revision the scripts don't know — one a newer airdrome applied, or one stamped before
    the 2026-12-01 squash — which no upgrade from here can reach.
    """
    engine = create_engine(url or str(settings.db_dsn))
    try:
        with engine.connect() as conn:
            current = MigrationContext.configure(conn).get_current_revision()
    finally:
        engine.dispose()
    script = ScriptDirectory.from_config(build_config(url))
    if current == script.get_current_head():
        return "head"
    if current is None:
        return "behind"
    try:
        known = script.get_revision(current) is not None
    except CommandError:  # alembic raises (ResolutionError) rather than returning None
        known = False
    return "behind" if known else "unknown"


def is_at_head() -> bool:
    """True when the live DB's alembic revision equals the script directory's head."""
    return schema_state() == "head"
