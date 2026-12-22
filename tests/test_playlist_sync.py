"""Playlist sync engine tests.

Exercise the backend-agnostic merge in `airdrome.playlists.sync` through an
in-memory `FakeBackend`, so multiplicity/idempotency behaviour can be asserted
without a real Navidrome SQLite file. Two things these guard against:
the runaway duplication that inflated synced playlists to ~100x their size, and
the inverse over-correction (silently stripping a playlist's intentional dupes).

Every test runs twice (`backend`, #91): against the in-memory backend and against `SubsonicAdapter`
talking to a fake Subsonic server over HTTP, with the same track mapping.
"""

import sys
from contextlib import ExitStack
from datetime import UTC, datetime

import pytest
from sqlalchemy import select

from airdrome.enums import Source
from airdrome.models import Playlist, PlaylistLink, PlaylistTrack
from airdrome.playlists.adapter import ExternalPlaylist, ExternalTrackRef, PlaylistAdapter
from airdrome.playlists.sync import _sync_pair, _three_way_merge
from tests.subsonic_fake import subsonic_backend

from factories import make_track


class FakeBackend(PlaylistAdapter):
    """Dict-backed PlaylistAdapter with fully controllable canon<->ref mapping.

    `canon_of` (to_canonical) and `ref_of` (from_canonical) are set
    independently so a *non-invertible* round-trip can be modelled directly.
    Playlist rows are a plain list, so multiplicity is observable.
    """

    remote = Source.NAVIDROME

    def __init__(self):
        self.tracks: dict[str, list[str]] = {}  # ext_id -> ref ids, in order, dups allowed
        self.names: dict[str, str] = {}
        self.canon_of: dict[str, int] = {}  # ref_id -> canonical Track id
        self.ref_of: dict[int, str] = {}  # canonical Track id -> ref_id
        self._counter = 0

    # test wiring helpers ----------------------------------------------------
    def register(self, canon: int, ref_id: str) -> None:
        self.canon_of[ref_id] = canon
        self.ref_of[canon] = ref_id

    def seed(self, ext_id: str, name: str, rows: list[str] | None = None) -> ExternalPlaylist:
        self.tracks[ext_id] = list(rows or [])
        self.names[ext_id] = name
        return ExternalPlaylist(id=ext_id, name=name)

    # PlaylistAdapter interface ---------------------------------------------
    def list_playlists(self):
        return [ExternalPlaylist(id=i, name=n) for i, n in self.names.items()]

    def get(self, external_id):
        if external_id in self.tracks:
            return ExternalPlaylist(id=external_id, name=self.names[external_id])
        return None

    def create(self, playlist):
        self._counter += 1
        return self.seed(f"ext{self._counter}", playlist.name)

    def delete(self, external_id):
        del self.tracks[external_id]
        del self.names[external_id]

    def get_track_refs(self, external_id):
        return [ExternalTrackRef(id=r) for r in self.tracks[external_id]]

    def add_track(self, external_id, ref):
        self.tracks[external_id].append(ref.id)

    def remove_track(self, external_id, ref):
        self.tracks[external_id] = [r for r in self.tracks[external_id] if r != ref.id]

    def to_canonical_track(self, ref):
        return self.canon_of.get(ref.id)

    def from_canonical_track(self, track_id):
        rid = self.ref_of.get(track_id)
        return ExternalTrackRef(id=rid) if rid is not None else None


class SecondBackend(FakeBackend):
    """A second writable remote, so cross-remote conflicts can be exercised.

    Only the player is writable today (sources are built from by `playlists.build`, never merged), so the
    remote value is borrowed: what matters is that it differs from `FakeBackend`'s.
    """

    remote = Source.APPLE_XML


@pytest.fixture(autouse=True, params=["memory", "subsonic"])
def backend(request, monkeypatch):
    """Run the test against the in-memory backend, then with `FakeBackend` a fake Subsonic player (#91)."""
    if request.param == "memory":
        yield
        return
    module = sys.modules[request.module.__name__]
    with ExitStack() as stack:
        monkeypatch.setattr(module, "FakeBackend", subsonic_backend(stack, FakeBackend))
        yield


def _playlist(s, tracks: list, name: str = "P") -> Playlist:
    """Create a playlist named `name` holding `tracks` in order (duplicates allowed)."""
    pl = Playlist(name=name)
    s.add(pl)
    s.flush()
    for pos, t in enumerate(tracks, start=1):
        s.add(PlaylistTrack(playlist_id=pl.id, track_id=t.id, position=pos))
    s.flush()
    return pl


