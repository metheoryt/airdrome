"""Every owner decision survives a rebuild, through the real `land` and `dedup` commands.

The rebuild is simulated inside the test transaction: every table but the decision tables is emptied (a
migration may drop and refill the projection; here the evidence goes too and comes back by the same raw
imports), and `land` / `dedup` run through the CLI callback as in production. No decisions file is
written or read on the way (#84).
"""

import json
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy import func, select
from sqlalchemy.orm import Session
from typer.testing import CliRunner

from airdrome.cloud.apple.xml_library import do_import_tracks
from airdrome.conf import settings
from airdrome.enums import BindMethod, DecisionOrigin, Source, Verdict, VerdictTarget
from airdrome.library.edits import bind_aliases, mark_same, reject_aliases
from airdrome.models import Track, TrackAlias, TrackAliasScrobble, TrackPlay
from airdrome.normalize.dedup.decisions import Decisions, Reject, VerdictDecision, dump_v3, key_text
from airdrome.normalize.dedup.mirror import write_mirror
from airdrome.normalize.dedup.store import export_decisions
from airdrome.terminal.app import app
from airdrome.wanted.lists import wanted_library, wanted_scrobbled
from airdrome.wanted.verdicts import set_alias_verdict, set_track_verdict
from tests.factories import wipe_all_but_decisions
from tests.test_apple_ingest import _track_data


runner = CliRunner()
T0 = datetime(2022, 3, 1, tzinfo=UTC)


