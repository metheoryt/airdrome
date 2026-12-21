"""Multi-remote reconcile orchestrator tests.

Drive `reconcile` end to end with the in-memory `FakeBackend`/`SecondBackend` from the sync
tests: a clean multi-remote auto pass, a real add-vs-remove conflict settled automatically by
the last remote that edited the track, a forced (mirrored) playlist, and the refusal of a
read-only remote. `reconcile` never prompts, so reconcile *order* is the whole decision — both
directions are pinned here. The pairwise merge and `resolve_latest` are unit-tested elsewhere;
this file checks the orchestration wiring around them. Each test also runs with `FakeBackend` a fake
Subsonic player (`backend`, #91).
"""

import pytest
from test_playlist_sync import (  # noqa: F401
    FakeBackend,
    SecondBackend,
    _link,
    _playlist,
    _pt_rows,
    _seed_link,
    backend,
)

from airdrome.enums import Source
from airdrome.playlists.orchestrator import reconcile

from factories import make_track


def _conflicting_pair(session):
    """The second remote added X (base empty); the backend removed X (base had it). One conflict."""
    x = make_track(session, "x")
    be = FakeBackend()
    be.register(x.id, "r1")
    be.seed("e", "P", [])
    other = SecondBackend()
    other.register(x.id, "s1")
    other.seed("sp", "P", ["s1"])
    pl = _playlist(session, [x])
    _seed_link(session, pl, "e", [x.id], Source.NAVIDROME)
    _seed_link(session, pl, "sp", [], Source.APPLE_XML)
    return x, other, be, pl


def test_multi_remote_auto_merges(session):
    """Pure adds from two remotes union into canonical — no conflict, nothing to decide."""
    x, y = make_track(session, "x"), make_track(session, "y")
    be = FakeBackend()
    be.register(x.id, "r1")
    be.register(y.id, "r2")
    be.seed("e", "P", ["r1", "r2"])  # backend added y since base
    other = SecondBackend()
    other.register(x.id, "s1")
    other.seed("sp", "P", ["s1"])  # unchanged
    pl = _playlist(session, [x])
    _seed_link(session, pl, "e", [x.id], Source.NAVIDROME)
    _seed_link(session, pl, "sp", [x.id], Source.APPLE_XML)

    reconcile(session, [other, be])

    assert set(_pt_rows(session, pl)) == {x.id, y.id}


def test_conflict_goes_to_the_last_remote_that_edited_the_track(session, capsys):
    """The other remote first, backend last: the backend's removal wins and canonical loses X."""
    _x, other, be, pl = _conflicting_pair(session)

    reconcile(session, [other, be])

    assert _pt_rows(session, pl) == []
    assert be.tracks["e"] == []
    # the resolution is reported by track title, not by canonical id
    assert "P: x → navidrome" in capsys.readouterr().out


def test_conflict_reverses_with_reconcile_order(session):
    """Backend first, the other remote last: its add wins and is pushed to the backend."""
    x, other, be, pl = _conflicting_pair(session)

    reconcile(session, [be, other])

    assert _pt_rows(session, pl) == [x.id]
    assert be.tracks["e"] == ["r1"]


def test_forced_playlist_overwrites_the_remote_instead_of_merging(session):
    """A mirrored playlist is pushed as the hub holds it: the remote's add and removal are both undone."""
    a, c, x = make_track(session, "a"), make_track(session, "c"), make_track(session, "x")
    be = FakeBackend()
    for t, ref in ((a, "ra"), (c, "rc"), (x, "rx")):
        be.register(t.id, ref)
    be.seed("e", "P", ["ra", "rx"])  # the owner edited it: removed c, added x
    pl = _playlist(session, [c, a])
    _seed_link(session, pl, "e", [c.id, a.id], Source.NAVIDROME)

    reconcile(session, [be], forced={pl.id})

    assert _pt_rows(session, pl) == [c.id, a.id]
    assert sorted(be.tracks["e"]) == ["ra", "rc"]


def test_forced_playlist_meeting_an_unlinked_remote_playlist_overwrites_it(session):
    """First contact with a same-name remote playlist: forced, the remote's tracks are not unioned in."""
    a, c, x = make_track(session, "a"), make_track(session, "c"), make_track(session, "x")
    be = FakeBackend()
    for t, ref in ((a, "ra"), (c, "rc"), (x, "rx")):
        be.register(t.id, ref)
    be.seed("e", "P", ["ra", "rx"])
    pl = _playlist(session, [c, a])

    reconcile(session, [be], forced={pl.id})

    assert _pt_rows(session, pl) == [c.id, a.id]
    assert sorted(be.tracks["e"]) == ["ra", "rc"]
    assert _link(session, pl, Source.NAVIDROME).external_id == "e"


def test_a_read_only_remote_is_refused(session):
    """Sources are applied by `playlists.take`; handing one to `reconcile` is a bug, not a no-op."""

    class ReadOnly(FakeBackend):
        writable = False

    with pytest.raises(ValueError, match="writable remotes only"):
        reconcile(session, [ReadOnly()])


def test_forced_playlist_overwrites_a_reorder_made_in_the_remote(session):
    """A mirror is overwritten whole, order included: a Navidrome reorder is not taken (#63)."""
    a, c = make_track(session, "a"), make_track(session, "c")
    be = FakeBackend()
    be.register(a.id, "ra")
    be.register(c.id, "rc")
    be.seed("e", "P", ["ra", "rc"])  # the owner reordered it in the remote
    pl = _playlist(session, [c, a])
    _seed_link(session, pl, "e", [c.id, a.id], Source.NAVIDROME)

    reconcile(session, [be], forced={pl.id})

    assert _pt_rows(session, pl) == [c.id, a.id]
    assert be.tracks["e"] == ["rc", "ra"]
