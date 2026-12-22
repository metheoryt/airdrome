"""The migrations are the only way the schema changes (#84): they build the models' schema, in one line.

The rest of the suite builds its schema with `create_all`, so without these tests a model change with
no revision, or a revision edited after a database applied it, passes every other test and breaks
only the live database (#88 did the second: the live DB stayed stamped at head without `aliasbind`).
"""

import hashlib
import json
from collections.abc import Iterator
from pathlib import Path

import pytest
from alembic.autogenerate import compare_metadata
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy import Engine, create_engine, text
from sqlalchemy.orm import Session

from airdrome.cloud.apple.xml_library import do_import_tracks
from airdrome.conf import settings
from airdrome.migrations import build_config
from airdrome.models import AirdromeBase
from alembic import command
from tests.test_apple_ingest import _track_data

from factories import scratch_name


VERSIONS = Path(__file__).resolve().parent.parent / "alembic" / "versions"

# Every revision file as it was when it shipped. A revision a database has applied is never edited:
# a change goes into a new revision on top. Adding a revision means adding its line here.
SHIPPED = {
    "2026_12_01_initial_schema.py": "7000aaaf391b689dda90566cabbfe728d320f01b3272f834d58e3471ebf08e0c",
    "2026_12_21_alias_bind.py": "3b11fde171b58ed2ea6bdf2d1ba757ec0259258a06b04e6363684c7451ae1c72",
    "2026_12_22_playlist_source_key.py": "c99cb0e98a089b2c29d8b32736beb4d58e24dc2ce61c61d1cbb3ffc302146070",
    "2026_12_22_playlist_copies.py": "38c830a6199648a17dff56e5c807d8914afece12752a12bf57e3a1bb3b27abf8",
    "2026_12_22_playlist_mirror.py": "4a3787217c7c3d97acff5703d3de445838b79dc6baea2d6d504202a775d83b97",
    "2026_12_22_playlist_player_copy.py": "cbede714350ef037ae83fd39687f6104c73c46d0e641c1c8fa9a25f3e5925f2b",
    "2026_12_22_xml_persistent_key.py": "12c8d83f373ce4b6e52a16ec550be144a8561424e027f1835080a1d3dcf19bf9",
    "2026_12_22_removal.py": "2afa21152b906bf7c4c2172d8b50cd6f18385b7f1f7d08e310b58d7a61d2a544",
}


@pytest.fixture(scope="module")
def scratch_url() -> Iterator[str]:
    """A fresh, empty database beside DB_DSN's, dropped afterwards."""
    base = str(settings.db_dsn).rsplit("/", 1)[0]
    name = scratch_name("migrations")
    admin = create_engine(str(settings.db_dsn), isolation_level="AUTOCOMMIT")
    with admin.connect() as conn:
        conn.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
        conn.execute(text(f'CREATE DATABASE "{name}"'))
    yield f"{base}/{name}"
    with admin.connect() as conn:
        conn.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
    admin.dispose()


def _diff(url: str) -> list:
    """What autogenerate would still add to bring the database at `url` to the models."""
    engine = create_engine(url)
    try:
        with engine.connect() as conn:
            return compare_metadata(
                MigrationContext.configure(conn, opts={"compare_type": True}), AirdromeBase.metadata
            )
    finally:
        engine.dispose()


def test_upgrade_head_builds_the_models_schema(scratch_url: str) -> None:
    """An empty database upgraded to head has exactly the models' schema: no model change lacks a revision."""
    command.upgrade(build_config(scratch_url), "head")
    assert _diff(scratch_url) == []


def test_downgrade_to_base_and_back(scratch_url: str) -> None:
    """Every revision's downgrade runs, and upgrading again lands on the models' schema."""
    cfg = build_config(scratch_url)
    command.upgrade(cfg, "head")
    command.downgrade(cfg, "base")
    command.upgrade(cfg, "head")
    assert _diff(scratch_url) == []


def test_playlists_fed_by_a_source_are_named_by_the_migration(scratch_url: str) -> None:
    """The step to #93 ties each playlist named like a seen set or a follow to that source, and no other."""
    cfg = build_config(scratch_url)
    command.downgrade(cfg, "base")
    command.upgrade(cfg, "24aa65ea14fc")
    engine = create_engine(scratch_url)
    try:
        with engine.begin() as conn:
            conn.execute(
                text(
                    "insert into playlist (name, name_key)"
                    " values ('Liked','liked'),('Mix','mix'),('Own','own')"
                )
            )
            conn.execute(
                text(
                    "insert into playlistseen (service, name_key, track_ids)"
                    " values ('apple','mix','[]'),('spotify','mix','[]'),('apple','mix1','[]')"
                )
            )
            conn.execute(
                text(
                    "insert into followedplaylist (service, name_key, name, mode, decided_at, origin)"
                    " values ('spotify','liked','Liked','NEW_ONLY', now(), 'CLI')"
                )
            )
        command.upgrade(cfg, "6f4fe1415f61")
        with engine.connect() as conn:
            rows = conn.execute(text("select name, source_key from playlist order by name")).all()
        assert [tuple(r) for r in rows] == [("Liked", "liked"), ("Mix", "mix"), ("Own", None)]
    finally:
        engine.dispose()
        command.downgrade(cfg, "base")
        command.upgrade(cfg, "head")


