"""Building player playlists from a source (#95): import once, mirrors, and what a sync then does.

docs/model.md *Playlist namespace* and *Mirror* are the spec. Sources are real `SourcePlaylist` rows;
Navidrome is the fake player of `test_playlist_names`. `_sync_all` is what `sync all` runs for playlists.
"""

import json
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path

import pytest
import test_playlist_names as names
from pydantic import SecretStr
from sqlalchemy import delete, select
from sqlalchemy.orm import Session
from test_playlist_names import (
    _copies,
    _copy,
    _nv_by_id,
    _nv_playlist,
    _nv_rename,
    _track,
    player,  # noqa: F401
)

from airdrome.cloud.sources import SourcePlaylist, SourcePlaylistTrack, SourceTrack
from airdrome.enums import DecisionOrigin, Source
from airdrome.models import Playlist, PlaylistMirror, Track, TrackFile, playlist_key
from airdrome.navidrome.models import Playlist as NVPlaylist, PlaylistTracks
from airdrome.normalize.dedup.store import export_decisions
from airdrome.playlists.adapter import PlaylistAdapter
from airdrome.playlists.build import BuildError, Built, import_playlists
from airdrome.playlists.copy import refresh
from airdrome.playlists.mirrors import (
    LOST,
    PREFIX,
    MirrorRun,
    RunState,
    add_mirrors,
    list_mirrors,
    remove_mirrors,
    run_mirrors,
)
from airdrome.subsonic.adapter import SubsonicAdapter
from airdrome.subsonic.client import SubsonicClient, SubsonicError
from tests.factories import import_file, make_track
from tests.subsonic_fake import PASSWORD, ROOT, FakeSubsonic, NavidromeStore


OLD, NEW = datetime(2026, 1, 1, tzinfo=UTC), datetime(2026, 6, 1, tzinfo=UTC)


def _source(
    session: Session,
    provider: Source,
    name: str,
    tracks: list[Track | None],
    *,
    modified: datetime | None = None,
) -> None:
    """Set `provider`'s playlist `name` to `tracks` (a None is a source track not landed yet)."""
    key = playlist_key(name)
    pl = session.scalars(select(SourcePlaylist).filter_by(provider=provider, source_id=key)).one_or_none()
    if pl is None:
        pl = SourcePlaylist(provider=provider, source_id=key, name=name, folder=False)
        session.add(pl)
        session.flush()
    pl.date_modified = modified
    session.execute(delete(SourcePlaylistTrack).where(SourcePlaylistTrack.playlist_id == pl.id))
    for pos, t in enumerate(tracks, start=1):
        sid = f"{provider.value}-{t.id}" if t is not None else f"{provider.value}-unlanded-{pos}"
        st = session.scalars(select(SourceTrack).filter_by(provider=provider, source_id=sid)).one_or_none()
        if st is None:
            st = SourceTrack(
                provider=provider,
                source_id=sid,
                title=t.title if t else "unlanded",
                track_id=t.id if t else None,
            )
            session.add(st)
            session.flush()
        session.add(SourcePlaylistTrack(playlist_id=pl.id, track_id=st.id, position=pos))
    session.flush()
    session.expire_all()


def _with_player[T](session: Session, fn: Callable[[PlaylistAdapter], T], *, dry_run: bool = False) -> T:
    """Run `fn` with the player opened the way this test run reaches it."""
    with names._PLAYER(session, dry_run) as adapter:
        return fn(adapter)


def _import(session: Session, service: str, *wanted: str, dry_run: bool = False) -> list[Built]:
    """`playlists import SERVICE NAME...`."""
    return _with_player(
        session, lambda a: import_playlists(session, a, service, wanted, dry_run=dry_run), dry_run=dry_run
    )


def _mirror(session: Session, service: str, *wanted: str) -> list[MirrorRun]:
    """`playlists mirror SERVICE NAME...`."""
    rows = add_mirrors(session, service, list(wanted))
    return _with_player(session, lambda a: run_mirrors(session, a, rows))


def _run(session: Session, *, dry_run: bool = False) -> list[MirrorRun]:
    """One run of every mirror."""
    return _with_player(
        session, lambda a: run_mirrors(session, a, list_mirrors(session), dry_run=dry_run), dry_run=dry_run
    )


