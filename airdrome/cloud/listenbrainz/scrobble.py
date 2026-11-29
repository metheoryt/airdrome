import io
import zipfile
from collections.abc import Iterable, Iterator
from datetime import datetime
from pathlib import Path

from pydantic import BaseModel, model_validator

from airdrome.enums import Source
from airdrome.models import TrackAlias
from airdrome.scrobbles.parser import ScrobbleParser, ScrobbleRecord


NAVIDROME_CLIENT = "navidrome"


class ListenBrainzScrobble(BaseModel):
    track_name: str
    artist_name: str
    release_name: str | None = None
    listened_at: datetime
    submitted_mbid: str | None = None  # additional_info.recording_mbid: sent by the player
    mapped_mbid: str | None = None  # mbid_mapping.recording_mbid: ListenBrainz's own text match
    submission_client: str | None = None  # additional_info.submission_client: the app that sent it

    @property
    def platform(self) -> Source:
        """Navidrome for a listen Navidrome sent (docs/model.md *Where plays come from*), else LB."""
        # Navidrome's ListenBrainz agent sends `submission_client = consts.AppName` ("navidrome").
        if (self.submission_client or "").casefold() == NAVIDROME_CLIENT:
            return Source.NAVIDROME
        return Source.LISTENBRAINZ

    @model_validator(mode="before")
    @classmethod
    def extract_data(cls, data: dict) -> dict:
        meta = data["track_metadata"]
        # Both blocks are optional, and either may be present-but-null.
        additional = meta.get("additional_info") or {}
        mapping = meta.get("mbid_mapping") or {}
        return {
            "track_name": meta["track_name"],
            "artist_name": meta["artist_name"],
            "release_name": meta.get("release_name"),
            "listened_at": data["listened_at"],
            "submitted_mbid": additional.get("recording_mbid") or None,
            "mapped_mbid": mapping.get("recording_mbid") or None,
            "submission_client": additional.get("submission_client") or None,
        }


def _parse_jsonl_lines(lines: Iterator[str]) -> Iterator[ListenBrainzScrobble]:
    for line in lines:
        line = line.strip()
        if line:
            yield ListenBrainzScrobble.model_validate_json(line)


def get_lb_records(path: Path) -> Iterator[ListenBrainzScrobble]:
    if path.is_file():
        with zipfile.ZipFile(path) as z:
            for entry in sorted(z.namelist()):
                if not entry.startswith("listens/") or not entry.endswith(".jsonl"):
                    continue
                with z.open(entry) as f:
                    yield from _parse_jsonl_lines(io.TextIOWrapper(f, encoding="utf-8"))
    else:
        listens_dir = path / "listens" if (path / "listens").is_dir() else path
        for jsonl_file in sorted(listens_dir.rglob("*.jsonl")):
            with open(jsonl_file, encoding="utf-8") as f:
                yield from _parse_jsonl_lines(f)


def to_record(listen: ListenBrainzScrobble) -> ScrobbleRecord:
    """The scrobble record of one listen, from the export or the API alike."""
    return ScrobbleRecord(
        TrackAlias(artist=listen.artist_name, album=listen.release_name, title=listen.track_name),
        listen.listened_at,
        submitted_mbid=listen.submitted_mbid,
        mapped_mbid=listen.mapped_mbid,
        platform=listen.platform,
    )


class ListenBrainzScrobbleParser(ScrobbleParser):
    platform = Source.LISTENBRAINZ

    def __init__(self, path: Path) -> None:
        self.path = path

    def _iterate_scrobbles(self) -> Iterator[ScrobbleRecord]:
        for record in get_lb_records(self.path):
            yield to_record(record)


class ListenBrainzListParser(ScrobbleParser):
    """Listens already fetched (from the API), stored the way the export's are."""

    platform = Source.LISTENBRAINZ

    def __init__(self, listens: Iterable[ListenBrainzScrobble]) -> None:
        self.listens = listens

    def _iterate_scrobbles(self) -> Iterator[ScrobbleRecord]:
        for listen in self.listens:
            yield to_record(listen)