def _link(s, pl: Playlist, remote: Source = Source.NAVIDROME):
    return s.scalars(
        select(PlaylistLink).where(PlaylistLink.playlist_id == pl.id, PlaylistLink.remote == remote)
    ).one_or_none()


def _seed_link(s, pl: Playlist, ext_id: str, synced: list[int], remote: Source = Source.NAVIDROME) -> None:
    s.add(
        PlaylistLink(
            playlist_id=pl.id,
            remote=remote,
            external_id=ext_id,
            synced_track_ids=synced,
            synced_at=datetime.now(UTC),
        )
    )
    s.flush()


def _pt_rows(s, pl: Playlist) -> list[int]:
    return list(
        s.scalars(
            select(PlaylistTrack.track_id)
            .where(PlaylistTrack.playlist_id == pl.id)
            .order_by(PlaylistTrack.position)
        )
    )


def _never(*_a, **_k):
    raise AssertionError("make_ext should not have been called")


# ── multiset merge ─────────────────────────────────────────────────────────


def test_merge_additive_with_base_applies_both_deltas():
    # base says one copy synced; ours added a 2nd; theirs unchanged -> two copies.
    assert _three_way_merge([1, 2], [1, 1, 2], [1, 2]) == [1, 1, 2]
    # theirs removed its only copy of 2 -> 2 drops out entirely.
    assert _three_way_merge([1, 2], [1, 2], [1]) == [1]


def test_merge_unions_by_max_when_no_base():
    # First sync of a pair: can't tell adds from shared history, so union by count.
    assert _three_way_merge([], [1, 1], [1, 2]) == [1, 1, 2]


# ── engine behaviour ───────────────────────────────────────────────────────


def test_initial_push_then_idempotent(session):
    """First sync pushes the list; a second identical sync changes nothing."""
    t1, t2 = make_track(session, "a"), make_track(session, "b")
    be = FakeBackend()
    be.register(t1.id, "r1")
    be.register(t2.id, "r2")
    ext = be.seed("e", "P")
    pl = _playlist(session, [t1, t2])

    assert _sync_pair(session, be, pl, ext, None, _never) is True
    assert be.tracks["e"] == ["r1", "r2"]

    assert _sync_pair(session, be, pl, ext, _link(session, pl), _never) is False
    assert be.tracks["e"] == ["r1", "r2"]  # no growth


def test_intentional_duplicates_are_mirrored_and_stable(session):
    """A track listed twice in Airdrome reaches Navidrome twice and stays put."""
    t1, t2 = make_track(session, "a"), make_track(session, "b")
    be = FakeBackend()
    be.register(t1.id, "r1")
    be.register(t2.id, "r2")
    ext = be.seed("e", "P")
    pl = _playlist(session, [t1, t1, t2])  # deliberate dup of t1

    _sync_pair(session, be, pl, ext, None, _never)
    assert be.tracks["e"] == ["r1", "r1", "r2"]

    # Idempotent: the dup is preserved, not collapsed, and nothing grows.
    assert _sync_pair(session, be, pl, ext, _link(session, pl), _never) is False
    assert be.tracks["e"] == ["r1", "r1", "r2"]
    assert _pt_rows(session, pl) == [t1.id, t1.id, t2.id]  # Airdrome untouched too


def test_non_invertible_mapping_is_stable(session):
    """from_canonical(t)->r but to_canonical(r)->other: must not re-add every run.

    This is the exact shape that drove the ~100x inflation — the added ref read
    back as a *different* canon, so the track looked perpetually missing.
    """
    t = make_track(session, "a")
    other = make_track(session, "z")  # a real, distinct canon the ref maps back to
    be = FakeBackend()
    be.ref_of[t.id] = "r1"  # we add r1 for t...
    be.canon_of["r1"] = other.id  # ...but r1 reads back as `other`
    ext = be.seed("e", "P")
    pl = _playlist(session, [t])

    for _ in range(3):
        _sync_pair(session, be, pl, ext, _link(session, pl), _never)

    assert be.tracks["e"] == ["r1"]  # exactly one copy after three runs, never growing


def test_pulls_backend_only_addition_into_airdrome(session):
    """A track the backend gained since last sync is merged into Airdrome."""
    t1, t2 = make_track(session, "a"), make_track(session, "b")
    be = FakeBackend()
    be.register(t1.id, "r1")
    be.register(t2.id, "r2")
    ext = be.seed("e", "P", rows=["r1", "r2"])  # last sync left r1; user added r2
    pl = _playlist(session, [t1])
    _seed_link(session, pl, "e", [t1.id])  # base: only t1 was synced

    _sync_pair(session, be, pl, ext, _link(session, pl), _never)

    assert set(_pt_rows(session, pl)) == {t1.id, t2.id}
    assert sorted(be.tracks["e"]) == ["r1", "r2"]