def _sync_all(session: Session, *, dry_run: bool = False) -> list[MirrorRun]:
    """`sync all`: every mirror, then the copy."""

    def go(adapter: PlaylistAdapter) -> list[MirrorRun]:
        """Both halves through one adapter, as the command does."""
        runs = run_mirrors(session, adapter, list_mirrors(session), dry_run=dry_run)
        refresh(session, adapter)
        return runs

    return _with_player(session, go, dry_run=dry_run)


def _nv_set(nvs: Session, pid: str, titles: str) -> None:
    """The owner sets a Navidrome playlist's list by hand (one letter a track)."""
    nvs.execute(delete(PlaylistTracks).where(PlaylistTracks.playlist_id == pid))
    for i, title in enumerate(titles, start=1):
        nvs.add(PlaylistTracks(id=i, playlist_id=pid, media_file_id=f"mf-{title}"))
    nvs.commit()


def _nv_delete(nvs: Session, pid: str) -> None:
    """The owner deletes a Navidrome playlist."""
    nvs.execute(delete(PlaylistTracks).where(PlaylistTracks.playlist_id == pid))
    nvs.execute(delete(NVPlaylist).where(NVPlaylist.id == pid))
    nvs.commit()


def _titles(nvs: Session) -> dict[str, str]:
    """Every Navidrome playlist by id as "name: titles"."""
    return {
        pid: f"{name}: {''.join(mf.removeprefix('mf-') for mf in songs)}"
        for pid, (name, songs) in _nv_by_id(nvs).items()
    }


def _id(made: Built | MirrorRun) -> str:
    """The player's id of the playlist a build or a mirror's run made."""
    built = made.built if isinstance(made, MirrorRun) else made
    assert built is not None and built.player_id is not None
    return built.player_id


def _states(runs: list[MirrorRun]) -> list[RunState]:
    """How each run went."""
    return [r.state for r in runs]


# ── once ───────────────────────────────────────────────────────────────────────


def test_import_once_leaves_an_ordinary_playlist(session, nv):
    """The player holds the source's list; the owner's edits there stay, and nothing tracks the source."""
    a, b, c = (_track(session, nv, t) for t in "ABC")
    _source(session, Source.SPOTIFY, "Road", [b, a])

    [built] = _import(session, "spotify", "road ")
    assert (built.name, built.created, built.songs, built.no_song) == ("Road", True, 2, ())
    assert _titles(nv) == {_id(built): "Road: BA"}
    assert list_mirrors(session) == []

    _nv_set(nv, _id(built), "CB")
    _source(session, Source.SPOTIFY, "Road", [a, b, c])
    _sync_all(session)

    assert _titles(nv) == {_id(built): "Road: CB"}
    assert _copies(session) == {_id(built): ("Road", [c.id, b.id])}


def test_a_track_removed_from_an_imported_playlist_is_not_brought_back(session, nv):
    """The owner removes C from an imported playlist; the source still lists it: a sync leaves it out."""
    a, c = _track(session, nv, "A"), _track(session, nv, "C")
    _source(session, Source.SPOTIFY, "Road", [a, c])
    [built] = _import(session, "spotify", "Road")

    _nv_set(nv, _id(built), "A")
    _sync_all(session)

    assert _titles(nv) == {_id(built): "Road: A"}


def test_import_into_a_taken_name_is_refused(session, nv):
    """A name the player has (any case) refuses the whole call, before any write: a second import too."""
    a, b = _track(session, nv, "A"), _track(session, nv, "B")
    _source(session, Source.SPOTIFY, "Free", [a])
    _source(session, Source.SPOTIFY, "Road", [a, b])
    _nv_playlist(nv, "own", "ROAD", ["B"])

    with pytest.raises(BuildError, match="already has a playlist named 'ROAD'"):
        _import(session, "spotify", "Free", "Road")
    assert _titles(nv) == {"own": "ROAD: B"}

    _import(session, "spotify", "Free")
    with pytest.raises(BuildError, match="already has a playlist named 'Free'"):
        _import(session, "spotify", "Free")


