"""The decisions file (`decisions.json`): read for import, written only by the one-off conversion scripts.

Until #84 this file was the durable copy of the owner's decisions, rewritten after every commit that
touched one and read back into empty tables, because the database was recreated on every schema change.
The database is now migrated and backed up (with a checked restore), so airdrome neither writes the file
nor restores from it on its own: a file nobody writes goes stale, and seeding empty tables from it would
bring old decisions back. What stays is reading one on the owner's command (`airdrome dedup-import`) and
writing a converted file for the scripts that carry an old install over (`scripts/*.py`).
The file was called `duplicates.json` while it held only dedup decisions; that name is still read.
"""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path


# The file's name before it held every decision; read when the new file is absent, never written.
LEGACY_NAME = "duplicates.json"


def readable_mirror(path: Path) -> Path:
    """The file to read: `path`, or the old `duplicates.json` beside it when only that exists."""
    legacy = path.with_name(LEGACY_NAME)
    if not path.exists() and path.name != LEGACY_NAME and legacy.exists():
        return legacy
    return path


def is_live_mirror(path: Path, live: Path) -> bool:
    """True when `path` is the library's decisions file `live` or the old-named file read in its place."""
    return path.resolve() in {live.resolve(), live.with_name(LEGACY_NAME).resolve()}


def write_mirror(data: dict[str, object], path: Path) -> None:
    """Replace `path` with `data`, atomically.

    The temp file goes in the *target* directory on purpose: `os.replace` is only
    atomic within one filesystem, and the system temp dir is usually another one.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".decisions-", suffix=".json")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False, indent=2, sort_keys=True)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