def test_missing_file_track_preserved_not_deleted(session):
    """A track with no backend representation stays in Airdrome and is never pushed.

    Across a sync-back it must not read as a one-sided delete — it simply waits
    for its file to appear.
    """
    t1, t2 = make_track(session, "a"), make_track(session, "b")
    be = FakeBackend()
    be.register(t1.id, "r1")  # t2 has no ref — its file is "missing"
    pl = _playlist(session, [t1, t2])

    # First sync creates the backend playlist with only t1; t2 stays Airdrome-only.
    _sync_pair(session, be, pl, ext=None, link=None, make_ext=lambda: be.create(pl))
    ext_id = _link(session, pl).external_id
    assert be.tracks[ext_id] == ["r1"]
    assert _pt_rows(session, pl) == [t1.id, t2.id]  # t2 kept

    # Sync back: t2 is absent from the snapshot/backend but must not be deleted.
    _sync_pair(session, be, pl, be.get(ext_id), _link(session, pl), _never)
    assert be.tracks[ext_id] == ["r1"]
    assert _pt_rows(session, pl) == [t1.id, t2.id]  # still kept, never pushed


def test_no_empty_backend_playlist_created(session):
    """A playlist with nothing representable spawns no backend playlist or link."""
    t = make_track(session, "a")  # no ref registered -> from_canonical returns None
    be = FakeBackend()
    pl = _playlist(session, [t])

    had_changes = _sync_pair(session, be, pl, ext=None, link=None, make_ext=lambda: be.create(pl))

    assert had_changes is False
    assert be.tracks == {}  # create() never fired
    assert _link(session, pl) is None


def test_backend_ref_airdrome_cannot_resolve_survives_a_write(session):
    """#29: a backend track Airdrome cannot resolve stays, at its count, when the playlist is written."""
    x, y = make_track(session, "x"), make_track(session, "y")
    be = FakeBackend()
    be.register(x.id, "r1")
    be.register(y.id, "r2")
    ext = be.seed("e", "P", ["r1", "foreign", "foreign"])
    pl = _playlist(session, [x, y])  # Airdrome added y since the base
    _seed_link(session, pl, "e", [x.id])

    _sync_pair(session, be, pl, ext, _link(session, pl), lambda: ext)

    assert sorted(be.tracks["e"]) == ["foreign", "foreign", "r1", "r2"]
    assert _link(session, pl).synced_track_ids == [x.id, y.id]  # the foreign ref never enters the base


# ── order (#63) ────────────────────────────────────────────────────────────


def _four(session):
    """Tracks a, b, c, d registered as refs ra..rd on a fresh backend."""
    ts = [make_track(session, t) for t in "abcd"]
    be = FakeBackend()
    for t, name in zip(ts, "abcd", strict=True):
        be.register(t.id, f"r{name}")
    return be, ts


def test_a_track_inserted_mid_list_lands_at_its_place_in_the_backend(session):
    """#63: Howl, added at position 3 of a release playlist, was appended at the end in Navidrome."""
    be, (a, b, c, d) = _four(session)
    ext = be.seed("e", "P", ["ra", "rb", "rd"])
    pl = _playlist(session, [a, b, c, d])
    _seed_link(session, pl, "e", [a.id, b.id, d.id])

    assert _sync_pair(session, be, pl, ext, _link(session, pl), _never) is True
    assert be.tracks["e"] == ["ra", "rb", "rc", "rd"]
    assert _sync_pair(session, be, pl, ext, _link(session, pl), _never) is False  # idempotent


def test_an_order_change_in_airdrome_reaches_the_backend(session):
    """Same tracks, new order: counts alone never showed a change, so the backend kept the old order."""
    be, (a, b, c, _d) = _four(session)
    ext = be.seed("e", "P", ["ra", "rb", "rc"])
    pl = _playlist(session, [c, a, b])
    _seed_link(session, pl, "e", [a.id, b.id, c.id])

    assert _sync_pair(session, be, pl, ext, _link(session, pl), _never) is True
    assert be.tracks["e"] == ["rc", "ra", "rb"]
    assert _link(session, pl).synced_track_ids == [c.id, a.id, b.id]


