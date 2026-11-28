"""Tests for wanted/skip verdicts and their resolution onto canon groups."""

from datetime import UTC, datetime

import pytest
from sqlalchemy import func, select

from airdrome.enums import BindMethod, DecisionOrigin, Verdict, VerdictTarget
from airdrome.library.edits import EditError, bind_aliases, mark_same
from airdrome.models import TrackAlias, WantedVerdict
from airdrome.normalize.dedup.decisions import alias_key, key_text, track_key
from airdrome.normalize.dedup.store import MIRROR_SNAPSHOT_KEY, export_decisions
from airdrome.wanted.verdicts import (
    alias_verdicts,
    clear_verdict,
    group_verdicts,
    set_alias_verdict,
    set_track_verdict,
)

from factories import make_track


def _at(day: int) -> datetime:
    """A fixed tz-aware UTC date, so `canon_order` is explicit in each test."""
    return datetime(2020, 1, day, tzinfo=UTC)


def _alias(s, title: str) -> TrackAlias:
    """A flushed, unbound alias."""
    a = TrackAlias(title=title, artist="x", album="")
    s.add(a)
    s.flush()
    return a


def _rows(s) -> int:
    """Number of stored verdict rows."""
    return s.scalar(select(func.count()).select_from(WantedVerdict))


def _stored(s) -> list[tuple]:
    """Every stored verdict as (kind, key, verdict, note, origin), by kind and key."""
    rows = s.scalars(select(WantedVerdict).order_by(WantedVerdict.kind, WantedVerdict.key))
    return [(r.kind, r.key, r.verdict, r.note, r.origin) for r in rows]


def test_set_verdict_twice_keeps_one_row(session):
    t = make_track(session, "A")

    set_track_verdict(session, t.id, Verdict.WANTED, "first")
    canon = set_track_verdict(session, t.id, Verdict.SKIP, "second")

    assert canon is t
    assert _stored(session) == [
        (VerdictTarget.TRACK, key_text(track_key(t)), Verdict.SKIP, "second", DecisionOrigin.MCP)
    ]


def test_verdict_on_twin_stored_on_canon(session):
    canon = make_track(session, "C", date_added=_at(1))
    twin = make_track(session, "T", date_added=_at(2))
    twin.canon = canon
    twin.canon_method = BindMethod.DEDUP_FLAGS
    session.flush()

    assert set_track_verdict(session, twin.id, Verdict.WANTED) is canon

    assert [r[:2] for r in _stored(session)] == [(VerdictTarget.TRACK, key_text(track_key(canon)))]
    assert group_verdicts(session) == {canon.id: Verdict.WANTED}


def test_verdict_follows_group_after_merge(session):
    a = make_track(session, "A", "x", date_added=_at(1))
    b = make_track(session, "B", "y", date_added=_at(2))
    set_track_verdict(session, b.id, Verdict.WANTED)

    mark_same(session, a.id, b.id)

    assert group_verdicts(session) == {a.id: Verdict.WANTED}


def test_skip_wins(session):
    a = make_track(session, "A", "x", date_added=_at(1))
    b = make_track(session, "B", "y", date_added=_at(2))
    set_track_verdict(session, a.id, Verdict.WANTED)
    set_track_verdict(session, b.id, Verdict.SKIP)

    mark_same(session, a.id, b.id)

    assert group_verdicts(session) == {a.id: Verdict.SKIP}


def test_verdicts_match_versioned_and_unversioned_keys(session):
    """The SQL key (`track_key_json`) has the text's shape: 4 items unversioned, 5 with a version."""
    plain = make_track(session, "Song", "x", date_added=_at(1))
    live = make_track(session, "Song", "x", version="live", date_added=_at(2))
    set_track_verdict(session, plain.id, Verdict.WANTED)
    set_track_verdict(session, live.id, Verdict.SKIP)

    assert group_verdicts(session) == {plain.id: Verdict.WANTED, live.id: Verdict.SKIP}
    keys = {v.key for v in session.scalars(select(WantedVerdict))}
    assert keys == {'["Song","x",null,null]', '["Song","x",null,null,"live"]'}


def test_set_verdict_replaces_member_verdicts(session):
    a = make_track(session, "A", "x", date_added=_at(1))
    b = make_track(session, "B", "y", date_added=_at(2))
    alias = _alias(session, "bound")
    set_track_verdict(session, b.id, Verdict.SKIP)
    set_alias_verdict(session, [alias.id], Verdict.SKIP)
    mark_same(session, a.id, b.id)
    bind_aliases(session, [alias.id], a.id)
    assert group_verdicts(session) == {a.id: Verdict.SKIP}

    assert set_track_verdict(session, b.id, Verdict.WANTED).id == a.id

    assert _rows(session) == 1
    assert group_verdicts(session) == {a.id: Verdict.WANTED}


def test_alias_verdict_moves_on_bind(session):
    t = make_track(session, "T")
    alias = _alias(session, "al")
    set_alias_verdict(session, [alias.id], Verdict.SKIP)
    assert alias_verdicts(session) == {alias.id: Verdict.SKIP}
    assert group_verdicts(session) == {}

    bind_aliases(session, [alias.id], t.id)

    assert group_verdicts(session) == {t.id: Verdict.SKIP}
    assert alias_verdicts(session) == {}


