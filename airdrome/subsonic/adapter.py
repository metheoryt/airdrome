"""The library player's playlists through its standard (Subsonic) API: `PlaylistAdapter` over HTTP.

docs/model.md *Library player*. The other adapter (`navidrome.adapter.NavidromeAdapter`) writes the
player's SQLite file, which Navidrome allows only while it is stopped; this one talks to the running
player, chosen by `NAVIDROME_PLAYLISTS=subsonic` (`terminal.sync._player_adapter`).

- **Writes wait for `commit`.** The API has no transaction, so the engine's track edits and deletions are
  held per playlist and sent in `commit`: each changed playlist as one whole list (`createPlaylist` with its
  id, a form POST, so a long list fits and a playlist is never left half written), the deletions last, so
  a crash loses no track. The engine commits airdrome before the player, so a crash between the two never
  leaves airdrome linked to a playlist the player already deleted (the next sync would read that as a
  deletion and drop the hub playlist). `rollback` and a dry-run `commit` drop what is held: a dry run
  makes no write call at all. Reads see what is held, as they see a pending write in the SQLite adapter.
- **`create` is the one immediate write:** the link needs the player's id. A dry run answers a placeholder
  id instead. A playlist created and then orphaned by a crash is linked by name on the next sync.
- **Tracks by path.** A song's id is the player's own; airdrome knows a file by its path under `Library/`.
  The index of every song (`search3` with an empty query, paged to an empty page) is read once per run and
  maps both ways; a playlist's entries add their own paths, so a song the search skips still maps.
  Navidrome reports a song's real path only with its "Report Real Path" option on for this client's player
  (`client.CLIENT`), else a path made from tags: a run with no song under `NAVIDROME_MUSIC_ROOT` stops
  before any write, since every track would read as "not in the player".
- **Locked** is the player's own `readonly` (OpenSubsonic): a smart playlist, one synced from a file, or
  one the user does not own. `list_playlists` keeps only the user's own, as the SQLite adapter does.
"""

from collections.abc import Iterable, Sequence
from dataclasses import replace
from datetime import datetime
from itertools import count
from pathlib import PurePosixPath

from sqlalchemy import select
from sqlalchemy.orm import Session

from airdrome.enums import Source
from airdrome.library import MAIN_SUBDIR
from airdrome.models import Playlist, Track, TrackFile, TrackGroup
from airdrome.playlists.adapter import ExternalPlaylist, ExternalTrackRef, PlaylistAdapter

from .client import NOT_FOUND, SubsonicClient, SubsonicError


PAGE = 500  # songs per `search3` page (Navidrome's own cap on one page)
DRY_PREFIX = "dry-run:"  # the id of a playlist a dry run only pretended to create


class SongPathsError(SubsonicError):
    """The player reports no song under the music root: its real paths are off, or the root is wrong."""


def _to_external(pl: dict) -> ExternalPlaylist:
    """A Subsonic playlist object as the reconcile engine sees it."""
    created = pl.get("created")
    return ExternalPlaylist(
        id=str(pl["id"]),
        name=pl.get("name", ""),
        comment=pl.get("comment") or None,
        created_at=datetime.fromisoformat(created) if created else None,
        locked=bool(pl.get("readonly", False)),
        song_count=pl.get("songCount"),
    )