def test_import_once_waits_too_and_writes_nothing(session, nv):
    """A source track not landed yet refuses the import, naming `land`; after it the import goes through."""
    a, b = _track(session, nv, "A"), _track(session, nv, "B")
    _source(session, Source.SPOTIFY, "Road", [a, None])

    with pytest.raises(BuildError, match=r"1 of its 2 track\(s\) not landed yet"):
        _import(session, "spotify", "Road")
    assert _titles(nv) == {}

    session.scalars(select(SourceTrack).filter_by(source_id="spotify-unlanded-2")).one().track_id = b.id
    session.flush()
    [built] = _import(session, "spotify", "Road")
    assert _titles(nv) == {_id(built): "Road: AB"}


def test_a_new_playlist_with_no_song_is_not_made(session, nv):
    """None of its tracks has a file: no empty playlist in the player, once or as a mirror."""
    _source(session, Source.SPOTIFY, "Road", [make_track(session, "wanted")])

    with pytest.raises(BuildError, match="no song for any of the 1 track"):
        _import(session, "spotify", "Road")
    [run] = _mirror(session, "spotify", "Road")

    assert run.state is RunState.STUCK and "no song for any" in run.reason
    assert _titles(nv) == {}


def test_a_player_with_no_songs_empties_no_mirror(session, nv):
    """The player lost sight of the library (not mounted, not scanned): the mirror is stuck and keeps its
    list. Only a source that is empty itself empties it."""
    a = _track(session, nv, "A")
    _source(session, Source.SPOTIFY, "Road", [a])
    [run] = _mirror(session, "spotify", "Road")
    file = session.scalars(select(TrackFile).filter_by(track_id=a.id)).one()
    file.is_main = False
    session.flush()
    session.expire_all()

    [stuck] = _sync_all(session)
    assert stuck.state is RunState.STUCK and "no song for any" in stuck.reason
    assert _titles(nv) == {_id(run): "🛬 Road: A"}

    _source(session, Source.SPOTIFY, "Road", [])
    assert _states(_run(session)) == [RunState.BUILT]
    assert _titles(nv) == {_id(run): "🛬 Road: "}


# ── the build ──────────────────────────────────────────────────────────────────


def test_a_build_is_one_whole_list_write(session, nv):
    """Through the API: making a playlist, and rewriting it, is one `createPlaylist` each; no change, none."""
    a, b = _track(session, nv, "A"), _track(session, nv, "B")
    _source(session, Source.SPOTIFY, "Road", [a, b])
    with FakeSubsonic(NavidromeStore(nv.get_bind())).serve() as fake:
        client = SubsonicClient(fake.url, "owner", SecretStr(PASSWORD))
        rows = add_mirrors(session, "spotify", ["Road"])
        with SubsonicAdapter(session, client, ROOT) as adapter:
            run_mirrors(session, adapter, rows)
            assert fake.writes == ["createPlaylist"]
            run_mirrors(session, adapter, rows)
            assert fake.writes == ["createPlaylist"]
            _source(session, Source.SPOTIFY, "Road", [b, a])
            run_mirrors(session, adapter, rows)
            assert fake.writes == ["createPlaylist"] * 2


def test_the_sync_after_a_build_changes_nothing(session, nv):
    """A build leaves airdrome's copy equal to the player's list, tracks with no song left out."""
    a, b = _track(session, nv, "A"), _track(session, nv, "B")
    fileless = make_track(session, "wanted")
    _source(session, Source.SPOTIFY, "Road", [b, fileless, a])
    [once] = _import(session, "spotify", "Road")
    [run] = _mirror(session, "spotify", "Road")
    before = _titles(nv)
    assert before == {_id(once): "Road: BA", _id(run): f"{PREFIX}Road: BA"}

    done = _with_player(session, lambda adapter: refresh(session, adapter))

    assert (done.total, done.touched) == (2, 0)
    assert _titles(nv) == before
    assert {tuple(ids) for _, ids in _copies(session).values()} == {(b.id, a.id)}


def test_a_track_with_no_song_is_left_out_and_a_mirror_takes_it_later(session, nv):
    """A track whose file arrives after the build comes into the mirror at its place, not into the import."""
    a, c = _track(session, nv, "A"), _track(session, nv, "C")
    late = make_track(session, "B")
    _source(session, Source.SPOTIFY, "Road", [a, late, c])
    [once] = _import(session, "spotify", "Road")
    [run] = _mirror(session, "spotify", "Road")
    assert once.no_song == run.built.no_song == (late.id,)

    donor = _track(session, nv, "B2")  # the player's song of the file `late` gets now
    session.scalars(select(TrackFile).filter_by(track_id=donor.id)).one().track_id = late.id
    session.flush()
    session.expire_all()
    _sync_all(session)

    after = _nv_by_id(nv)
    assert after[_id(once)][1] == ["mf-A", "mf-C"]
    assert after[_id(run)][1] == ["mf-A", "mf-B2", "mf-C"]


