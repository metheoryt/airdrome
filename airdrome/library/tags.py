"""Read embedded tags and identity ids (MusicBrainz recording, release and artist ids; AcoustID id)."""

import hashlib
import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from mutagen import File, FileType
from mutagen.aiff import AIFF
from mutagen.asf import ASF
from mutagen.flac import FLAC
from mutagen.mp3 import MP3
from mutagen.mp4 import MP4
from mutagen.oggflac import OggFLAC
from mutagen.oggopus import OggOpus
from mutagen.oggvorbis import OggVorbis
from mutagen.wave import WAVE

from airdrome.enums import Advisory


AUDIO_EXTENSIONS = frozenset({".mp3", ".m4a", ".flac", ".ogg", ".opus", ".wav", ".aiff", ".aif", ".wma"})

_ID_FIELDS = ("recording_mbid", "release_mbid", "release_group_mbid", "album_artist_mbids", "acoustid_id")

# Per field: the tag key in each container, tried in order (ID3, MP4, Vorbis/FLAC/Opus, ASF).
_KEYS: dict[str, tuple[str, ...]] = {
    "title": ("TIT2", "©nam", "title", "Title"),
    "artist": ("TPE1", "©ART", "artist", "Author"),
    "album": ("TALB", "©alb", "album", "WM/AlbumTitle"),
    "album_artist": ("TPE2", "aART", "albumartist", "WM/AlbumArtist"),
    "date": ("TDRC", "TDOR", "©day", "date", "WM/Year"),
    "recording_mbid": (
        "UFID:http://musicbrainz.org",
        "----:com.apple.iTunes:MusicBrainz Track Id",
        "musicbrainz_trackid",
        "MusicBrainz/Track Id",
    ),
    # The release (edition) the file was tagged from, its release group and the album artists, as Picard
    # writes them (docs/model.md *File*); the gaps read them (#56). Several album artists join with "; ".
    "release_mbid": (
        "TXXX:MusicBrainz Album Id",
        "----:com.apple.iTunes:MusicBrainz Album Id",
        "musicbrainz_albumid",
        "MusicBrainz/Album Id",
    ),
    "release_group_mbid": (
        "TXXX:MusicBrainz Release Group Id",
        "----:com.apple.iTunes:MusicBrainz Release Group Id",
        "musicbrainz_releasegroupid",
        "MusicBrainz/Release Group Id",
    ),
    "album_artist_mbids": (
        "TXXX:MusicBrainz Album Artist Id",
        "----:com.apple.iTunes:MusicBrainz Album Artist Id",
        "musicbrainz_albumartistid",
        "MusicBrainz/Album Artist Id",
    ),
    "acoustid_id": (
        "TXXX:Acoustid Id",
        "----:com.apple.iTunes:Acoustid Id",
        "acoustid_id",
        "Acoustid/Id",
    ),
}

_HASH_CHUNK = 1024 * 1024

# Normalized codec names `read_tags` reports; the lossless ones keep every sample.
CODECS = frozenset({"flac", "alac", "pcm", "aac", "mp3", "vorbis", "opus", "wma", "wmal"})
LOSSLESS_CODECS = frozenset({"flac", "alac", "pcm", "wmal"})

# The advisory tag in each container (MP4 atom, ID3 TXXX, Vorbis comment, MP4 freeform), tried in order.
# Values follow iTunes: 1 or 4 = explicit, 2 = clean, 0 = none. Vorbis keys are case-insensitive.
_ADVISORY_KEYS = ("rtng", "TXXX:ITUNESADVISORY", "itunesadvisory", "----:com.apple.iTunes:ITUNESADVISORY")
_ADVISORY_CODES = {1: Advisory.EXPLICIT, 4: Advisory.EXPLICIT, 2: Advisory.CLEAN}
# "(Clean)", "[Explicit]", "(Clean Version)" in a title.
_TITLE_MARKER = re.compile(r"[(\[]\s*(clean|explicit)(?:\s+version)?\s*[)\]]", re.IGNORECASE)


@dataclass(frozen=True)
class FileTags:
    """Tags and stream info of one audio file; `bitrate` is in bps as mutagen reports it."""

    title: str | None
    artist: str | None
    album: str | None
    album_artist: str | None
    date: str | None
    recording_mbid: str | None
    acoustid_id: str | None
    duration: float | None
    bitrate: int
    codec: str | None = None
    advisory: Advisory | None = None
    release_mbid: str | None = None
    release_group_mbid: str | None = None
    album_artist_mbids: str | None = None