def test_a_follow_becomes_a_mirror_of_its_own(scratch_url: str) -> None:
    """The step to #95 keeps every follow as a mirror with no player playlist yet, and touches no playlist:
    the one the follow fed stays the owner's. Back down, no follow is left to overwrite it by name."""
    cfg = build_config(scratch_url)
    command.downgrade(cfg, "base")
    command.upgrade(cfg, "d79fbe016767")
    engine = create_engine(scratch_url)
    follows = "insert into followedplaylist (service, name_key, name, mode, decided_at, origin) values "
    playlists = "select name, name_key from playlist"
    try:
        with engine.begin() as conn:
            liked = "insert into playlist (name, name_key, source_key) values ('Liked','liked','liked')"
            conn.execute(text(liked))
            conn.execute(text(follows + "('spotify','liked','Liked','NEW_ONLY', now(), 'CLI')"))
            conn.execute(text(follows + "('apple','liked','Liked','NEW_ONLY', now(), 'CLI')"))
        command.upgrade(cfg, "b3c1f7a95e20")
        with engine.connect() as conn:
            rows = conn.execute(text("select service, name, player_id from playlistmirror order by service"))
            assert [tuple(r) for r in rows] == [("apple", "Liked", None), ("spotify", "Liked", None)]
            assert [tuple(r) for r in conn.execute(text(playlists))] == [("Liked", "liked")]
        command.downgrade(cfg, "d79fbe016767")
        with engine.connect() as conn:
            assert conn.execute(text("select count(*) from followedplaylist")).scalar() == 0
            assert [tuple(r) for r in conn.execute(text(playlists))] == [("Liked", "liked")]
    finally:
        engine.dispose()
        command.downgrade(cfg, "base")
        command.upgrade(cfg, "head")


def test_a_playlist_becomes_the_players_copy(scratch_url: str) -> None:
    """The step to #96: each copy is the player's list as last synced, through today's canons; what only the
    hub held goes. Back down, every copy is a linked hub playlist whose merge base is its own list."""
    cfg = build_config(scratch_url)
    command.downgrade(cfg, "base")
    command.upgrade(cfg, "b3c1f7a95e20")
    engine = create_engine(scratch_url)
    copies = (
        "select p.player_id, p.name, array_agg(t.track_id order by t.position) from playlist p"
        " left join playlisttrack t on t.playlist_id = p.id group by p.id order by p.player_id"
    )
    try:
        with engine.begin() as conn:
            conn.execute(
                text(
                    "insert into track"
                    " (id, title, title_norm, artist_norm, album_artist_norm, album_norm, date_added,"
                    " canon_id)"
                    " values (1,'a','a','','','',now(),null), (2,'b','b','','','',now(),null),"
                    " (3,'b2','b2','','','',now(),2), (4,'wanted','wanted','','','',now(),null)"
                )
            )
            conn.execute(
                text(
                    "insert into playlist (id, name, name_key) values"
                    " (1,'Mix','mix'), (2,'ÉTÉ','été'), (3,'Never pushed','never pushed')"
                )
            )
            conn.execute(
                text(
                    "insert into playlisttrack (playlist_id, track_id, position) values"
                    " (1,1,1), (1,4,2), (1,2,3), (3,4,1)"
                )
            )
            conn.execute(
                text(
                    "insert into playlistlink (playlist_id, remote, external_id, synced_track_ids, synced_at)"
                    " values (1,'NAVIDROME','p1','[3, 1, 3, 99]', now()), (2,'NAVIDROME','p2','[]', now())"
                )
            )
        command.upgrade(cfg, "e4a7c2d91b36")
        with engine.connect() as conn:  # 3 is a twin of 2 now, 99 is no track any more
            rows = [tuple(r) for r in conn.execute(text(copies))]
        assert rows == [("p1", "Mix", [2, 1, 2]), ("p2", "ÉTÉ", [None])]

        command.downgrade(cfg, "b3c1f7a95e20")
        with engine.connect() as conn:
            links = conn.execute(
                text(
                    "select p.name_key, l.remote, l.external_id, l.synced_track_ids"
                    " from playlist p join playlistlink l on l.playlist_id = p.id order by p.id"
                )
            )
            assert [tuple(r) for r in links] == [
                ("mix", "NAVIDROME", "p1", [2, 1, 2]),
                ("été", "NAVIDROME", "p2", []),
            ]
    finally:
        engine.dispose()
        command.downgrade(cfg, "base")
        command.upgrade(cfg, "head")