def test_two_twins_in_one_source_play_once(session, nv):
    """Two entries of one group resolve to one canon, listed once at the first place."""
    a, b = _track(session, nv, "A"), _track(session, nv, "B")
    twin = make_track(session, "A (single)", canon_id=a.id)
    _source(session, Source.SPOTIFY, "Road", [twin, b, a])
    [built] = _import(session, "spotify", "Road")
    assert _titles(nv) == {_id(built): "Road: AB"}


def test_a_dry_run_writes_nothing_anywhere(session, nv):
    """`-n` says what a run would do; the player, the copies and the mirrors stay as they were."""
    a, b = _track(session, nv, "A"), _track(session, nv, "B")
    _source(session, Source.SPOTIFY, "New", [a])
    _source(session, Source.SPOTIFY, "Kept", [a])
    [kept] = _mirror(session, "spotify", "Kept")
    _source(session, Source.SPOTIFY, "Kept", [a, b])
    [new] = add_mirrors(session, "spotify", ["New"])
    before = _titles(nv), _copies(session)

    runs = _sync_all(session, dry_run=True)
    [once] = _import(session, "spotify", "New", dry_run=True)

    assert [(r.name, r.state, r.built.created) for r in runs] == [
        ("Kept", RunState.BUILT, False),
        ("New", RunState.BUILT, True),
    ]
    assert (once.name, once.player_id) == ("New", None)
    assert (_titles(nv), _copies(session)) == before
    assert (new.player_id, kept.built.songs) == (None, 1)

    _nv_delete(nv, _id(kept))
    assert _states(_run(session, dry_run=True)) == [RunState.ENDED, RunState.BUILT]
    assert len(list_mirrors(session)) == 2


# ── mirrors ────────────────────────────────────────────────────────────────────


def test_a_mirror_makes_its_own_playlist_beside_the_owners(session, nv):
    """The owner has a "Liked" of their own: the mirror makes "🛬 Liked" and leaves theirs."""
    a, b = _track(session, nv, "A"), _track(session, nv, "B")
    _nv_playlist(nv, "own", "Liked", ["B"])
    _sync_all(session)
    _source(session, Source.SPOTIFY, "Liked", [a, b])

    [run] = _mirror(session, "spotify", "Liked")
    assert (run.state, run.built.name, run.built.created) == (RunState.BUILT, "🛬 Liked", True)
    for _ in range(2):
        assert _titles(nv) == {"own": "Liked: B", _id(run): "🛬 Liked: AB"}
        assert _states(_sync_all(session)) == [RunState.UNCHANGED]


def test_a_mirror_takes_removals_and_order_from_the_source(session, nv):
    """The playlist becomes exactly the source's tracks, in its order."""
    a, b, c = (_track(session, nv, t) for t in "ABC")
    _source(session, Source.SPOTIFY, "Curated", [a, b, c])
    [run] = _mirror(session, "spotify", "Curated")

    _source(session, Source.SPOTIFY, "Curated", [c, a])
    _run(session)

    assert _titles(nv) == {_id(run): "🛬 Curated: CA"}
    assert _copies(session)[_id(run)][1] == [c.id, a.id]


@pytest.mark.parametrize("synced_between", [False, True], ids=["run", "sync navidrome, then run"])
def test_a_run_overwrites_the_owners_edits(session, nv, synced_between):
    """A removal, an addition, a reorder and a song airdrome does not index are all undone by the next run,
    also when a `sync navidrome` took the edits into airdrome's copy first."""
    a, c, _x = _track(session, nv, "A"), _track(session, nv, "C"), _track(session, nv, "X")
    _source(session, Source.SPOTIFY, "Curated", [c, a])
    [run] = _mirror(session, "spotify", "Curated")
    foreign = _track(session, nv, "Z")
    session.execute(delete(TrackFile).where(TrackFile.track_id == foreign.id))
    session.expire_all()

    for edit in ("AXZ", "AC"):
        _nv_set(nv, _id(run), edit)
        if synced_between:
            _with_player(session, lambda adapter: refresh(session, adapter))
        assert _states(_sync_all(session)) == [RunState.BUILT]
        assert _titles(nv) == {_id(run): "🛬 Curated: CA"}
        assert _copies(session)[_id(run)][1] == [c.id, a.id]


