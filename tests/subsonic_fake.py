"""A fake Subsonic server for the tests: a real HTTP server on localhost over a swappable store.

It answers the playlist calls the way Navidrome 0.65 does (server/subsonic/playlists.go): `createPlaylist`
with a `playlistId` replaces the whole list, `updatePlaylist` appends and removes by position, a smart or
file-synced playlist is `readonly` and refuses track edits, `getPlaylists` lists every playlist the user
may see (another user's public ones too), and a song's `path` is its real one (the library root joined
with the file's path) only while `real_path` is on, as Navidrome's per-player "report real path" option.
Form POST bodies are read like query strings, as Navidrome's `postFormToQueryParams` does. Every call
that reaches it is recorded in `calls`, so a test can say no write was made.

Two stores: `DictStore` (plain lists, for the engine tests) and `NavidromeStore` (the test's Navidrome
SQLite file, so the tests that read that file see the same playlists through either adapter).
"""

import hashlib
import json
import threading
from collections.abc import Generator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Protocol
from urllib.parse import parse_qs, urlparse

from sqlalchemy import delete, func, select
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

from airdrome.navidrome.models import MediaFile, Playlist as NVPlaylist, PlaylistTracks, User
from airdrome.playlists.adapter import PlaylistAdapter


ROOT = "/music"  # where the fake player sees the library
PASSWORD = "secret"
WRITES = {"createPlaylist", "updatePlaylist", "deletePlaylist"}


@dataclass
class Pl:
    """One playlist as a store holds it."""

    id: str
    name: str
    owner: str
    songs: list[str] = field(default_factory=list)
    comment: str = ""
    created: datetime = datetime(2020, 1, 1, tzinfo=UTC)
    readonly: bool = False
    public: bool = False


class Store(Protocol):
    """What the fake server reads and writes."""

    def all(self) -> list[Pl]:
        """Every playlist, of every user."""

    def get(self, pid: str) -> Pl | None:
        """One playlist, or None."""

    def put(self, pl: Pl) -> Pl:
        """Insert or update a playlist (an empty id is a new one; the stored one is returned)."""

    def remove(self, pid: str) -> None:
        """Delete a playlist."""

    def song_path(self, song_id: str) -> str | None:
        """The library-relative path of a song, None when the server has no such song."""

    def songs(self) -> list[str]:
        """Every song id, in a stable order."""


class DictStore:
    """Playlists in memory; songs are whatever `paths` names (id -> library-relative path)."""

    def __init__(self) -> None:
        """Start empty."""
        self.pls: dict[str, Pl] = {}
        self.paths: dict[str, str] = {}
        self._n = 0

    def all(self) -> list[Pl]:
        """Every playlist."""
        return list(self.pls.values())

    def get(self, pid: str) -> Pl | None:
        """One playlist."""
        return self.pls.get(pid)

    def put(self, pl: Pl) -> Pl:
        """Insert or update."""
        if not pl.id:
            self._n += 1
            pl.id = f"ext{self._n}"
        self.pls[pl.id] = pl
        return pl

    def remove(self, pid: str) -> None:
        """Delete."""
        self.pls.pop(pid, None)

    def song_path(self, song_id: str) -> str | None:
        """A known song's path; an unknown id still plays here (the engine tests register refs freely)."""
        return self.paths.get(song_id, f"unknown/{song_id}")

    def songs(self) -> list[str]:
        """Every song with a path."""
        return sorted(self.paths)