def _text(v: object) -> str:
    """Render one tag value as text; bytes (MP4 freeform, UFID) are decoded, never `str()`-ed."""
    if isinstance(v, bytes):
        return v.decode("utf-8", errors="replace")
    data = getattr(v, "data", None)  # ID3 UFID frame keeps its payload in `.data`
    if isinstance(data, bytes):
        return data.decode("utf-8", errors="replace")
    text = getattr(v, "text", None)  # an ID3 text frame (TPE1, TXXX...) keeps its values in `.text`
    if isinstance(text, list):
        # `str(frame)` joins several values with NUL, which Postgres text refuses: join as lists do.
        return "; ".join(str(x) for x in text)
    return str(v)


def _has(tags: Mapping[str, object], key: str) -> bool:
    """Whether `tags` holds `key`; a key the container cannot hold is simply absent.

    Vorbis comments (FLAC, Ogg) raise `ValueError` on a key that is not plain ASCII, such as MP4's `©nam`,
    which every lookup tries before the Vorbis name: without this every tagged FLAC read as unreadable.
    """
    try:
        return key in tags
    except ValueError:
        return False


def extract_tags(tags: Mapping[str, object]) -> dict[str, str | None]:
    """Map a container's raw tag mapping onto the field names of `_KEYS` (None when absent)."""
    out: dict[str, str | None] = {}
    for field, keys in _KEYS.items():
        out[field] = None
        for k in keys:
            if _has(tags, k):
                v = tags[k]
                out[field] = "; ".join(_text(x) for x in v) if isinstance(v, list) else _text(v)
                break
    # An id tag that is present but empty carries no id.
    for field in _ID_FIELDS:
        out[field] = out[field] or None
    return out


def _advisory_code(v: object) -> int | None:
    """The integer an advisory tag holds: `rtng` is a list of ints, the others a list of text or a frame."""
    if isinstance(v, list):
        v = v[0] if v else None
    text = getattr(v, "text", None)  # an ID3 TXXX frame keeps its values in `.text`
    if isinstance(text, list):
        v = text[0] if text else None
    if v is None:
        return None
    if isinstance(v, int):
        return v
    try:
        return int(_text(v).strip())
    except ValueError:
        return None


def extract_advisory(tags: Mapping[str, object], title: str | None) -> Advisory | None:
    """The file's advisory: the tag when it says explicit or clean, else a title marker, else None.

    The title is read only when no advisory tag is set or the tag says 0 (none) or something unknown.
    """
    for k in _ADVISORY_KEYS:
        if _has(tags, k):
            code = _advisory_code(tags[k])
            advisory = _ADVISORY_CODES.get(code) if code is not None else None
            if advisory is not None:
                return advisory
            break
    m = _TITLE_MARKER.search(title or "")
    return Advisory(m.group(1).lower()) if m else None


def codec_of(audio: FileType) -> str | None:
    """The normalized codec (`CODECS`) of an opened mutagen file, from its type and stream info."""
    match audio:
        case FLAC() | OggFLAC():
            return "flac"
        case MP4():
            return "alac" if getattr(audio.info, "codec", "") == "alac" else "aac"
        case WAVE() | AIFF():
            return "pcm"
        case ASF():
            return "wmal" if "Lossless" in (getattr(audio.info, "codec_name", "") or "") else "wma"
        case MP3():
            return "mp3"
        case OggVorbis():
            return "vorbis"
        case OggOpus():
            return "opus"
    return None


def read_tags(path: Path) -> FileTags:
    """Open `path` with mutagen and return its tags and stream info; raises ValueError if unreadable."""
    audio = File(path)
    if audio is None:
        raise ValueError("Unsupported or corrupted file")
    raw = audio.tags or {}
    fields = extract_tags(raw)
    return FileTags(
        **fields,
        duration=audio.info.length,
        bitrate=getattr(audio.info, "bitrate", 0),
        codec=codec_of(audio),
        advisory=extract_advisory(raw, fields["title"]),
    )


def file_md5(path: Path) -> str:
    """Return the md5 hex digest of the whole file, streamed in 1 MiB chunks."""
    h = hashlib.md5(usedforsecurity=False)
    with path.open("rb") as f:
        while chunk := f.read(_HASH_CHUNK):
            h.update(chunk)
    return h.hexdigest()