def test_a_renamed_mirror_is_still_rewritten(session, nv):
    """Renamed in Navidrome, the mirror keeps the owner's name and the source's tracks; a playlist that now
    has its old name is left alone."""
    a, b = _track(session, nv, "A"), _track(session, nv, "B")
    _source(session, Source.SPOTIFY, "Curated", [a])
    [run] = _mirror(session, "spotify", "Curated")
    pid = _id(run)
    _nv_rename(nv, pid, "Best")
    _nv_playlist(nv, "own", "🛬 Curated", ["B"])
    _source(session, Source.SPOTIFY, "Curated", [a, b])

    _sync_all(session)

    assert _titles(nv) == {pid: "Best: AB", "own": "🛬 Curated: B"}
    assert _copies(session)[pid][0] == "Best"


@pytest.mark.parametrize("synced_between", [False, True])
def test_a_mirror_deleted_in_the_player_ends_and_takes_no_other_playlist(session, nv, synced_between):
    """The hole #93 left: a mirror renamed, then deleted, while playlists of the owner's have the source's
    name and the mirror's. The mirror ends; theirs are untouched and nothing comes back."""
    a, b = _track(session, nv, "A"), _track(session, nv, "B")
    _source(session, Source.SPOTIFY, "Curated", [a])
    [run] = _mirror(session, "spotify", "Curated")
    _nv_rename(nv, _id(run), "Best")
    _nv_playlist(nv, "own1", "Curated", ["B"])
    _nv_playlist(nv, "own2", "🛬 Curated", ["B"])
    if synced_between:
        _sync_all(session)
    _nv_delete(nv, _id(run))

    assert _states(_sync_all(session)) == [RunState.ENDED]
    assert _sync_all(session) == []
    assert _titles(nv) == {"own1": "Curated: B", "own2": "🛬 Curated: B"}
    assert _copies(session) == {"own1": ("Curated", [b.id]), "own2": ("🛬 Curated", [b.id])}


def test_a_player_that_lost_its_playlists_ends_no_mirror(session, nv):
    """A new player database has none of them: the mirror is stuck, not ended, until the owner replaces the
    copy; then its playlist is one that was deleted."""
    a = _track(session, nv, "A")
    _source(session, Source.SPOTIFY, "Curated", [a])
    [run] = _mirror(session, "spotify", "Curated")
    for pid in ("own1", "own2"):
        _nv_playlist(nv, pid, pid, ["A"])
    _sync_all(session)
    for pid in (_id(run), "own1", "own2"):
        _nv_delete(nv, pid)

    [stuck] = _sync_all(session)

    assert (stuck.state, stuck.reason) == (RunState.STUCK, LOST)
    assert [m.player_id for m in list_mirrors(session)] == [_id(run)]
    assert len(_copies(session)) == 3

    _with_player(session, lambda adapter: refresh(session, adapter, replace=True))
    assert _states(_sync_all(session)) == [RunState.ENDED]


def test_mirrors_deleted_one_by_one_each_end_with_no_sync_between(session, nv):
    """The schedule runs only the mirrors: an ended one takes its copy along, or the next deletion would look
    like a player that lost its playlists."""
    a = _track(session, nv, "A")
    for name in ("One", "Two"):
        _source(session, Source.SPOTIFY, name, [a])
    for run in _mirror(session, "spotify", "One", "Two"):
        _nv_delete(nv, _id(run))
        states = _states(_with_player(session, lambda ad: run_mirrors(session, ad, list_mirrors(session))))
        assert RunState.ENDED in states and RunState.STUCK not in states
    assert (list_mirrors(session), _copies(session)) == ([], {})