class NavidromeStore:
    """Playlists in the test's Navidrome SQLite file, written the way Navidrome writes them."""

    def __init__(self, engine: Engine) -> None:
        """Read and write through `engine`, one short session per call."""
        self.engine = engine

    def _owner(self, s: Session, user_id: str) -> str:
        """A user's name by id."""
        return s.scalar(select(User.user_name).where(User.id == user_id)) or ""

    def _pl(self, s: Session, row: NVPlaylist) -> Pl:
        """A Navidrome playlist row as a `Pl`."""
        songs = list(
            s.scalars(
                select(PlaylistTracks.media_file_id)
                .where(PlaylistTracks.playlist_id == row.id)
                .order_by(PlaylistTracks.id)
            )
        )
        return Pl(
            id=row.id,
            name=row.name,
            owner=self._owner(s, row.owner_id),
            songs=songs,
            comment=row.comment or "",
            created=row.created_at,
            readonly=bool(row.rules) or bool(row.sync),  # Navidrome: smart, or tracks synced from a file
            public=row.public,
        )

    def all(self) -> list[Pl]:
        """Every playlist."""
        with Session(self.engine) as s:
            return [self._pl(s, r) for r in s.scalars(select(NVPlaylist))]

    def get(self, pid: str) -> Pl | None:
        """One playlist."""
        with Session(self.engine) as s:
            row = s.get(NVPlaylist, pid)
            return self._pl(s, row) if row else None

    def put(self, pl: Pl) -> Pl:
        """Insert or update, renumbering the track rows from 1 and recomputing the totals."""
        with Session(self.engine) as s:
            row = s.get(NVPlaylist, pl.id) if pl.id else None
            if row is None:
                owner_id = s.scalar(select(User.id).where(User.user_name == pl.owner))
                row = NVPlaylist(name=pl.name, owner_id=owner_id, created_at=datetime.now(UTC))
                s.add(row)
                s.flush()
            row.name, row.comment = pl.name, pl.comment
            s.execute(delete(PlaylistTracks).where(PlaylistTracks.playlist_id == row.id))
            for i, mf in enumerate(pl.songs, start=1):
                s.add(PlaylistTracks(id=i, playlist_id=row.id, media_file_id=mf))
            s.flush()
            count, duration = s.execute(
                select(func.count(), func.coalesce(func.sum(MediaFile.duration), 0))
                .select_from(PlaylistTracks)
                .join(MediaFile, MediaFile.id == PlaylistTracks.media_file_id)
                .where(PlaylistTracks.playlist_id == row.id)
            ).one()
            row.song_count, row.duration = count, duration
            row.updated_at = datetime.now(UTC)
            s.commit()
            return self._pl(s, row)

    def remove(self, pid: str) -> None:
        """Delete the playlist and its rows."""
        with Session(self.engine) as s:
            s.execute(delete(PlaylistTracks).where(PlaylistTracks.playlist_id == pid))
            s.execute(delete(NVPlaylist).where(NVPlaylist.id == pid))
            s.commit()

    def song_path(self, song_id: str) -> str | None:
        """A media file's path."""
        with Session(self.engine) as s:
            return s.scalar(select(MediaFile.path).where(MediaFile.id == song_id))

    def song_tags(self, song_id: str) -> dict:
        """A media file's title, artist and album, as a song entry carries them."""
        with Session(self.engine) as s:
            mf = s.get(MediaFile, song_id)
            return {"title": mf.title, "artist": mf.artist, "album": mf.album} if mf else {}

    def songs(self) -> list[str]:
        """Every media file, by id."""
        with Session(self.engine) as s:
            return list(s.scalars(select(MediaFile.id).order_by(MediaFile.id)))