@pytest.fixture
def before_xml_rekey(scratch_url: str) -> Iterator[Engine]:
    """The scratch database one step before the XML tracks get their new key, with tracks 1 and 2 in it."""
    cfg = build_config(scratch_url)
    command.downgrade(cfg, "base")
    command.upgrade(cfg, "e4a7c2d91b36")
    engine = create_engine(scratch_url)
    with engine.begin() as conn:
        conn.execute(
            text(
                "insert into track"
                " (id, title, title_norm, artist_norm, album_artist_norm, album_norm, date_added)"
                " values (1,'a','a','','','',now()), (2,'b','b','','','',now())"
            )
        )
    yield engine
    engine.dispose()
    command.downgrade(cfg, "base")
    command.upgrade(cfg, "head")


def _source_track(
    engine: Engine,
    id: int,
    source_id: str,
    extra: dict,
    track_id: int | None = None,
    provider: str = "APPLE_XML",
) -> None:
    """Store a source track titled by its id."""
    with engine.begin() as conn:
        conn.execute(
            text(
                "insert into source_track (id, provider, source_id, track_id, title, loved, album_loved,"
                " rating_computed, album_rating_computed, extra)"
                " values (:id, :provider, :source_id, :track_id, :title, false, false, false, false,"
                " cast(:extra as jsonb))"
            ),
            {
                "id": id,
                "provider": provider,
                "source_id": source_id,
                "track_id": track_id,
                "title": f"row {id}",
                "extra": json.dumps(extra),
            },
        )


def _source_playlist(engine: Engine, id: int, members: list[int]) -> None:
    """Store an XML playlist listing the source tracks `members` in order."""
    with engine.begin() as conn:
        conn.execute(
            text(
                "insert into source_playlist (id, provider, source_id, name, folder, imported_at, extra)"
                " values (:id, 'APPLE_XML', :source_id, 'Mix', false, now(), '{}')"
            ),
            {"id": id, "source_id": f"PL{id}"},
        )
        for position, track_id in enumerate(members, start=1):
            conn.execute(
                text(
                    "insert into source_playlist_track (playlist_id, track_id, position)"
                    " values (:playlist_id, :track_id, :position)"
                ),
                {"playlist_id": id, "track_id": track_id, "position": position},
            )


def _source_rows(engine: Engine) -> tuple[list[tuple], list[tuple]]:
    """Every source track as (id, key, track); every playlist link as (playlist, position, source track)."""
    with engine.connect() as conn:
        tracks = conn.execute(text("select id, source_id, track_id from source_track order by id")).all()
        links = conn.execute(
            text("select playlist_id, position, track_id from source_playlist_track order by 1, 2")
        ).all()
    return [tuple(r) for r in tracks], [tuple(r) for r in links]


def _upgrade(engine: Engine, revision: str) -> None:
    """Upgrade the database behind `engine` to `revision`."""
    command.upgrade(build_config(engine.url.render_as_string(hide_password=False)), revision)


def test_xml_tracks_get_their_persistent_id_as_key(before_xml_rekey: Engine) -> None:
    """The step to #105 changes the key and nothing else; a row with no persistent id and another
    provider's row keep theirs."""
    _source_track(before_xml_rekey, 1, "7053", {"persistent_id": "AAAA", "apple_track_id": 7053}, 1)
    _source_track(before_xml_rekey, 2, "7055", {"apple_track_id": 7055}, 2)
    _source_track(before_xml_rekey, 3, "7057", {"persistent_id": "", "apple_track_id": 7057})
    _source_track(
        before_xml_rekey, 4, "7053", {"persistent_id": "BBBB", "apple_track_id": 7053}, 1, "APPLE_MS"
    )
    _source_playlist(before_xml_rekey, 1, [2, 1])

    _upgrade(before_xml_rekey, "c8d2f05b7a14")

    assert _source_rows(before_xml_rekey) == (
        [(1, "AAAA", 1), (2, "7055", 2), (3, "7057", None), (4, "7053", 1)],
        [(1, 1, 2), (1, 2, 1)],
    )


