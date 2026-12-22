"""The main-file order (`file_rank`): advisory tier first, then lossless, kbps, container (airdrome-17)."""

from datetime import UTC, datetime
from pathlib import Path

import pytest
from mutagen.id3 import TXXX
from mutagen.mp4 import MP4FreeForm

from airdrome.enums import Advisory, DecisionKind
from airdrome.library import COPIES_SUBDIR, MAIN_SUBDIR, MUSIC_SUBDIR
from airdrome.library.organize import FileOrganizer
from airdrome.library.sameness import Reason
from airdrome.library.scan import ImportOutcome, _group_outcome
from airdrome.library.tags import extract_advisory
from airdrome.models import TrackFile, TrackGroup, file_rank
from airdrome.normalize.dedup.auto import auto_deduplicate
from airdrome.normalize.dedup.persistence import recompute_main_files

from factories import add_pair, make_track


def _file(
    s,
    track,
    name: str,
    kbps: int | None,
    ext: str = "mp3",
    codec: str | None = "mp3",
    advisory: Advisory | None = None,
    **kw,
) -> TrackFile:
    """A flushed TrackFile on `track` with the given quality and advisory."""
    tf = TrackFile(
        source_path=Path(f"/src/{name}.{ext}"),
        track_id=track.id,
        bitrate=None if kbps is None else kbps * 1000,
        codec=codec,
        advisory=advisory,
        **kw,
    )
    s.add(tf)
    s.flush()
    return tf


# --- the order ---


def test_explicit_aac_beats_clean_higher_bitrate_mp3(session) -> None:
    """Advisory outranks quality: an explicit 256 kbps AAC beats a clean 320 kbps MP3."""
    t = make_track(session, "S", "A")
    aac = _file(session, t, "e", 256, ext="m4a", codec="aac", advisory=Advisory.EXPLICIT)
    mp3 = _file(session, t, "c", 320, advisory=Advisory.CLEAN)
    assert TrackGroup.select_main_file([mp3, aac]) is aac


def test_three_tiers_explicit_unmarked_clean(session) -> None:
    """Unmarked sits between: it beats clean and loses to explicit, whatever the bitrates."""
    t = make_track(session, "S", "A")
    explicit = _file(session, t, "e", 128, advisory=Advisory.EXPLICIT)
    unmarked = _file(session, t, "u", 256, codec="flac", ext="flac")
    clean = _file(session, t, "c", 320, codec="flac", ext="flac", advisory=Advisory.CLEAN)
    assert TrackGroup.select_main_file([clean, unmarked]) is unmarked
    assert TrackGroup.select_main_file([clean, unmarked, explicit]) is explicit


@pytest.mark.parametrize(
    ("lossless", "lossy"),
    [
        (("flac", "flac", 900), ("mp3", "mp3", 320)),
        (("m4a", "alac", 700), ("m4a", "aac", 256)),
        (("flac", "flac", 300), ("mp3", "mp3", 320)),  # a mono FLAC below the MP3's bitrate
        (("wav", "pcm", 100), ("mp3", "mp3", 320)),
    ],
)
def test_lossless_beats_any_lossy(session, lossless, lossy) -> None:
    """A lossless codec beats every lossy one, whatever the bitrates."""
    t = make_track(session, "S", "A")
    ext, codec, kbps = lossless
    good = _file(session, t, "l", kbps, ext=ext, codec=codec)
    ext, codec, kbps = lossy
    bad = _file(session, t, "y", kbps, ext=ext, codec=codec)
    assert TrackGroup.select_main_file([bad, good]) is good
    assert good.lossless and not bad.lossless


def test_unknown_bitrate_ranks_as_zero(session) -> None:
    """A file with `bitrate=None` ranks without crashing, below any known bitrate."""
    t = make_track(session, "S", "A")
    unknown = _file(session, t, "n", None)
    known = _file(session, t, "k", 64)
    assert file_rank(unknown)[2] == 0
    assert TrackGroup.select_main_file([unknown, known]) is known


def test_unknown_codec_is_lossy(session) -> None:
    """No codec (an unrecognized container) is not lossless."""
    t = make_track(session, "S", "A")
    assert _file(session, t, "x", 320, codec=None).lossless is False


# --- reading the advisory ---