class FakeSubsonic:
    """The server's behaviour over a store; `serve` puts it on a localhost port."""

    def __init__(self, store: Store, user: str = "owner") -> None:
        """Answer as `user` (password `PASSWORD`)."""
        self.store = store
        self.user = user
        self.real_path = True
        self.missing: set[str] = set()  # songs the search skips (Navidrome: files it marks missing)
        self.page_cap = 0  # a cap on one search page below what was asked, 0 for none
        self.calls: list[str] = []
        self.url = ""

    @property
    def writes(self) -> list[str]:
        """The write calls made so far."""
        return [c for c in self.calls if c in WRITES]

    # ── one call ────────────────────────────────────────────────────────────

    def handle(self, endpoint: str, q: dict[str, list[str]]) -> dict:
        """Answer one call: the `subsonic-response` object."""
        self.calls.append(endpoint)
        one = {k: v[0] for k, v in q.items()}
        expected = hashlib.md5((PASSWORD + one.get("s", "")).encode()).hexdigest()
        if one.get("u") != self.user or one.get("t") != expected:
            return _error(40, "Wrong username or password")
        try:
            return getattr(self, f"_{endpoint}")(one, q)
        except _Fail as fail:
            return _error(fail.code, fail.message)

    def _getPlaylists(self, one: dict, q: dict) -> dict:
        """Every playlist the user may see: their own and other users' public ones."""
        pls = [p for p in self.store.all() if p.owner == self.user or p.public]
        return _ok(playlists={"playlist": [self._playlist(p) for p in pls]})

    def _getPlaylist(self, one: dict, q: dict) -> dict:
        """One playlist with its entries."""
        pl = self._visible(one.get("id", ""))
        return _ok(playlist=self._playlist(pl, entries=True))

    def _createPlaylist(self, one: dict, q: dict) -> dict:
        """Create a playlist, or replace an existing one's whole list.

        With a `playlistId` and no `songId` the list stays as it is: Navidrome reads "no songs given",
        not "no songs" (measured on 0.65.0, #92). An unknown song id is dropped without an error.
        """
        songs = q.get("songId", [])
        if pid := one.get("playlistId"):
            pl = self._writable(pid, tracks=True)
            if not songs:
                return _ok(playlist=self._playlist(pl, entries=True))
        elif name := one.get("name"):
            pl = Pl(id="", name=name, owner=self.user)
        else:
            raise _Fail(10, "required parameter name is missing")
        pl.songs = [s for s in songs if self.store.song_path(s) is not None]
        pl = self.store.put(pl)
        return _ok(playlist=self._playlist(pl, entries=True))

    def _updatePlaylist(self, one: dict, q: dict) -> dict:
        """Rename, comment, append and remove by position."""
        add, drop = q.get("songIdToAdd", []), {int(i) for i in q.get("songIndexToRemove", [])}
        pl = self._writable(one.get("playlistId", ""), tracks=bool(add or drop))
        pl.songs = [s for i, s in enumerate(pl.songs) if i not in drop]
        pl.songs += [s for s in add if self.store.song_path(s) is not None]
        pl.name = one.get("name", pl.name)
        pl.comment = one.get("comment", pl.comment)
        self.store.put(pl)
        return _ok()

    def _deletePlaylist(self, one: dict, q: dict) -> dict:
        """Delete a playlist the user owns."""
        pl = self._writable(one.get("id", ""), tracks=False)
        self.store.remove(pl.id)
        return _ok()

    def _getSong(self, one: dict, q: dict) -> dict:
        """One song, else Navidrome's "Song not found" (code 70)."""
        song_id = one.get("id", "")
        if self.store.song_path(song_id) is None:
            raise _Fail(70, "Song not found")
        return _ok(song=self._song(song_id))

    def _search3(self, one: dict, q: dict) -> dict:
        """Songs, paged; only the empty query (every song) is supported here."""
        if one.get("query", '""') not in ("", '""'):
            raise _Fail(0, "the fake only answers the empty query")
        offset, count = int(one.get("songOffset", 0)), int(one.get("songCount", 20))
        if self.page_cap:
            count = min(count, self.page_cap)
        page = [s for s in self.store.songs() if s not in self.missing][offset : offset + count]
        return _ok(searchResult3={"song": [self._song(s) for s in page]})

    # ── helpers ─────────────────────────────────────────────────────────────

    def _visible(self, pid: str) -> Pl:
        """A playlist the user may read, else Subsonic's "not found"."""
        pl = self.store.get(pid)
        if pl is None or (pl.owner != self.user and not pl.public):
            raise _Fail(70, "playlist not found")
        return pl

    def _writable(self, pid: str, *, tracks: bool) -> Pl:
        """A playlist the user may change; a read-only one refuses track edits."""
        pl = self._visible(pid)
        if pl.owner != self.user:
            raise _Fail(50, "User not authorized for the given operation")
        if tracks and pl.readonly:
            raise _Fail(0, "playlist is not editable")
        return pl

    def _song(self, song_id: str) -> dict:
        """One song entry, its path real or made from tags like Navidrome's `fakePath`."""
        path = self.store.song_path(song_id) or ""
        tags = self.store.song_tags(song_id) if isinstance(self.store, NavidromeStore) else {}
        real = f"{ROOT}/{path}" if self.real_path else f"Artist/Album/{song_id}.mp3"
        return {"id": song_id, "path": real, **tags}

    def _playlist(self, pl: Pl, *, entries: bool = False) -> dict:
        """A playlist object as Navidrome sends it (OpenSubsonic fields included)."""
        out = {
            "id": pl.id,
            "name": pl.name,
            "owner": pl.owner,
            "comment": pl.comment,
            "public": pl.public,
            "songCount": len(pl.songs),
            "created": pl.created.isoformat(),
            "changed": pl.created.isoformat(),
            "readonly": pl.readonly or pl.owner != self.user,
        }
        if entries:
            out["entry"] = [self._song(s) for s in pl.songs]
        return out

    # ── HTTP ────────────────────────────────────────────────────────────────

    @contextmanager
    def serve(self) -> Generator[FakeSubsonic]:
        """Listen on a free localhost port for the duration of the block; `url` is its base."""
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                """A form POST, read as a query string."""
                body = self.rfile.read(int(self.headers.get("Content-Length", 0))).decode()
                endpoint = urlparse(self.path).path.rsplit("/", 1)[-1]
                answer = json.dumps({"subsonic-response": fake.handle(endpoint, parse_qs(body))}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(answer)))
                self.end_headers()
                self.wfile.write(answer)

            def log_message(self, format: str, *args: object) -> None:
                """Keep the test output quiet."""

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.url = f"http://127.0.0.1:{server.server_address[1]}"
        try:
            yield self
        finally:
            server.shutdown()
            server.server_close()