def test_xml_tracks_an_import_doubled_are_merged(before_xml_rekey: Engine) -> None:
    """An import before the step to #105 stored each song again: the new row stays, with the old one's links
    and its track, if it had one, even when the new row landed on another (a song renamed in between)."""
    old = {"apple_track_id": 7053}
    _source_track(before_xml_rekey, 1, "7053", {"persistent_id": "AAAA", **old}, 1)
    _source_track(before_xml_rekey, 2, "7055", {"persistent_id": "BBBB", "apple_track_id": 7055}, 2)
    _source_track(before_xml_rekey, 3, "7057", {"persistent_id": "CCCC", "apple_track_id": 7057})
    _source_track(before_xml_rekey, 11, "AAAA", {"persistent_id": "AAAA", "apple_track_id": 9001})
    _source_track(before_xml_rekey, 12, "BBBB", {"persistent_id": "BBBB", "apple_track_id": 9002}, 1)
    _source_track(before_xml_rekey, 13, "CCCC", {"persistent_id": "CCCC", "apple_track_id": 9003}, 1)
    _source_playlist(before_xml_rekey, 1, [3, 1, 2])
    _source_playlist(before_xml_rekey, 2, [11, 12])

    _upgrade(before_xml_rekey, "c8d2f05b7a14")

    assert _source_rows(before_xml_rekey) == (
        [(11, "AAAA", 1), (12, "BBBB", 2), (13, "CCCC", 1)],
        [(1, 1, 13), (1, 2, 11), (1, 3, 12), (2, 1, 11), (2, 2, 12)],
    )


@pytest.mark.parametrize(
    ("rows", "message"),
    [
        (
            [("7053", {"persistent_id": "AAAA", "apple_track_id": 1}, 1)],
            "1 iTunes XML source tracks are keyed by neither",
        ),
        (
            [("7053", {"persistent_id": "AAAA"}, 1)],
            "1 iTunes XML source tracks are keyed by neither",
        ),
        (
            [
                ("7053", {"persistent_id": "AAAA", "apple_track_id": 7053}, 1),
                ("8000", {"persistent_id": "AAAA", "apple_track_id": 8000}, 1),
            ],
            "2 iTunes XML source tracks are sharing one Persistent ID",
        ),
        (
            [
                ("7053", {"persistent_id": "AAAA", "apple_track_id": 7053}, 1),
                ("AAAA", {"apple_track_id": 9001}, 1),
            ],
            "1 iTunes XML source tracks are due a Persistent ID that a row without that id holds",
        ),
    ],
    ids=["foreign key", "no track id", "two old rows", "key of an unknown row"],
)
def test_xml_rekey_stops_at_what_it_does_not_understand(
    before_xml_rekey: Engine, rows: list[tuple[str, dict, int]], message: str
) -> None:
    """The step to #105 refuses with the rows named, and leaves the database as it was, revision included."""
    good = {"persistent_id": "DDDD", "apple_track_id": 5}
    _source_track(before_xml_rekey, 9, "5", good, 1)
    for id, (source_id, extra, track_id) in enumerate(rows, start=1):
        _source_track(before_xml_rekey, id, source_id, extra, track_id)
    _source_playlist(before_xml_rekey, 1, [1, 9])
    before = _source_rows(before_xml_rekey)

    with pytest.raises(RuntimeError, match=message):
        _upgrade(before_xml_rekey, "c8d2f05b7a14")

    assert _source_rows(before_xml_rekey) == before
    with before_xml_rekey.connect() as conn:
        assert conn.scalar(text("select version_num from alembic_version")) == "e4a7c2d91b36"


def test_an_xml_import_after_the_rekey_adds_no_track(before_xml_rekey: Engine) -> None:
    """What #105 is for: the export the old rows came from, imported again, finds every one of them."""
    song = _track_data(name="A")
    number, pid = song["Track ID"], song["Persistent ID"]
    _source_track(before_xml_rekey, 1, str(number), {"persistent_id": pid, "apple_track_id": number}, 1)

    _upgrade(before_xml_rekey, "head")

    with Session(before_xml_rekey) as s:
        result = do_import_tracks(s, {str(number): song})
    assert (result.created, result.updated) == (0, 1)


def test_revisions_form_one_line() -> None:
    """One head: two revisions on the same parent would leave a database unable to say where it stands."""
    assert len(ScriptDirectory.from_config(build_config("postgresql://unused")).get_heads()) == 1


def test_shipped_revisions_are_never_edited() -> None:
    """Every revision file matches the hash it shipped with, and every one has a hash."""
    found = {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in VERSIONS.glob("*.py")}
    assert set(found) == set(SHIPPED), (
        "a new revision adds its sha256 to SHIPPED; a shipped one is never removed"
    )
    edited = sorted(name for name, digest in found.items() if digest != SHIPPED[name])
    assert edited == [], "a shipped revision was edited: put the change in a new revision on top"