@pytest.mark.parametrize(
    ("tags", "expected"),
    [
        ({"rtng": [1]}, Advisory.EXPLICIT),
        ({"rtng": [4]}, Advisory.EXPLICIT),
        ({"rtng": [2]}, Advisory.CLEAN),
        ({"rtng": [0]}, None),
        ({"TXXX:ITUNESADVISORY": TXXX(desc="ITUNESADVISORY", text=["2"])}, Advisory.CLEAN),
        ({"TXXX:ITUNESADVISORY": TXXX(desc="ITUNESADVISORY", text=["1"])}, Advisory.EXPLICIT),
        ({"itunesadvisory": ["1"]}, Advisory.EXPLICIT),
        ({"----:com.apple.iTunes:ITUNESADVISORY": [MP4FreeForm(b"1")]}, Advisory.EXPLICIT),
        ({"----:com.apple.iTunes:ITUNESADVISORY": [MP4FreeForm(b"2")]}, Advisory.CLEAN),
        ({}, None),
    ],
)
def test_advisory_from_tags(tags, expected) -> None:
    """Each container's advisory tag maps onto explicit / clean / None."""
    assert extract_advisory(tags, "Song") is expected


def test_vorbis_advisory_key_is_case_insensitive() -> None:
    """A Vorbis comment written upper-case is found by the lower-case key."""
    from mutagen._vorbis import VCommentDict

    d = VCommentDict()
    d["ITUNESADVISORY"] = ["2"]
    assert extract_advisory(d, None) is Advisory.CLEAN


@pytest.mark.parametrize(
    ("title", "expected"),
    [
        ("Song (Clean)", Advisory.CLEAN),
        ("Song [Clean]", Advisory.CLEAN),
        ("Song (Explicit)", Advisory.EXPLICIT),
        ("Song [explicit version]", Advisory.EXPLICIT),
        ("Song (Clean Version)", Advisory.CLEAN),
        ("Clean Bandit", None),  # a bare word is no marker
        ("Song", None),
        (None, None),
    ],
)
def test_advisory_from_title_marker(title, expected) -> None:
    """With no tag, a bracketed title marker decides."""
    assert extract_advisory({}, title) is expected


def test_title_read_only_without_a_tag_or_when_tag_says_none() -> None:
    """A set tag wins over the title; a tag of 0 lets the title speak."""
    assert extract_advisory({"rtng": [1]}, "Song (Clean)") is Advisory.EXPLICIT
    assert extract_advisory({"rtng": [0]}, "Song (Clean)") is Advisory.CLEAN


def test_read_tags_reports_codec_and_title_advisory(tmp_path: Path) -> None:
    """A real wav reads as `pcm` (lossless); its title marker sets the advisory."""
    from mutagen.id3 import TIT2
    from mutagen.wave import WAVE

    from airdrome.library.tags import read_tags
    from tests.conftest import write_wav

    p = write_wav(tmp_path / "a.wav", seed=1, seconds=1)
    w = WAVE(p)
    w.add_tags()
    w.tags.add(TIT2(encoding=3, text=["Song (Clean)"]))
    w.save()
    t = read_tags(p)
    assert (t.codec, t.advisory) == ("pcm", Advisory.CLEAN)


