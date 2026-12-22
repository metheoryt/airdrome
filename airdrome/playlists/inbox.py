"""The inbox playlist "🛫 Trash": the owner drops a song in it, and airdrome takes it out of the library.

docs/model.md *Mark*, *Removal*. One pass, in this order, so that a crash or a failing player loses neither a
mark nor a file and the next pass finishes the work:

1. read the playlist and find each song's group;
2. record the removals and commit;
3. take exactly those entries out of the playlist, by position after a fresh read (`take_out`);
4. move the files into the quarantine (`removal.settle`), also what an earlier pass left.

The files move last: the player may drop a playlist entry whose file is gone from its listing, and an entry
nobody could clear would remove the track again after an undo.
"""

from dataclasses import dataclass, field

from rich.markup import escape
from sqlalchemy import select
from sqlalchemy.orm import Session

from airdrome.enums import DecisionOrigin
from airdrome.library import MAIN_SUBDIR, QUARANTINE_SUBDIR
from airdrome.library.removal import Settled, lock, remove, settle, unsettled
from airdrome.models import Track, TrackFile, TrackGroup, playlist_key
from airdrome.subsonic.adapter import SubsonicAdapter

from .adapter import ExternalPlaylist
from .build import create_kept
from .copy import keep


TRASH = "🛫 Trash"


@dataclass
class InboxRun:
    """What one pass did, or under a dry run would do."""

    found: bool = False
    """Whether the player has the inbox."""
    created: bool = False
    marked: list[Track] = field(default_factory=list)
    """The canon of each group marked, in the inbox's order."""
    files: list[TrackFile] = field(default_factory=list)
    """The marked groups' files."""
    unknown: list[str] = field(default_factory=list)
    """Songs airdrome does not know: they stay in the inbox."""
    read_only: bool = False
    """An inbox the player lets nobody edit (a smart or file-synced playlist): not read."""
    settled: Settled = field(default_factory=Settled)
    waiting: list[TrackFile] = field(default_factory=list)
    """Under a dry run: files an earlier pass was cut short before moving."""

    def lines(self, *, dry_run: bool = False) -> list[str]:
        """What to print, as console markup; empty when there is nothing to say."""
        out = []
        if self.read_only:
            out.append(f'[yellow]"{TRASH}" is read-only in the player: its songs are not read[/yellow]')
        for canon in self.marked:
            out.append(
                f"  [red]-[/red]  {escape(f'{canon.artist} — {canon.title}')} [dim](track {canon.id})[/dim]"
            )
        if dry_run:
            out += [
                f"     {escape(str(f.place))} [dim]→ {QUARANTINE_SUBDIR}/{escape(str(f.place))}[/dim]"
                for f in self.files
                if f.place is not None and not f.quarantined
            ]
            out += [
                f"     {escape(str(f.place))} [dim](left by a pass cut short: would be moved)[/dim]"
                for f in self.waiting
                if f not in self.files
            ]
        else:
            out += [
                f"     {escape(str(f.place))} [dim]→ {escape(str(f.library_path))}[/dim]"
                for f in self.settled.quarantined
            ]
            out += self.settled.lines()
        return out + [
            f"  [yellow]?[/yellow]  {escape(name)} [dim](not a song airdrome knows: left there)[/dim]"
            for name in self.unknown
        ]


def _file_of(s: Session, adapter: SubsonicAdapter, song_id: str) -> TrackFile | None:
    """The file a player's song is, in the library or already in the quarantine; None when not airdrome's."""
    rel = adapter.path_of(song_id)
    if rel is None:
        return None
    place = f"{MAIN_SUBDIR}/{rel}"
    # A pass cut short after its files moved: the player may still list the song under its old path.
    paths = (place, f"{QUARANTINE_SUBDIR}/{place}")
    files = s.scalars(select(TrackFile).where(TrackFile.library_path.in_(paths))).all()
    return next((f for f in files if f.track is not None), None)


def _read(
    s: Session, adapter: SubsonicAdapter, inbox: ExternalPlaylist, run: InboxRun
) -> dict[str, TrackFile]:
    """The inbox's songs airdrome knows, by the player's id; the others are noted in `run`."""
    known: dict[str, TrackFile] = {}
    for entry in adapter.entries(inbox.id):
        song_id = str(entry["id"])
        if (tf := _file_of(s, adapter, song_id)) is not None:
            known[song_id] = tf
        else:
            run.unknown.append(" — ".join(filter(None, (entry.get("artist"), entry.get("title")))) or song_id)
    return known


def run_trash(
    s: Session, adapter: SubsonicAdapter, *, create: bool = False, dry_run: bool = False
) -> InboxRun:
    """One pass over the inbox (see the module docstring); commits between its steps, not under `dry_run`.

    `create` makes the inbox when the player has none. Only the owner's own `trash run` asks for that: a sync
    acts on nothing until they have set the inbox up.
    """
    run = InboxRun()
    key = playlist_key(TRASH)
    inboxes = [p for p in adapter.list_playlists() if playlist_key(p.name) == key]
    run.found = bool(inboxes)
    if not inboxes and create:
        run.created = True
        if not dry_run:
            create_kept(s, adapter, TRASH, ())
            s.commit()
    songs: dict[str, dict[str, TrackFile]] = {}
    for inbox in inboxes:
        if inbox.locked:
            run.read_only = True
            continue
        songs[inbox.id] = _read(s, adapter, inbox, run)
    tracks = [f.track for known in songs.values() for f in known.values() if f.track is not None]
    run.marked = list({(c := t.canon or t).id: c for t in tracks}.values())
    run.files = [f for c in run.marked for m in TrackGroup.of(c).members for f in m.files]
    if dry_run:
        run.waiting = unsettled(s)
        return run

    if run.marked:
        lock(s)
        remove(s, run.marked, DecisionOrigin.PLAYER)
    for inbox in inboxes:
        if known := songs.get(inbox.id):
            lock(s)
            adapter.take_out(inbox.id, known.keys())
            keep(s, adapter, inbox)
            s.commit()
    run.settled = settle(s)
    return run
