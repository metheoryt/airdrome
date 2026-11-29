"""A file-less source row joins the only file group of its title + artist (#38).

docs/model.md *Recording*: a group with no file joins the group of the same title and artist when exactly
one group with a file has that title and artist, whatever the albums. A blank length or year matches
nothing (#35), so a Spotify saved track on a compilation never reaches the album's file by the flag-sets.
"""

from itertools import count
from pathlib import Path

from airdrome.enums import BindMethod, DecisionKind
from airdrome.models import Track, TrackFile
from airdrome.normalize.dedup.auto import auto_deduplicate
from airdrome.normalize.dedup.grouping import RECOMMENDED_SETS

from factories import add_pair, make_track


_ids = count(1)


def _with_file(s, title: str, artist: str, album: str, duration: int = 250, year: int = 2008) -> Track:
    """A track with one bound file, a length and a year, as a folder import gives it."""
    t = make_track(s, title, artist, album=album, album_artist=artist, duration=duration, year=year)
    s.add(TrackFile(source_path=Path(f"/src/{next(_ids)}.mp3"), track_id=t.id, bitrate=320000))
    s.flush()
    return t


def _row(s, title: str, artist: str, album: str) -> Track:
    """A file-less source row: no album artist, length or year (a Spotify saved track)."""
    return make_track(s, title, artist, album=album)


def _dedup(s) -> None:
    """`dedup` with no `--set`: the recommended sets."""
    auto_deduplicate(s, flag_sets=RECOMMENDED_SETS)
    s.expire_all()


def _root(t: Track) -> int:
    """The id of `t`'s group root."""
    return t.canon_id or t.id


def test_row_joins_the_only_file_group_on_another_album(session) -> None:
    """Psychosocial on a box set joins the file on the album: one file group has that title + artist."""
    album = _with_file(session, "Psychosocial", "Slipknot", "Antennas To Hell")
    row = _row(session, "Psychosocial", "Slipknot", "The Studio Album Collection")

    _dedup(session)

    assert _root(row) == _root(album)
    twin = row if row.canon_id else album
    assert twin.canon_method is BindMethod.DEDUP_FLAGS  # an automatic twin, not a manual one


def test_title_and_artist_compare_normalized(session) -> None:
    """Case and accents are ignored, as for every tag comparison."""
    album = _with_file(session, "Café", "Beyoncé", "Album")
    row = _row(session, "CAFE", "beyonce", "Single")

    _dedup(session)

    assert _root(row) == _root(album)


def test_a_file_less_group_joins_whole(session) -> None:
    """A Spotify and an Apple row, one group by the album join the file group together."""
    album = _with_file(session, "Bleed It Out", "Linkin Park", "Minutes to Midnight")
    a = _row(session, "Bleed It Out", "Linkin Park", "Bleed It Out")
    b = make_track(session, "Bleed It Out", "Linkin Park", album="Bleed It Out", album_artist="Linkin Park")

    _dedup(session)

    assert _root(a) == _root(b) == _root(album)


def test_two_file_groups_leave_the_row_alone(session) -> None:
    """A live version with its own file (other length and year) makes the title + artist ambiguous."""
    studio = _with_file(session, "Frozen", "Madonna", "Ray of Light", duration=370, year=1998)
    live = _with_file(session, "Frozen", "Madonna", "Live", duration=420, year=2006)
    row = _row(session, "Frozen", "Madonna", "Celebration")

    result = auto_deduplicate(session, flag_sets=RECOMMENDED_SETS)
    session.expire_all()

    assert _root(studio) != _root(live)
    assert _root(row) not in {_root(studio), _root(live)}
    assert result.ambiguous == 1


def test_a_row_with_a_file_is_not_joined(session) -> None:
    """Both sides have files (an album and a single, other length and year): each keeps its own group."""
    album = _with_file(session, "Mockingbird", "Eminem", "Encore", duration=251, year=2004)
    single = _with_file(session, "Mockingbird", "Eminem", "Mockingbird", duration=260, year=2005)

    _dedup(session)

    assert _root(album) != _root(single)


def test_different_artist_or_title_is_not_joined(session) -> None:
    """Only the same title and the same artist join: a cover or another song stays apart."""
    album = _with_file(session, "Smooth Criminal", "Michael Jackson", "Bad")
    cover = _row(session, "Smooth Criminal", "Alien Ant Farm", "Anthology")
    other = _row(session, "Bad", "Michael Jackson", "Bad 25")

    _dedup(session)

    assert _root(cover) != _root(album)
    assert _root(other) != _root(album)


def test_a_blank_artist_is_not_joined(session) -> None:
    """A row that knows no artist has no title + artist to match."""
    album = _with_file(session, "Intro", "J. Cole", "Born Sinner")
    row = make_track(session, "Intro", None, album="Mixtape")

    _dedup(session)

    assert _root(row) != _root(album)


def test_the_owners_different_blocks_the_join(session) -> None:
    """A manual "different" between the row and the file's track wins over the rule."""
    album = _with_file(session, "Angel", "Massive Attack", "Mezzanine")
    row = _row(session, "Angel", "Massive Attack", "Collected")
    add_pair(session, album, row, DecisionKind.DIFFERENT)

    _dedup(session)

    assert _root(row) != _root(album)


def test_the_owners_same_makes_two_file_groups_one(session) -> None:
    """The owner folded two file tracks into one group: that is one file group, so the row joins it."""
    studio = _with_file(session, "Vampires", "The Midnight", "Kids", duration=300, year=2018)
    edit = _with_file(session, "Vampires", "The Midnight", "Vampires", duration=240, year=2016)
    add_pair(session, studio, edit, DecisionKind.SAME)
    row = _row(session, "Vampires", "The Midnight", "Monsters")

    _dedup(session)

    assert _root(row) == _root(studio) == _root(edit)


def test_rerun_is_idempotent(session) -> None:
    """A second `dedup` gives the same groups."""
    album = _with_file(session, "Shadow Moses", "Bring Me The Horizon", "Sempiternal")
    row = _row(session, "Shadow Moses", "Bring Me The Horizon", "Shadow Moses")

    _dedup(session)
    first = (album.canon_id, row.canon_id)
    _dedup(session)

    assert (album.canon_id, row.canon_id) == first