def test_enrich_copies_codec_and_advisory(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """`enrich` stores the codec and advisory `read_tags` reports."""
    from airdrome import models
    from airdrome.library.tags import FileTags

    f = tmp_path / "a.m4a"
    f.write_bytes(b"abc")
    tags = FileTags(
        title="T", artist="A", album=None, album_artist=None, date=None, recording_mbid=None,
        acoustid_id=None, duration=1.0, bitrate=700_000, codec="alac", advisory=Advisory.EXPLICIT,
    )  # fmt: skip
    monkeypatch.setattr(models, "read_tags", lambda _p: tags)
    tf = TrackFile(source_path=f)
    tf.enrich()
    assert (tf.codec, tf.advisory, tf.lossless) == ("alac", Advisory.EXPLICIT, True)


# --- recompute, organize, classify ---


def test_recompute_picks_explicit_over_better_clean(session) -> None:
    """`recompute_main_files` makes the explicit AAC main over the clean 320 kbps MP3 in one group."""
    canon = make_track(session, "S", "A")
    twin = make_track(session, "S", "A", album="other", canon_id=canon.id)
    clean = _file(session, canon, "c", 320, advisory=Advisory.CLEAN, is_main=True)
    explicit = _file(session, twin, "e", 256, ext="m4a", codec="aac", advisory=Advisory.EXPLICIT)

    recompute_main_files(session)

    assert (explicit.is_main, clean.is_main) == (True, False)


# One audio for every copy below: the advisory alone tells them apart.
_FP = {"fingerprint": list(range(100)), "fp_duration": 200.0}


def test_outcome_upgrade_only_at_the_same_advisory(session) -> None:
    """Same audio marked unlike a clean-only group is `unsure`, however good; a better clean copy upgrades."""
    canon = make_track(session, "S", "A")
    _file(session, canon, "c", 128, advisory=Advisory.CLEAN, **_FP)
    session.refresh(canon)

    explicit = TrackFile(
        source_path=Path("/l/e.flac"), bitrate=900_000, codec="flac", advisory=Advisory.EXPLICIT, **_FP
    )
    unmarked = TrackFile(source_path=Path("/l/u.flac"), bitrate=900_000, codec="flac", **_FP)
    clean = TrackFile(
        source_path=Path("/l/c.flac"), bitrate=900_000, codec="flac", advisory=Advisory.CLEAN, **_FP
    )
    assert _group_outcome(canon, explicit) == (ImportOutcome.UNSURE, Reason.ADVISORY)
    assert _group_outcome(canon, unmarked) == (ImportOutcome.UNSURE, Reason.ADVISORY)
    assert _group_outcome(canon, clean) == (ImportOutcome.UPGRADE, None)


def test_outcome_clean_copy_never_upgrades_an_explicit_group(session) -> None:
    """A later clean copy of an explicit group is never an `upgrade`: it is unsure, for the owner."""
    canon = make_track(session, "S", "A")
    _file(session, canon, "e", 128, advisory=Advisory.EXPLICIT, **_FP)
    session.refresh(canon)
    clean = TrackFile(
        source_path=Path("/l/c.flac"), bitrate=900_000, codec="flac", advisory=Advisory.CLEAN, **_FP
    )
    assert _group_outcome(canon, clean) == (ImportOutcome.UNSURE, Reason.ADVISORY)


def test_explicit_core_twin_is_swapped_in_over_a_placed_clean_main(session, tmp_path: Path) -> None:
    """A placed clean main and an explicit file on an auto twin: recompute + organize swap it in."""
    dst = tmp_path / "library"
    canon = make_track(session, "Song", "Artist", album="Album")
    twin = make_track(session, "song", "artist", album="Album 2", canon_id=canon.id)
    rel = Path(MAIN_SUBDIR) / MUSIC_SUBDIR / canon.generate_relative_path(ext="mp3")
    (dst / rel).parent.mkdir(parents=True)
    (dst / rel).write_bytes(b"clean")
    src = tmp_path / "loose" / "song.m4a"
    src.parent.mkdir()
    src.write_bytes(b"explicit")
    clean = TrackFile(
        source_path=tmp_path / "gone/c.mp3", library_path=rel, is_main=True, bitrate=320_000,
        codec="mp3", advisory=Advisory.CLEAN, track_id=canon.id,
    )  # fmt: skip
    explicit = TrackFile(
        source_path=src, bitrate=256_000, codec="aac", advisory=Advisory.EXPLICIT, track_id=twin.id
    )
    session.add_all([clean, explicit])
    session.flush()
    session.refresh(canon)

    recompute_main_files(session)
    assert (explicit.is_main, clean.is_main) == (True, False)
    FileOrganizer(dst_dir=dst).organize(session)

    assert explicit.library_path == rel.with_suffix(".m4a")
    assert (dst / explicit.library_path).read_bytes() == b"explicit"
    assert clean.library_path.parts[0] == COPIES_SUBDIR


def test_owner_same_never_lets_a_folded_explicit_file_lead(session) -> None:
    """The tier ranks within the core only: an explicit file joined by an owner `same` stays a copy."""
    c = make_track(session, "Song (Clean)", "Artist", date_added=datetime(2020, 1, 1, tzinfo=UTC))
    e = make_track(session, "Song", "Artist", album="X", date_added=datetime(2021, 1, 1, tzinfo=UTC))
    fc = _file(session, c, "c", 320, advisory=Advisory.CLEAN, is_main=True)
    fe = _file(session, e, "e", 256, ext="m4a", codec="aac", advisory=Advisory.EXPLICIT)
    fc.recording_mbid = "11111111-1111-1111-1111-111111111111"
    fe.recording_mbid = "22222222-2222-2222-2222-222222222222"
    add_pair(session, c, e, DecisionKind.SAME)

    auto_deduplicate(session)

    assert e.canon_id == c.id and e.canon_folded is True
    assert (fe.is_main, fc.is_main) == (False, True)  # the owner says which one plays by picking the canon