def test_a_reorder_made_in_the_backend_comes_into_airdrome(session):
    """The owner reordered in Navidrome, airdrome did not: Navidrome's order is taken, nothing is written."""
    be, (a, b, c, _d) = _four(session)
    ext = be.seed("e", "P", ["rc", "ra", "rb"])
    pl = _playlist(session, [a, b, c])
    _seed_link(session, pl, "e", [a.id, b.id, c.id])

    assert _sync_pair(session, be, pl, ext, _link(session, pl), _never) is True
    assert _pt_rows(session, pl) == [c.id, a.id, b.id]
    assert be.tracks["e"] == ["rc", "ra", "rb"]


def test_a_backend_reorder_keeps_an_airdrome_insert_after_its_neighbour(session):
    """Navidrome reordered, airdrome inserted d after a: d follows a in Navidrome's order."""
    be, (a, b, c, d) = _four(session)
    ext = be.seed("e", "P", ["rc", "ra", "rb"])
    pl = _playlist(session, [a, d, b, c])
    _seed_link(session, pl, "e", [a.id, b.id, c.id])

    _sync_pair(session, be, pl, ext, _link(session, pl), _never)

    assert _pt_rows(session, pl) == [c.id, a.id, d.id, b.id]
    assert be.tracks["e"] == ["rc", "ra", "rd", "rb"]


def test_a_mid_list_add_in_the_backend_keeps_its_place(session):
    """The owner inserted d in Navidrome: it comes into airdrome at that place, and is not moved there."""
    be, (a, b, c, d) = _four(session)
    ext = be.seed("e", "P", ["ra", "rd", "rb", "rc"])
    pl = _playlist(session, [a, b, c])
    _seed_link(session, pl, "e", [a.id, b.id, c.id])

    _sync_pair(session, be, pl, ext, _link(session, pl), _never)

    assert _pt_rows(session, pl) == [a.id, d.id, b.id, c.id]
    assert be.tracks["e"] == ["ra", "rd", "rb", "rc"]


def test_when_both_sides_reordered_airdrome_wins(session):
    """Both reordered since the last sync: the hub's order is written to the backend."""
    be, (a, b, c, _d) = _four(session)
    ext = be.seed("e", "P", ["rc", "ra", "rb"])
    pl = _playlist(session, [b, c, a])
    _seed_link(session, pl, "e", [a.id, b.id, c.id])

    _sync_pair(session, be, pl, ext, _link(session, pl), _never)

    assert _pt_rows(session, pl) == [b.id, c.id, a.id]
    assert be.tracks["e"] == ["rb", "rc", "ra"]


def test_a_base_written_before_order_sync_gives_navidrome_s_order_once_then_a_rebuild_wins(session):
    """The upgrade path: the old code wrote the merged order as the base while Navidrome got the insert
    appended, so the first sync reads Navidrome as reordered and takes its order (never rewriting a
    possible hand reorder). Rebuilding the release playlist then puts the tracklist order back for good.
    """
    be, (a, b, c, d) = _four(session)
    ext = be.seed("e", "P", ["ra", "rb", "rd", "rc"])  # c inserted mid-list, appended by the old code
    pl = _playlist(session, [a, b, c, d])
    _seed_link(session, pl, "e", [a.id, b.id, c.id, d.id])

    _sync_pair(session, be, pl, ext, _link(session, pl), _never)
    assert _pt_rows(session, pl) == [a.id, b.id, d.id, c.id]
    assert be.tracks["e"] == ["ra", "rb", "rd", "rc"]  # not written

    _playlist_set(session, pl, [a, b, c, d])  # `gaps playlist` again
    _sync_pair(session, be, pl, ext, _link(session, pl), _never)
    assert be.tracks["e"] == ["ra", "rb", "rc", "rd"]


def _playlist_set(s, pl: Playlist, tracks: list) -> None:
    """Replace the hub playlist's tracks with `tracks`, in order."""
    s.query(PlaylistTrack).filter_by(playlist_id=pl.id).delete()
    for pos, t in enumerate(tracks, start=1):
        s.add(PlaylistTrack(playlist_id=pl.id, track_id=t.id, position=pos))
    s.flush()


def test_a_foreign_ref_keeps_its_neighbour_when_the_order_is_rewritten(session):
    """#29 with a rewrite: a ref airdrome cannot resolve stays after the track it followed."""
    be, (a, b, c, _d) = _four(session)
    ext = be.seed("e", "P", ["ra", "foreign", "rb"])
    pl = _playlist(session, [c, a, b])
    _seed_link(session, pl, "e", [a.id, b.id])

    _sync_pair(session, be, pl, ext, _link(session, pl), _never)

    assert be.tracks["e"] == ["rc", "ra", "foreign", "rb"]