def test_an_unreachable_player_ends_no_mirror(session, nv):
    """The player answering an error is not a deletion: the run fails and the mirror stays."""
    a = _track(session, nv, "A")
    _source(session, Source.SPOTIFY, "Curated", [a])
    with FakeSubsonic(NavidromeStore(nv.get_bind())).serve() as fake:
        client = SubsonicClient(fake.url, "owner", SecretStr(PASSWORD))
        with SubsonicAdapter(session, client, ROOT) as adapter:
            [run] = run_mirrors(session, adapter, add_mirrors(session, "spotify", ["Curated"]))
            client.base = "http://127.0.0.1:1"
            with pytest.raises(SubsonicError, match="cannot reach"):
                run_mirrors(session, adapter, list_mirrors(session))
    assert [m.player_id for m in list_mirrors(session)] == [_id(run)]


def test_a_mirror_waits_while_a_source_track_is_not_landed(session, nv):
    """A partly landed source leaves the playlist as it is (no wipe before `land`)."""
    a, b = _track(session, nv, "A"), _track(session, nv, "B")
    _source(session, Source.SPOTIFY, "Curated", [a, b])
    [run] = _mirror(session, "spotify", "Curated")

    _source(session, Source.SPOTIFY, "Curated", [None, b])
    [waiting] = _sync_all(session)

    assert waiting.state is RunState.STUCK and "not landed yet" in waiting.reason
    assert _titles(nv) == {_id(run): "🛬 Curated: AB"}


def test_one_stuck_mirror_does_not_stop_the_others(session, nv):
    """Waiting, a taken name, gone from the export: each is reported, stays, and the last one is built."""
    a = _track(session, nv, "A")
    for name in ("Gone", "Taken", "Waits", "Works"):
        _source(session, Source.SPOTIFY, name, [a] if name != "Waits" else [None])
    _nv_playlist(nv, "own", "🛬 taken", [])
    add_mirrors(session, "spotify", ["Gone", "Taken", "Waits", "Works"])
    session.execute(delete(SourcePlaylist).where(SourcePlaylist.name == "Gone"))

    runs = _run(session)

    assert [(r.name, r.state) for r in runs] == [
        ("Gone", RunState.STUCK),
        ("Taken", RunState.STUCK),
        ("Waits", RunState.STUCK),
        ("Works", RunState.BUILT),
    ]
    reasons = ("not in the imported export", "already has a playlist named", "not landed yet")
    assert all(part in r.reason for part, r in zip(reasons, runs, strict=False))
    assert len(list_mirrors(session)) == 4
    assert _titles(nv) == {"own": "🛬 taken: ", _id(runs[-1]): "🛬 Works: A"}


@pytest.mark.parametrize(
    ("newer", "older"), [(Source.APPLE_XML, Source.APPLE_MS), (Source.APPLE_MS, Source.APPLE_XML)]
)
def test_apple_mirror_drops_a_track_the_newest_export_dropped(session, nv, newer, older):
    """#43: a build reads the newest Apple copy only: neither a track nor an unlanded one of the older
    export matters."""
    a, x = _track(session, nv, "A"), _track(session, nv, "X")
    _source(session, older, "Chill", [a, x, None], modified=OLD)
    _source(session, newer, "Chill", [a, x], modified=NEW)
    [run] = _mirror(session, "apple", "Chill")
    assert _titles(nv) == {_id(run): "🛬 Chill: AX"}

    _source(session, newer, "Chill", [a], modified=NEW)
    _run(session)

    assert _titles(nv) == {_id(run): "🛬 Chill: A"}


# ── picking ────────────────────────────────────────────────────────────────────


def test_a_playlist_not_picked_is_ignored(session, nv):
    """No pick, no playlist: a sync reads only mirrored playlists."""
    _source(session, Source.SPOTIFY, "Ignored", [_track(session, nv, "A")])
    assert _sync_all(session) == []
    assert _titles(nv) == {}
    assert session.scalars(select(Playlist)).all() == []


def test_unknown_names_fail_before_writing(session, nv):
    """One unknown name refuses the whole pick: nothing imported, nothing mirrored."""
    _source(session, Source.SPOTIFY, "Known", [_track(session, nv, "A")])

    with pytest.raises(BuildError, match="Nope"):
        _import(session, "spotify", "Known", "Nope")
    with pytest.raises(BuildError, match="Nope"):
        add_mirrors(session, "spotify", ["Known", "Nope"])
    with pytest.raises(BuildError, match="not mirrored from spotify: 'Known'"):
        remove_mirrors(session, "spotify", ["Known"])
    with pytest.raises(BuildError, match="unknown service"):
        _import(session, "lastfm", "Known")

    assert _titles(nv) == {}
    assert list_mirrors(session) == []