class _Fail(Exception):
    """A Subsonic error answer."""

    def __init__(self, code: int, message: str) -> None:
        """Carry the code and the message."""
        super().__init__(message)
        self.code, self.message = code, message


def _ok(**body: object) -> dict:
    """A successful answer."""
    return {"status": "ok", "version": "1.16.1", "type": "fake", "openSubsonic": True, **body}


def _error(code: int, message: str) -> dict:
    """A failed answer."""
    return {"status": "failed", "version": "1.16.1", "error": {"code": code, "message": message}}


class _Songs(dict):
    """`be.tracks` of a `SubsonicBackend`: the store's lists by playlist id, read live."""

    def __init__(self, store: DictStore) -> None:
        """View `store`."""
        super().__init__()
        self._store = store

    def __getitem__(self, pid: str) -> list[str]:
        """A playlist's song ids, in order."""
        return list(self._store.pls[pid].songs)

    def __contains__(self, pid: object) -> bool:
        """Whether the store holds the playlist."""
        return pid in self._store.pls


def subsonic_backend(stack: ExitStack, base: type[PlaylistAdapter]) -> type:
    """A `SubsonicAdapter` class that looks like the engine tests' in-memory backend.

    Each instance serves its own `DictStore` through its own fake server (closed with `stack`), so the
    playlists go over HTTP exactly as with a real player; only the track mapping is the in-memory
    backend's (`register`, `canon_of`, `ref_of`), so a non-invertible mapping can still be modelled.
    `base` gives the class its `remote` (a second remote borrows another value).
    """
    from pydantic import SecretStr

    from airdrome.playlists.adapter import ExternalPlaylist, ExternalTrackRef
    from airdrome.subsonic.adapter import SubsonicAdapter
    from airdrome.subsonic.client import SubsonicClient

    class SubsonicBackend(SubsonicAdapter):
        remote = base.remote

        def __init__(self) -> None:
            """A fresh store and server."""
            self.store = DictStore()
            self.fake = stack.enter_context(FakeSubsonic(self.store).serve())
            client = SubsonicClient(self.fake.url, "owner", SecretStr(PASSWORD))
            super().__init__(None, client, ROOT)  # ty: ignore[invalid-argument-type]
            self.canon_of: dict[str, int] = {}
            self.ref_of: dict[int, str] = {}
            self.tracks = _Songs(self.store)

        def register(self, canon: int, ref_id: str) -> None:
            """Map a canon and a ref both ways."""
            self.canon_of[ref_id] = canon
            self.ref_of[canon] = ref_id

        def seed(self, ext_id: str, name: str, rows: list[str] | None = None) -> ExternalPlaylist:
            """Put a playlist of `rows` into the player."""
            self.store.pls[ext_id] = Pl(id=ext_id, name=name, owner="owner", songs=list(rows or []))
            return ExternalPlaylist(id=ext_id, name=name)

        def to_canonical_track(self, ref: ExternalTrackRef) -> int | None:
            """The registered canon of a ref."""
            return self.canon_of.get(ref.id)

        def from_canonical_track(self, track_id: int) -> ExternalTrackRef | None:
            """The registered ref of a canon."""
            rid = self.ref_of.get(track_id)
            return ExternalTrackRef(id=rid) if rid is not None else None

    return SubsonicBackend
