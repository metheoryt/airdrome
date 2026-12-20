"""The decision tables, the Track key under NULLS NOT DISTINCT, and the store's upsert/resolve helpers."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from itertools import pairwise

import pytest
from sqlalchemy.exc import IntegrityError

from airdrome.enums import DecisionKind, DecisionOrigin, Verdict, VerdictTarget
from airdrome.library.ladder import upsert_track
from airdrome.models import PairDecision, Track
from airdrome.normalize.dedup.decisions import (
    Bind,
    Canon,
    Outcome,
    Pair,
    Reject,
    VerdictDecision,
    file_pair,
    key_text,
    load_v3,
    pair,
    track_key,
)
from airdrome.normalize.dedup.store import (
    Upsert,
    edit_time,
    export_decisions,
    import_decisions,
    live_keys,
    load_binds,
    load_canons,
    load_decisions,
    load_file_pairs,
    load_pairs,
    load_rejects,
    load_verdicts,
    resolve_library,
    upsert_bind,
    upsert_canon,
    upsert_file_pair,
    upsert_pair,
    upsert_reject,
    upsert_verdict,
)

from factories import add_canon, add_pair, make_track


T1 = datetime(2026, 1, 1, tzinfo=UTC)
T2 = T1 + timedelta(days=1)
T3 = T2 + timedelta(days=1)


def test_track_key_is_unique_with_nulls(session):
    """Two tracks with only a title collide: NULL key fields are not distinct."""
    session.add(Track(title="x"))
    session.flush()
    session.add(Track(title="x"))
    with pytest.raises(IntegrityError):
        session.flush()


def test_get_or_create_finds_null_field_row(session):
    """Regression guard: a NULL-field key is looked up with IS NULL, so the second call finds the row."""
    kw = {"title": "x", "artist": None, "album": None, "album_artist": None}
    first, created1 = Track.get_or_create(session, **kw)
    second, created2 = Track.get_or_create(session, **kw)
    assert first is second
    assert (created1, created2) == (True, False)
    third, created3, _ = upsert_track(session, defaults={}, **kw)
    assert third is first
    assert not created3


def _keys(session):
    a = make_track(session, title="a")
    b = make_track(session, title="b")
    return a, b, key_text(track_key(a)), key_text(track_key(b))


def test_upsert_pair_newest_wins_never_older(session):
    _, _, ka, kb = _keys(session)
    assert upsert_pair(session, pair(ka, kb, DecisionKind.SAME, T2, DecisionOrigin.MCP)) is Upsert.CREATED
    # older: kept, row unchanged (ends given in the other order hit the same row)
    assert upsert_pair(session, pair(kb, ka, DecisionKind.DIFFERENT, T1, DecisionOrigin.MCP)) is Upsert.KEPT
    # equal: kept
    assert upsert_pair(session, pair(ka, kb, DecisionKind.DIFFERENT, T2, DecisionOrigin.MCP)) is Upsert.KEPT
    (row,) = load_pairs(session)
    assert (row.kind, row.decided_at) == (DecisionKind.SAME, T2)
    # strictly newer, other kind: replaced
    assert (
        upsert_pair(session, pair(kb, ka, DecisionKind.DIFFERENT, T3, DecisionOrigin.IMPORT))
        is Upsert.REPLACED
    )
    (row,) = load_pairs(session)
    assert (row.kind, row.decided_at, row.origin) == (DecisionKind.DIFFERENT, T3, DecisionOrigin.IMPORT)


def test_upsert_canon_newest_wins(session):
    _, _, ka, _ = _keys(session)
    assert upsert_canon(session, Canon(ka, T2, DecisionOrigin.MCP)) is Upsert.CREATED
    assert upsert_canon(session, Canon(ka, T1, DecisionOrigin.IMPORT)) is Upsert.KEPT
    assert upsert_canon(session, Canon(ka, T2, DecisionOrigin.IMPORT)) is Upsert.KEPT
    (row,) = load_canons(session)
    assert (row.decided_at, row.origin) == (T2, DecisionOrigin.MCP)
    assert upsert_canon(session, Canon(ka, T3, DecisionOrigin.IMPORT)) is Upsert.REPLACED
    (row,) = load_canons(session)
    assert (row.decided_at, row.origin) == (T3, DecisionOrigin.IMPORT)


def test_loaders_sort_in_python_by_key_text(session):
    ts = [make_track(session, title=t) for t in ("b", "C", "a", "B")]
    for x, y in pairwise(ts):
        add_pair(session, x, y)
    for t in ts:
        add_canon(session, t)
    pairs, canons = load_pairs(session), load_canons(session)
    assert pairs == sorted(pairs, key=lambda p: (p.a, p.b))
    assert canons == sorted(canons, key=lambda c: c.track)


def test_export_decisions_round_trips(session):
    a, b, _, _ = _keys(session)
    add_pair(session, a, b, DecisionKind.DIFFERENT)
    add_canon(session, a)
    upsert_verdict(session, _verdict(T1))
    upsert_reject(session, Reject(ALIAS, T1, DecisionOrigin.MCP))
    assert load_v3(export_decisions(session)) == load_decisions(session)
    assert (len(load_decisions(session).verdicts), len(load_decisions(session).rejects)) == (1, 1)


ALIAS = key_text(("Song", None, None))


def _verdict(at: datetime, verdict: Verdict = Verdict.WANTED) -> VerdictDecision:
    """A verdict on the alias `ALIAS` decided at `at`."""
    return VerdictDecision(VerdictTarget.ALIAS, ALIAS, verdict, None, at, DecisionOrigin.MCP)


def test_upsert_verdict_and_reject_newest_wins(session):
    """Strictly newer replaces; equal or older is kept, for verdicts and rejects alike."""
    assert upsert_verdict(session, _verdict(T2, Verdict.SKIP)) is Upsert.CREATED
    assert upsert_verdict(session, _verdict(T2, Verdict.WANTED)) is Upsert.KEPT
    assert upsert_verdict(session, _verdict(T1, Verdict.WANTED)) is Upsert.KEPT
    assert [v.verdict for v in load_verdicts(session)] == [Verdict.SKIP]
    assert upsert_verdict(session, _verdict(T3, Verdict.WANTED)) is Upsert.REPLACED
    assert [(v.verdict, v.decided_at) for v in load_verdicts(session)] == [(Verdict.WANTED, T3)]

    assert upsert_reject(session, Reject(ALIAS, T2, DecisionOrigin.IMPORT)) is Upsert.CREATED
    assert upsert_reject(session, Reject(ALIAS, T2, DecisionOrigin.MCP)) is Upsert.KEPT
    assert upsert_reject(session, Reject(ALIAS, T3, DecisionOrigin.MCP)) is Upsert.REPLACED
    assert load_rejects(session) == [Reject(ALIAS, T3, DecisionOrigin.MCP)]


def test_import_refuses_a_verdict_or_reject_listed_twice(session):
    with pytest.raises(ValueError, match="more than once"):
        import_decisions(session, [], [], [_verdict(T1), _verdict(T2)])
    with pytest.raises(ValueError, match="more than once"):
        import_decisions(session, [], [], [], [Reject(ALIAS, T1, DecisionOrigin.MCP)] * 2)
    assert load_verdicts(session) == [] and load_rejects(session) == []


def test_import_keeps_the_newer_of_a_bind_and_a_reject(session):
    """A file carrying a bind and a reject on one alias key leaves only the newer; on a tie, the reject."""
    track = key_text(("Song", "Band", "LP", "Band"))
    other = key_text(("Other", None, None))

    import_decisions(
        session,
        [],
        [],
        rejects=[Reject(ALIAS, T1, DecisionOrigin.IMPORT), Reject(other, T2, DecisionOrigin.IMPORT)],
        binds=[Bind(ALIAS, track, T2, DecisionOrigin.IMPORT), Bind(other, track, T2, DecisionOrigin.IMPORT)],
    )

    assert load_binds(session) == [Bind(ALIAS, track, T2, DecisionOrigin.IMPORT)]
    assert load_rejects(session) == [Reject(other, T2, DecisionOrigin.IMPORT)]


def test_upsert_bind_newest_wins_and_round_trips(session):
    """A strictly newer bind replaces the track; the v3 document reads back the same binds."""
    a, b = key_text(("A", None, None, None)), key_text(("B", None, None, None, "live"))
    assert upsert_bind(session, Bind(ALIAS, a, T2, DecisionOrigin.MCP)) is Upsert.CREATED
    assert upsert_bind(session, Bind(ALIAS, b, T2, DecisionOrigin.MCP)) is Upsert.KEPT
    assert upsert_bind(session, Bind(ALIAS, b, T3, DecisionOrigin.MCP)) is Upsert.REPLACED

    assert load_binds(session) == [Bind(ALIAS, b, T3, DecisionOrigin.MCP)]
    assert load_v3(export_decisions(session)).binds == load_binds(session)


def test_import_clamps_future_verdict_and_reject_times(session):
    future = datetime.now(UTC) + timedelta(days=30)

    import_decisions(session, [], [], [_verdict(future)], [Reject(ALIAS, future, DecisionOrigin.IMPORT)])

    assert load_verdicts(session)[0].decided_at < future
    assert load_rejects(session)[0].decided_at < future


def test_edit_time_is_after_a_stored_future_row():
    """An edit is the newest decision: 1 µs after a stored row from the future, else now."""
    future = datetime.now(UTC) + timedelta(days=1)
    assert edit_time(future) == future + timedelta(microseconds=1)
    assert T1 < edit_time(T1) <= datetime.now(UTC)
    assert edit_time(None) <= datetime.now(UTC)


def test_factory_default_times_are_past_and_increasing(session):
    a, b, _, _ = _keys(session)
    p = add_pair(session, a, b)
    c1, c2 = add_canon(session, a), add_canon(session, b)
    assert p.decided_at < c1.decided_at < c2.decided_at < datetime(2021, 1, 1, tzinfo=UTC)


def test_live_keys_maps_key_text_to_id(session):
    a, b, ka, kb = _keys(session)
    assert live_keys(session) == {ka: a.id, kb: b.id}


def test_resolve_library_sees_live_tracks(session):
    a, b, ka, _ = _keys(session)
    add_pair(session, a, b)
    dead = key_text(("nobody", None, None, None))
    lo, hi = sorted((ka, dead))
    session.add(
        PairDecision(key_a=lo, key_b=hi, kind=DecisionKind.SAME, decided_at=T1, origin=DecisionOrigin.MCP)
    )
    session.flush()
    res = resolve_library(session)
    assert res.components == [frozenset({a.id, b.id})]
    assert list(res.outcomes.values()).count(Outcome.DEAD) == 1


def test_models_have_canon_folded_default_false(session):
    t = make_track(session, title="f")
    session.refresh(t)
    assert t.canon_folded is False


def test_upsert_pair_rejects_unordered_pair(session):
    """A directly built Pair with a > b must not create a second row for the same unordered pair."""
    _, _, ka, kb = _keys(session)
    ordered = pair(ka, kb, DecisionKind.SAME, T1, DecisionOrigin.MCP)
    upsert_pair(session, ordered)
    backwards = Pair(ordered.b, ordered.a, DecisionKind.DIFFERENT, T3, DecisionOrigin.MCP)
    with pytest.raises(ValueError):
        upsert_pair(session, backwards)
    assert load_pairs(session) == [ordered]


# --- file-pair decisions (#18) ---


def test_upsert_file_pair_newest_wins_and_round_trips(session):
    """A file pair is keyed by its ordered hashes, newest wins, and it survives export → load."""
    f = file_pair("h2", "h1", DecisionKind.SAME, T1, DecisionOrigin.MCP)
    assert (f.a, f.b) == ("h1", "h2")
    assert upsert_file_pair(session, f) is Upsert.CREATED
    assert upsert_file_pair(session, replace(f, decided_at=T1)) is Upsert.KEPT
    newer = replace(f, decided_at=T2, origin=DecisionOrigin.IMPORT)
    assert upsert_file_pair(session, newer) is Upsert.REPLACED
    assert load_file_pairs(session) == [newer]
    assert load_v3(export_decisions(session)).file_pairs == load_file_pairs(session)


def test_file_pair_needs_two_different_hashes():
    """A file pair names two distinct, non-empty content hashes."""
    with pytest.raises(ValueError, match="two different files"):
        file_pair("h", "h", DecisionKind.SAME, T1, DecisionOrigin.MCP)
    with pytest.raises(ValueError, match="content hashes"):
        file_pair("", "h", DecisionKind.SAME, T1, DecisionOrigin.MCP)


def test_a_mirror_without_file_pairs_still_loads():
    """Documents written before file pairs existed have no such section: it reads as empty."""
    assert load_v3({"version": 3, "pairs": [], "canons": []}).file_pairs == []


def test_import_refuses_a_file_pair_listed_twice(session):
    """One file pair twice in one import is refused before anything is written."""
    f = file_pair("h1", "h2", DecisionKind.SAME, T1, DecisionOrigin.IMPORT)
    with pytest.raises(ValueError, match="a pair of files"):
        import_decisions(session, [], [], file_pairs=[f, f])
