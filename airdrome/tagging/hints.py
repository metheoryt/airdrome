"""The two hint ids airdrome writes, only on workspace copies (#66, docs/model.md *Tagging workspace*).

A file carrying `MusicBrainz Album Id` and `MusicBrainz Release Track Id` is placed by Picard onto that
track of that release by itself when loaded. These are the only tags airdrome ever writes, and only into
the copies under the tagging workspace: Picard writes the real tags on the owner's Save.
"""

from pathlib import Path

from mutagen import File
from mutagen.aiff import AIFF
from mutagen.asf import ASF
from mutagen.id3 import TXXX
from mutagen.mp3 import MP3
from mutagen.mp4 import MP4, MP4FreeForm
from mutagen.wave import WAVE


ALBUM_ID = "MusicBrainz Album Id"
RELEASE_TRACK_ID = "MusicBrainz Release Track Id"
# Vorbis comment (FLAC, Ogg, Opus) names Picard uses for the two ids.
_VORBIS = {ALBUM_ID: "musicbrainz_albumid", RELEASE_TRACK_ID: "musicbrainz_releasetrackid"}


def write_hints(path: Path, release_mbid: str, track_mbid: str) -> None:
    """Write the release id and the release track id into `path`, in its container's own form."""
    audio = File(path)
    if audio is None:
        raise ValueError(f"cannot write tags into {path.name}")
    values = {ALBUM_ID: release_mbid, RELEASE_TRACK_ID: track_mbid}
    if audio.tags is None and not isinstance(audio, ASF):
        audio.add_tags()
    tags = audio.tags
    assert tags is not None
    match audio:
        case MP3() | WAVE() | AIFF():  # ID3, the WAV / AIFF ones in their ID3 chunk
            for name, v in values.items():
                tags.setall(f"TXXX:{name}", [TXXX(encoding=3, desc=name, text=[v])])
        case MP4():
            for name, v in values.items():
                tags[f"----:com.apple.iTunes:{name}"] = [MP4FreeForm(v.encode())]
        case ASF():
            for name, v in values.items():
                tags[f"MusicBrainz/{name.removeprefix('MusicBrainz ')}"] = [v]
        case _:  # Vorbis comments: FLAC, Ogg Vorbis, Opus
            for name, v in values.items():
                tags[_VORBIS[name]] = [v]
    audio.save()