@pytest.fixture()
def cli(session: Session, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Callable[..., str]:
    """Run the CLI on the test session, decisions file path under `tmp_path`; fail on a non-zero exit."""
    monkeypatch.setattr("airdrome.terminal.app.upgrade_to_head", lambda: None)
    monkeypatch.setattr("airdrome.terminal.app.Session", lambda *a, **k: session)
    monkeypatch.setattr(settings, "decisions_filepath", tmp_path / ".airdrome" / "decisions.json")

    def run(*args: str) -> str:
        result = runner.invoke(app, list(args))
        assert result.exit_code == 0, result.output
        return result.output

    return run


def _alias(s: Session, title: str, artist: str, album: str | None, first_day: int, n: int = 3) -> None:
    """An imported alias with `n` scrobbles on distinct days (scrobble dates are unique)."""
    a = TrackAlias(title=title, artist=artist, album=album)
    s.add(a)
    s.flush()
    for i in range(n):
        s.add(
            TrackAliasScrobble(alias_id=a.id, date=T0 + timedelta(days=first_day + i), platform=Source.LASTFM)
        )


def _import(s: Session) -> None:
    """The raw rows `import` leaves: two library tracks (no files) and three scrobbled aliases."""
    tracks = [
        _track_data(name="Song", artist="Band", album="Album", album_artist="Band"),
        _track_data(name="Song (Live)", artist="Band", album="Live", album_artist="Band"),
    ]
    do_import_tracks(s, {str(d["Track ID"]): d for d in tracks})
    _alias(s, "Song", "Band", "Album", first_day=0)  # matched to "Song" by `land`, then rejected
    _alias(s, "Song (Live)", "Band", "Live", first_day=10)  # matched to the live track
    _alias(s, "Nothing Like It", "Nobody", None, first_day=20)  # matches nothing; gets an alias verdict
    s.flush()


def _wipe(s: Session) -> None:
    """Stand in for a rebuild: every row gone but the owner's decisions."""
    wipe_all_but_decisions(s)
    s.commit()


def _decisions(s: Session) -> dict:
    """The decision tables as the v3 document `export_decisions` builds, read back as JSON would."""
    return json.loads(json.dumps(export_decisions(s)))


def _track(s: Session, title: str) -> Track:
    return s.scalars(select(Track).where(Track.title == title)).one()


def _alias_row(s: Session, title: str) -> TrackAlias:
    return s.scalars(select(TrackAlias).where(TrackAlias.title == title)).one()


def _plays_of(s: Session, alias: TrackAlias) -> int:
    """`TrackPlay` rows copied from `alias`'s scrobbles."""
    sids = select(TrackAliasScrobble.id).where(TrackAliasScrobble.alias_id == alias.id)
    n = s.scalar(select(func.count()).select_from(TrackPlay).where(TrackPlay.source_scrobble_id.in_(sids)))
    return n or 0


def _skipped_library_roots(s: Session) -> set[int | None]:
    return {r.track_id for r in wanted_library(s, verdict=Verdict.SKIP).rows}


def _unmatched_verdicts(s: Session) -> dict[str | None, Verdict | None]:
    return {r.title: r.verdict for r in wanted_scrobbled(s).rows if r.kind == "unmatched"}


def test_every_decision_survives_a_rebuild(cli, session) -> None:
    """Pairs, a track verdict on a twin's group, an alias verdict and a reject → rebuild → land → dedup."""
    _import(session)
    cli("land")
    cli("dedup")
    song, live = _track(session, "Song"), _track(session, "Song (Live)")
    bound = _alias_row(session, "Song")
    assert bound.track_id == song.id and _plays_of(session, bound) == 3

    canon = mark_same(session, song.id, live.id)
    twin = live if canon.id == song.id else song
    set_track_verdict(session, twin.id, Verdict.SKIP)  # given on the twin, stored on the canon's key
    set_alias_verdict(session, [_alias_row(session, "Nothing Like It").id], Verdict.WANTED)
    reject_aliases(session, [bound.id])
    session.commit()
    assert _skipped_library_roots(session) == {canon.id}
    canon_title = canon.title

    doc = _decisions(session)
    assert [len(doc[k]) for k in ("pairs", "canons", "verdicts", "rejects")] == [1, 0, 2, 1]

    _wipe(session)
    _import(session)
    cli("land")
    cli("dedup")

    song, live = _track(session, "Song"), _track(session, "Song (Live)")
    canon = _track(session, canon_title)
    assert {song.canon_id, live.canon_id} == {None, canon.id}  # the pair joined them again
    assert _skipped_library_roots(session) == {canon.id}
    assert _unmatched_verdicts(session)["Nothing Like It"] == Verdict.WANTED
    rejected = _alias_row(session, "Song")
    assert rejected.track_id is None
    assert _plays_of(session, rejected) == 0
    assert _alias_row(session, "Song (Live)").track_id is not None  # matching still works around it
    assert _decisions(session) == doc  # land and dedup changed no decision
    assert not settings.decisions_file.parent.exists()  # and nothing wrote a decisions file


def test_an_alias_bind_survives_a_rebuild(cli, session) -> None:
    """A hand bind against the ladder's own pick → rebuild → land → dedup: bound as the owner said."""
    _import(session)
    cli("land")
    cli("dedup")
    song, live = _track(session, "Song"), _track(session, "Song (Live)")
    alias = _alias_row(session, "Song (Live)")
    assert alias.track_id == live.id  # the ladder's exact match, which the owner overrules

    bind_aliases(session, [alias.id], song.id)
    session.commit()
    doc = _decisions(session)
    assert [b["alias"] for b in doc["binds"]] == [["Song (Live)", "Band", "Live"]]

    _wipe(session)
    _import(session)
    cli("land")
    cli("dedup")

    song, alias = _track(session, "Song"), _alias_row(session, "Song (Live)")
    assert (alias.track_id, alias.match_method) == (song.id, BindMethod.MANUAL)
    assert _plays_of(session, alias) == 3
    assert {p.track_id for p in session.scalars(select(TrackPlay))} >= {song.id}
    assert _decisions(session) == doc


def test_a_decisions_file_imported_before_land_holds(cli, session, tmp_path) -> None:
    """Empty DB + `dedup-import` of a v3 file → import, land: the rejected alias is never bound, its plays
    never copied — what README *Recreating the database* tells the owner to do with an archived file."""
    archived = tmp_path / "archived.json"
    write_mirror(
        dump_v3(
            Decisions(
                verdicts=[
                    VerdictDecision(
                        VerdictTarget.ALIAS,
                        key_text(("Nothing Like It", "Nobody", None)),
                        Verdict.SKIP,
                        "not mine",
                        T0,
                        DecisionOrigin.MIGRATED,
                    ),
                    VerdictDecision(
                        VerdictTarget.TRACK,
                        key_text(("Song (Live)", "Band", "Live", "Band")),
                        Verdict.WANTED,
                        None,
                        T0,
                        DecisionOrigin.MIGRATED,
                    ),
                ],
                rejects=[Reject(key_text(("Song", "Band", "Album")), T0, DecisionOrigin.MIGRATED)],
            )
        ),
        archived,
    )
    cli("dedup-import", str(archived))
    _import(session)

    cli("land")

    rejected = _alias_row(session, "Song")
    assert rejected.track_id is None
    assert _plays_of(session, rejected) == 0
    live = _track(session, "Song (Live)")
    assert {r.track_id: r.verdict for r in wanted_library(session).rows}[live.id] == Verdict.WANTED
    assert _unmatched_verdicts(session).get("Nothing Like It") is None  # SKIP: hidden by default
    skipped = {r.title: r.verdict for r in wanted_scrobbled(session, verdict=Verdict.SKIP).rows}
    assert skipped == {"Nothing Like It": Verdict.SKIP}
