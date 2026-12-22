"""The files with no recording id, for the owner to tag in MusicBrainz Picard (docs/model.md *File*).

Read-only. A file is listed by the copy the owner tags (`TrackFile.tag_path`, the source while it
exists), grouped by that copy's folder — Picard works an album at a time — most played folders first.
"""

import shlex
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from airdrome.models import Track, TrackFile, TrackPlay


@dataclass
class UntaggedFolder:
    """One folder of files to tag: their paths, and the plays of the groups they belong to."""

    folder: Path
    files: list[Path] = field(default_factory=list)
    plays: int = 0


def untagged_folders(s: Session) -> list[UntaggedFolder]:
    """Every file with no recording id, by folder of its tagged copy, most played folders first.

    A folder's plays are those of the dedup groups its files belong to, each group once: the group's
    main file is the one Navidrome plays, whichever member the plays are on. An unbound file has none.
    An AcoustID id counts as an id (it is one, found by the audio).
    """
    root = func.coalesce(Track.canon_id, Track.id)
    plays = dict(
        s.execute(
            select(root, func.count(TrackPlay.id))
            .join(TrackPlay, TrackPlay.track_id == Track.id)
            .group_by(root)
        ).all()
    )
    rows = s.execute(
        select(TrackFile, root)
        .outerjoin(Track, Track.id == TrackFile.track_id)
        .where(TrackFile.recording_mbid.is_(None), ~TrackFile.removed)
    ).all()
    folders: dict[Path, UntaggedFolder] = {}
    roots: dict[Path, set[int]] = defaultdict(set)
    for tf, group in rows:
        path = tf.tag_path
        entry = folders.setdefault(path.parent, UntaggedFolder(path.parent))
        entry.files.append(path)
        if group is not None:
            roots[path.parent].add(group)
    for folder, entry in folders.items():
        entry.files.sort()
        entry.plays = sum(plays.get(g, 0) for g in roots[folder])
    return sorted(folders.values(), key=lambda f: (-f.plays, str(f.folder)))


@dataclass
class UntaggedArtist:
    """One artist with files to tag: how many, and the plays of the groups they belong to."""

    artist: str
    untagged: int = 0
    plays: int = 0


def untagged_artists(s: Session) -> list[UntaggedArtist]:
    """Artists (album artist, else artist) with files that have no recording id, most played first.

    The order `tag plan` proposes the next artist in (#66): the same plays as `untagged_folders`, each
    group counted once per artist.
    """
    root = func.coalesce(Track.canon_id, Track.id)
    plays = dict(
        s.execute(
            select(root, func.count(TrackPlay.id))
            .join(TrackPlay, TrackPlay.track_id == Track.id)
            .group_by(root)
        ).all()
    )
    rows = s.execute(
        select(TrackFile.album_artist, TrackFile.artist, root)
        .outerjoin(Track, Track.id == TrackFile.track_id)
        .where(TrackFile.recording_mbid.is_(None), ~TrackFile.removed)
    ).all()
    artists: dict[str, UntaggedArtist] = {}
    roots: dict[str, set[int]] = defaultdict(set)
    for album_artist, artist, group in rows:
        name = (album_artist or artist or "").strip()
        if not name:
            continue
        entry = artists.setdefault(name.casefold(), UntaggedArtist(name))
        entry.untagged += 1
        if group is not None:
            roots[name.casefold()].add(group)
    for key, entry in artists.items():
        entry.plays = sum(plays.get(g, 0) for g in roots[key])
    return sorted(artists.values(), key=lambda a: (-a.plays, a.artist.casefold()))


def picard_commands(folders: list[UntaggedFolder]) -> str:
    """A command file for `picard -e FROM_FILE <file>`: one quoted `LOAD <path>` per file, in list order.

    Picard has no playlist loader; its command file is parsed with `shlex`, so every path is quoted.
    """
    return "".join(f"LOAD {shlex.quote(str(p))}\n" for f in folders for p in f.files)


def path_list(folders: list[UntaggedFolder]) -> str:
    """One path per line, in list order (for `xargs -d '\\n' picard` or any other tool)."""
    return "".join(f"{p}\n" for f in folders for p in f.files)