def test_set_alias_verdict_upserts_one_row_each(session):
    a1, a2 = _alias(session, "a1"), _alias(session, "a2")

    set_alias_verdict(session, [a1.id, a2.id], Verdict.WANTED)
    aliases = set_alias_verdict(session, [a1.id], Verdict.SKIP, "no")

    assert aliases == [a1]
    assert _rows(session) == 2
    assert (VerdictTarget.ALIAS, key_text(alias_key(a1)), Verdict.SKIP, "no", DecisionOrigin.MCP) in _stored(
        session
    )
    assert alias_verdicts(session) == {a1.id: Verdict.SKIP, a2.id: Verdict.WANTED}


def test_clear_verdict(session):
    a = make_track(session, "A", "x", date_added=_at(1))
    b = make_track(session, "B", "y", date_added=_at(2))
    alias = _alias(session, "al")
    set_track_verdict(session, a.id, Verdict.WANTED)
    set_track_verdict(session, b.id, Verdict.SKIP)
    set_alias_verdict(session, [alias.id], Verdict.WANTED)
    mark_same(session, a.id, b.id)

    assert clear_verdict(session, track_id=b.id) == 2
    assert clear_verdict(session, alias_ids=[alias.id]) == 1
    assert clear_verdict(session, alias_ids=[alias.id]) == 0
    assert _rows(session) == 0


def test_unknown_ids_raise(session):
    with pytest.raises(EditError):
        set_track_verdict(session, 999_999, Verdict.WANTED)
    with pytest.raises(EditError):
        set_alias_verdict(session, [999_999], Verdict.WANTED)
    with pytest.raises(EditError):
        clear_verdict(session, track_id=999_999)
    with pytest.raises(EditError):
        clear_verdict(session, alias_ids=[999_999])


def test_group_verdicts_unmarked_tracks_absent(session):
    make_track(session, "A")
    assert group_verdicts(session) == {}


def test_clear_track_verdict_clears_bound_alias_verdicts(session):
    t = make_track(session, "T")
    alias = _alias(session, "al")
    set_alias_verdict(session, [alias.id], Verdict.SKIP)
    set_track_verdict(session, t.id, Verdict.WANTED)
    bind_aliases(session, [alias.id], t.id)

    assert clear_verdict(session, track_id=t.id) == 2
    assert group_verdicts(session) == {}
    assert _rows(session) == 0


def test_duplicate_alias_ids_make_one_row(session):
    alias = _alias(session, "al")

    rows = set_alias_verdict(session, [alias.id, alias.id], Verdict.WANTED)

    assert len(rows) == 1
    assert _rows(session) == 1


def test_keys_with_nulls_join_back(session):
    """A NULL artist / album is part of the key (never ""), and the join finds the row again."""
    t = make_track(session, "T")  # artist, album, album_artist all NULL
    blank = make_track(session, "T", "")  # same title, artist "" — a different key
    alias = TrackAlias(title="al", artist=None, album=None)
    session.add(alias)
    session.flush()

    set_track_verdict(session, t.id, Verdict.SKIP)
    set_alias_verdict(session, [alias.id], Verdict.WANTED)

    assert group_verdicts(session) == {t.id: Verdict.SKIP}
    assert blank.id not in group_verdicts(session)
    assert alias_verdicts(session) == {alias.id: Verdict.WANTED}


def test_verdict_on_a_former_canon_still_counts(session):
    """A track verdict keyed on a canon that later became a twin folds into its new group."""
    a = make_track(session, "A", "x", date_added=_at(1))
    b = make_track(session, "B", "y", date_added=_at(2))
    set_track_verdict(session, b.id, Verdict.SKIP)  # stored on b, its own canon

    b.canon = a  # b becomes a twin without re-keying the verdict
    b.canon_method = BindMethod.DEDUP_FLAGS
    session.flush()

    assert group_verdicts(session) == {a.id: Verdict.SKIP}


def test_verdict_naming_no_track_is_dead_not_deleted(session):
    """With no FK nothing cascades: a verdict whose track is gone stays, and matches nothing."""
    t = make_track(session, "T")
    set_track_verdict(session, t.id, Verdict.WANTED)

    session.delete(t)
    session.flush()

    assert _rows(session) == 1
    assert group_verdicts(session) == {}


def test_aliases_sharing_a_key_share_one_verdict(session):
    """The alias constraint lets NULLs repeat, so two aliases can have one key and one verdict."""
    a1 = TrackAlias(title="al", artist="x", album=None)
    a2 = TrackAlias(title="al", artist="x", album=None)
    session.add_all([a1, a2])
    session.flush()

    assert set_alias_verdict(session, [a1.id, a2.id], Verdict.SKIP) == [a1, a2]

    assert _rows(session) == 1
    assert alias_verdicts(session) == {a1.id: Verdict.SKIP, a2.id: Verdict.SKIP}


def test_set_verdict_stashes_the_mirror_snapshot(session):
    """Every verdict write leaves the snapshot the after-commit listener writes to the mirror."""
    t = make_track(session, "T")
    alias = _alias(session, "al")

    for write in (
        lambda: set_track_verdict(session, t.id, Verdict.WANTED),
        lambda: set_alias_verdict(session, [alias.id], Verdict.SKIP),
        lambda: clear_verdict(session, alias_ids=[alias.id]),
    ):
        session.info.pop(MIRROR_SNAPSHOT_KEY, None)
        write()
        doc = session.info[MIRROR_SNAPSHOT_KEY]
        assert doc == export_decisions(session)

    assert [v["kind"] for v in doc["verdicts"]] == ["track"]