class SubsonicAdapter(PlaylistAdapter):
    """Reads and writes the player's playlists through `client`, as its user."""

    remote = Source.NAVIDROME  # the same player as the SQLite adapter: its links and ids carry over

    def __init__(
        self, airdrome_session: Session, client: SubsonicClient, music_root: str, *, dry_run: bool = False
    ) -> None:
        """`music_root` is where the player sees airdrome's `Library/` (`/music` in the Navidrome image)."""
        self._s = airdrome_session
        self._client = client
        self._root = PurePosixPath(music_root)
        self._dry_run = dry_run
        self._path_of: dict[str, str] = {}  # song id -> path under Library/
        self._id_of: dict[str, str] = {}  # path under Library/ -> song id
        self._dry_ids = count(1)
        self._lists: dict[str, list[str]] = {}  # playlist id -> its song ids as held for `commit`
        self._names: dict[str, str] = {}  # playlist id -> its new name, held for `commit`
        self._deleted: list[str] = []  # playlist ids to delete on `commit`, in order
        self.write_calls = 0  # write calls sent so far (counted before each is sent)

    # ── lifecycle ────────────────────────────────────────────────────────────

    def _send(self, endpoint: str, params: Sequence[tuple[str, str]]) -> dict:
        """One write call, counted before it is sent: a caller reporting a failure can tell whether the
        player may already hold a change (a write was sent and its answer lost) or surely does not."""
        self.write_calls += 1
        return self._client.call(endpoint, params)

    def __enter__(self) -> SubsonicAdapter:
        """Read the player's song index once; refuse a run whose paths cannot be mapped."""
        self._read_songs()
        return self

    def commit(self) -> None:
        """Send what is held: each changed list whole, then the deletions; a dry run sends nothing."""
        lists, names, deleted = self._lists, self._names, self._deleted
        self.rollback()
        if self._dry_run:
            return
        for pid, songs in lists.items():
            if songs:
                self._send("createPlaylist", [("playlistId", pid), *(("songId", s) for s in songs)])
            else:
                self._empty(pid)
        for pid, name in names.items():
            self._send("updatePlaylist", [("playlistId", pid), ("name", name)])
        for pid in deleted:
            self._send("deletePlaylist", [("id", pid)])

    def _empty(self, pid: str) -> None:
        """Remove every entry of a playlist, by position.

        `createPlaylist` with an id and no `songId` leaves the list as it is (Navidrome reads "no songs
        given", measured on 0.65.0, #92), so an empty whole list goes as one `updatePlaylist` removing
        every position the player holds now.
        """
        pl = self._client.call("getPlaylist", [("id", pid)])["playlist"]
        count = len(pl.get("entry") or [])
        if count:
            positions = (("songIndexToRemove", str(i)) for i in range(count))
            self._send("updatePlaylist", [("playlistId", pid), *positions])

    def rollback(self) -> None:
        """Drop what is held; nothing of it reached the player."""
        self._lists, self._names, self._deleted = {}, {}, []

    def _read_songs(self) -> None:
        """Every song of the player, by id and by path under `Library/` (`search3` paged)."""
        seen = offset = 0
        while True:
            answer = self._client.call(
                "search3",
                [
                    ("query", ""),
                    ("songCount", str(PAGE)),
                    ("songOffset", str(offset)),
                    ("artistCount", "0"),
                    ("albumCount", "0"),
                ],
            )
            songs = (answer.get("searchResult3") or {}).get("song") or []
            for song in songs:
                seen += 1
                self._learn(song)
            # Until an empty page, stepping by what came back: a server that caps a page below PAGE would
            # otherwise end the index early or skip songs, and a song left out of it would read as "not
            # airdrome's" in a playlist.
            if not songs:
                break
            offset += len(songs)
        if seen and not self._path_of:
            raise SongPathsError(
                f"the player reports no song under {self._root}: turn on 'Report Real Path' for the "
                f"'airdrome' player in Navidrome, or set NAVIDROME_MUSIC_ROOT to where it sees the library"
            )

    def _learn(self, song: dict) -> None:
        """Keep a song's id and path (when under the music root) both ways."""
        if (rel := self._relative(song.get("path", ""))) is not None:
            self._path_of[str(song["id"])] = rel
            self._id_of.setdefault(rel, str(song["id"]))

    def _relative(self, path: str) -> str | None:
        """A reported path relative to the music root; None outside it (or made from tags)."""
        p = PurePosixPath(path)
        return p.relative_to(self._root).as_posix() if p.is_relative_to(self._root) else None

    # ── playlist CRUD ────────────────────────────────────────────────────────

    def list_playlists(self) -> Iterable[ExternalPlaylist]:
        """The user's own playlists (`getPlaylists` lists others' public ones too) not held deleted."""
        answer = self._client.call("getPlaylists")
        pls = (answer.get("playlists") or {}).get("playlist") or []
        return [
            self._external(p)
            for p in pls
            if p.get("owner") == self._client.user and str(p["id"]) not in self._deleted
        ]

    def _external(self, pl: dict) -> ExternalPlaylist:
        """A player playlist as the engine sees it, under the name held for it when it is being renamed."""
        ext = _to_external(pl)
        return replace(ext, name=self._names[ext.id]) if ext.id in self._names else ext

    def _playlist(self, external_id: str) -> dict | None:
        """One playlist with its entries, as the player has it; None when the user has none of that id."""
        if external_id in self._deleted:
            return None
        if external_id.startswith(DRY_PREFIX):
            return {"id": external_id, "name": "", "owner": self._client.user, "entry": []}
        try:
            pl = self._client.call("getPlaylist", [("id", external_id)])["playlist"]
        except SubsonicError as exc:
            if exc.code == NOT_FOUND:
                return None
            raise
        # An entry carries its own path: a song the index left out (a file the player marks missing, which
        # its search skips) still maps to its airdrome track, as it does through the database.
        for entry in pl.get("entry") or []:
            self._learn(entry)
        return pl if pl.get("owner") == self._client.user else None

    def get(self, external_id: str) -> ExternalPlaylist | None:
        """A playlist by its player id."""
        pl = self._playlist(external_id)
        return self._external(pl) if pl is not None else None

    def entries(self, external_id: str) -> list[dict]:
        """The playlist's entries as the player sends them (id, title, artist, album, ...), in order."""
        return list((self._playlist(external_id) or {}).get("entry") or [])

    def has_song(self, song_id: str) -> bool:
        """Whether the player has a song of that id (the player drops an unknown id without an error)."""
        if song_id in self._path_of:
            return True
        try:
            self._client.call("getSong", [("id", song_id)])
        except SubsonicError as exc:
            if exc.code == NOT_FOUND:
                return False
            raise
        return True

    def create(self, playlist: Playlist, songs: Sequence[str] = ()) -> ExternalPlaylist:
        """A playlist of the hub name (and comment) holding `songs`, made at once in one call; a placeholder
        under a dry run."""
        if self._dry_run:
            return ExternalPlaylist(id=f"{DRY_PREFIX}{next(self._dry_ids)}", name=playlist.name)
        params = [("name", playlist.name), *(("songId", s) for s in songs)]
        pl = self._send("createPlaylist", params)["playlist"]
        if playlist.comment:
            pid = str(pl["id"])
            self._send("updatePlaylist", [("playlistId", pid), ("comment", playlist.comment)])
            pl["comment"] = playlist.comment
        return _to_external(pl)

    def delete(self, external_id: str) -> None:
        """Hold a deletion for `commit`."""
        self._lists.pop(external_id, None)
        self._names.pop(external_id, None)
        if external_id not in self._deleted:
            self._deleted.append(external_id)

    def rename(self, external_id: str, name: str) -> None:
        """Hold a new name for `commit`; reads see it at once."""
        self._names[external_id] = name

    # ── track operations ─────────────────────────────────────────────────────

    def get_track_refs(self, external_id: str) -> list[ExternalTrackRef]:
        """The playlist's songs in order, held edits included; none for a playlist the player lacks."""
        return [ExternalTrackRef(id=s) for s in self._songs(external_id)]

    def _songs(self, external_id: str) -> list[str]:
        """The held list of a playlist, else the player's."""
        if external_id in self._lists:
            return self._lists[external_id]
        pl = self._playlist(external_id)
        return [str(e["id"]) for e in (pl or {}).get("entry") or []]

    def _held(self, external_id: str) -> list[str]:
        """The list held for `commit`, started from the player's on the first edit."""
        if external_id not in self._lists:
            self._lists[external_id] = self._songs(external_id)
        return self._lists[external_id]

    def add_track(self, external_id: str, ref: ExternalTrackRef) -> None:
        """Append one song (held for `commit`)."""
        self._held(external_id).append(ref.id)

    def remove_track(self, external_id: str, ref: ExternalTrackRef) -> None:
        """Remove every copy of a song (held for `commit`)."""
        self._lists[external_id] = [s for s in self._held(external_id) if s != ref.id]

    def replace_tracks(self, external_id: str, refs: list[ExternalTrackRef]) -> None:
        """Hold the whole list for `commit`, which sends it in one call."""
        self._lists[external_id] = [r.id for r in refs]

    # ── canonical ↔ player translation ───────────────────────────────────────

    def to_canonical_track(self, ref: ExternalTrackRef) -> int | None:
        """The canon of the track whose file is this song, by path."""
        rel = self._path_of.get(ref.id)
        if rel is None:
            return None
        tf = self._s.scalars(
            select(TrackFile).where(TrackFile.library_path == f"{MAIN_SUBDIR}/{rel}")
        ).one_or_none()
        if tf is None or tf.track_id is None:
            return None
        track = self._s.get(Track, tf.track_id)
        if track is None:
            return None
        return track.canon_id or track.id

    def from_canonical_track(self, track_id: int) -> ExternalTrackRef | None:
        """The player's song of the group's main file, wherever in the group it sits."""
        track = self._s.get(Track, track_id)
        if track is None:
            return None
        main = next((f for m in TrackGroup.of(track).members for f in m.files if f.is_main), None)
        if main is None or main.navidrome_path is None:
            return None
        song_id = self._id_of.get(main.navidrome_path)
        return ExternalTrackRef(id=song_id) if song_id is not None else None