def test_one_mirror_per_name(session):
    """A name is mirrored from one service; mirroring it again there changes nothing."""
    a = make_track(session, "a")
    _source(session, Source.SPOTIFY, "Mix", [a])
    _source(session, Source.APPLE_XML, "Mix", [a])
    [first] = add_mirrors(session, "spotify", ["Mix"])

    with pytest.raises(BuildError, match="already mirrored from spotify"):
        add_mirrors(session, "apple", ["Mix"])
    assert add_mirrors(session, "spotify", ["mix"]) == [first]


def test_unmirror_keeps_the_playlist(session, nv):
    """Unmirror only ends the rule: the playlist is the owner's, edits and all."""
    a, b = _track(session, nv, "A"), _track(session, nv, "B")
    _source(session, Source.SPOTIFY, "Curated", [a, b])
    [run] = _mirror(session, "spotify", "Curated")

    assert remove_mirrors(session, "spotify", ["curated"]) == ["Curated"]
    _nv_set(nv, _id(run), "B")
    _sync_all(session)

    assert _titles(nv) == {_id(run): "🛬 Curated: B"}


# ── the decisions document ─────────────────────────────────────────────────────


def test_a_decisions_file_brings_mirrors_and_keeps_the_playlist_one_has(session, tmp_path: Path):
    """An archived file from before #95 still reads: each follow, whatever its mode, is a mirror, its seen
    sets are ignored, and a mirror already there keeps its playlist in the player."""
    at = "2026-01-01T00:00:00+00:00"
    entry = {"service": "apple", "decided_at": at, "origin": "cli"}
    follows = [
        {**entry, "playlist": "Chill", "mode": "mirror"},
        {**entry, "playlist": "Inbox", "mode": "new_only"},
    ]
    seen = [{"service": "apple", "playlist": "chill", "tracks": [["apple_xml", "PID-1"]]}]
    file = tmp_path / "decisions.json"
    file.write_text(json.dumps({"version": 3, "follows": follows, "seen": seen}))
    session.add(
        PlaylistMirror(
            service="apple",
            name_key="chill",
            name="chill",
            player_id="p1",
            decided_at=datetime(2025, 1, 1, tzinfo=UTC),
            origin=DecisionOrigin.CLI,
        )
    )
    session.flush()

    counts = import_file(session, file)

    assert (counts.created, counts.replaced) == (1, 1)
    assert [(m.name, m.player_id) for m in list_mirrors(session)] == [("Chill", "p1"), ("Inbox", None)]
    doc = export_decisions(session)
    assert doc["follows"] == [{**entry, "playlist": "Chill"}, {**entry, "playlist": "Inbox"}]
    assert "seen" not in doc


def test_a_mirror_whose_copy_is_gone_gets_it_back(session, nv):
    """The copy is only a copy: rebuilt from nothing, the mirror still finds its playlist by its id."""
    a = _track(session, nv, "A")
    _source(session, Source.SPOTIFY, "Curated", [a])
    [run] = _mirror(session, "spotify", "Curated")
    session.execute(delete(Playlist))
    session.expire_all()

    assert _states(_run(session)) == [RunState.UNCHANGED]
    assert _copies(session) == {_id(run): ("🛬 Curated", [a.id])}


def test_the_copy_of_the_mirrors_playlist_is_reused(session, nv):
    """A copy the player's playlist already has (pulled in by a sync) is the one the run sets."""
    a, b = _track(session, nv, "A"), _track(session, nv, "B")
    _source(session, Source.SPOTIFY, "Curated", [a, b])
    [mirror] = add_mirrors(session, "spotify", ["Curated"])
    _nv_playlist(nv, "p1", "🛬 Curated", ["B"])
    _copy(session, "p1", "🛬 Curated", [b])
    mirror.player_id = "p1"
    session.flush()

    assert _states(_run(session)) == [RunState.BUILT]
    assert _copies(session) == {"p1": ("🛬 Curated", [a.id, b.id])}
