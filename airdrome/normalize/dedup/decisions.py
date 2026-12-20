"""The owner's decisions keyed by names, their mirror document, and the pure newest-wins pair resolver.

A decision names tracks by `(title, artist, album, album_artist, version)` — the raw columns of the
`Track` unique constraint, an empty version left out of the text — aliases by `(title, artist, album)`
and files by content hash, because ids do not survive a DB rebuild.
`resolve` turns pair decisions plus the live key -> track-id map into must-link components, cannot-links
and canon picks, independent of input order.
This module is pure: no session, no ORM at runtime.
"""

import json
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from typing import TYPE_CHECKING

from airdrome.enums import DecisionKind, DecisionOrigin, FollowMode, Verdict, VerdictTarget
from airdrome.normalize.norm import playlist_key


if TYPE_CHECKING:
    from airdrome.models import Track, TrackAlias


# The `Track` columns a track key is made of, in key order: the raw (not `_norm`) columns of its unique
# constraint. Adding a column to the natural key is a one-line change here.
TRACK_KEY_FIELDS: tuple[str, ...] = ("title", "artist", "album", "album_artist", "version")
# A track key's text and list forms leave an empty version out (four items, as before versions existed), so
# every key and the mirror of a library that labels nothing stay byte-identical; `parse_key` reads 4 or 5.
_UNVERSIONED = len(TRACK_KEY_FIELDS) - 1
# The `TrackAlias` columns an alias key is made of (its unique constraint; the alias has no service column).
ALIAS_KEY_FIELDS: tuple[str, ...] = ("title", "artist", "album")

# A track key: a str title, then str | None for each other field of `TRACK_KEY_FIELDS`.
type Key = tuple[str | None, ...]
# An alias key: str | None for each field of `ALIAS_KEY_FIELDS` (an alias title may be NULL).
type AliasKey = tuple[str | None, ...]


def track_key(t: Track) -> Key:
    """Return the natural key of a track from its raw (not `_norm`) columns."""
    return tuple(getattr(t, f) for f in TRACK_KEY_FIELDS)


def alias_key(a: TrackAlias) -> AliasKey:
    """Return the key of an alias, `(title, artist, album)`, from its raw columns."""
    return tuple(getattr(a, f) for f in ALIAS_KEY_FIELDS)


def key_list(k: Key | AliasKey) -> list[str | None]:
    """A key's list form: a full track key drops an empty trailing version; any other key is as is."""
    items = list(k)
    if len(items) == len(TRACK_KEY_FIELDS) and items[-1] == "":
        items.pop()
    return items


def key_text(k: Key | AliasKey) -> str:
    """Serialize a key to its one stored and compared form (compact JSON; None stays apart from "").

    A track key with an empty version is written as its four names (`key_list`).
    """
    return json.dumps(key_list(k), ensure_ascii=False, separators=(",", ":"))


def _parse_list(text: str | list, n: int, what: str) -> list:
    """The key's items as a list of `n` str | None; ValueError otherwise."""
    value = json.loads(text) if isinstance(text, str) else text
    if not isinstance(value, list) or len(value) != n:
        raise ValueError(f"{what} is a list of {n} items, got {value!r}")
    if any(v is not None and not isinstance(v, str) for v in value):
        raise ValueError(f"{what} holds str | None items, got {value!r}")
    return value


def parse_key(text: str | list) -> Key:
    """Parse a track key from its text form or the mirror's list form; ValueError unless a str title.

    Four items are an unversioned key (version ""), five carry a non-empty str version; always returns
    all five fields.
    """
    value = json.loads(text) if isinstance(text, str) else text
    n = _UNVERSIONED if isinstance(value, list) and len(value) == _UNVERSIONED else len(TRACK_KEY_FIELDS)
    value = _parse_list(value, n, "a track key")
    if not isinstance(value[0], str):
        raise ValueError(f"a track key starts with a str title, got {value!r}")
    if n == _UNVERSIONED:
        return (*value, "")
    if not (isinstance(value[-1], str) and value[-1]):
        # "" is written as four items and NULL is no version at all: either would be a second spelling.
        raise ValueError(f"a five-item track key ends with a non-empty version, got {value!r}")
    return tuple(value)


def parse_alias_key(text: str | list) -> AliasKey:
    """Parse an alias key from its text or list form; ValueError unless `ALIAS_KEY_FIELDS` str | None."""
    return tuple(_parse_list(text, len(ALIAS_KEY_FIELDS), "an alias key"))


def require_aware(decided_at: datetime) -> None:
    """Raise ValueError for a naive datetime (all decision times are tz-aware UTC)."""
    if decided_at.tzinfo is None or decided_at.utcoffset() is None:
        raise ValueError("decided_at must be timezone-aware")


@dataclass(frozen=True)
class Pair:
    """A same/different decision about two track keys (as key text), stored with a < b."""

    a: str
    b: str
    kind: DecisionKind
    decided_at: datetime
    origin: DecisionOrigin


def pair(x: str, y: str, kind: DecisionKind, decided_at: datetime, origin: DecisionOrigin) -> Pair:
    """Build a Pair with ordered ends; ValueError on identical ends or a naive `decided_at`."""
    if x == y:
        raise ValueError("a pair decision needs two different tracks")
    require_aware(decided_at)
    a, b = sorted((x, y))
    return Pair(a, b, kind, decided_at, origin)


@dataclass(frozen=True)
class Canon:
    """A choice of one track key (as text) as the main version of whatever group it ends up in."""

    track: str
    decided_at: datetime
    origin: DecisionOrigin


class Outcome(StrEnum):
    """What the resolver did with a pair decision."""

    ACCEPTED = "accepted"
    SUPERSEDED = "superseded"
    DEAD = "dead"


@dataclass(frozen=True)
class Resolution:
    """The resolver's output: components, cannot-links, canon picks and per-pair outcomes."""

    components: list[frozenset[int]]
    cannot_link: frozenset[frozenset[int]]
    canons: dict[int, datetime]
    outcomes: dict[tuple[str, str], Outcome]
    dead_canons: int


class _Walk:
    """Union-find over track ids where each root also holds the set of roots it is separated from."""

    def __init__(self) -> None:
        """Start with no tracks."""
        self.parent: dict[int, int] = {}
        self.sep: dict[int, set[int]] = {}

    def find(self, x: int) -> int:
        """Return the root of `x`, registering it on first sight."""
        if x not in self.parent:
            self.parent[x] = x
            self.sep[x] = set()
        root = x
        while self.parent[root] != root:
            root = self.parent[root]
        while self.parent[x] != root:  # path compression
            self.parent[x], x = root, self.parent[x]
        return root

    def same(self, x: int, y: int) -> bool:
        """Union the components of x and y; False (nothing changed) if they are separated."""
        rx, ry = self.find(x), self.find(y)
        if rx == ry:
            return True
        if ry in self.sep[rx]:
            return False
        self.parent[ry] = rx
        # Separations stay transitive: rx inherits ry's, and everyone who named ry now names rx.
        for s in self.sep.pop(ry):
            self.sep[s].discard(ry)
            self.sep[s].add(rx)
            self.sep[rx].add(s)
        return True

    def different(self, x: int, y: int) -> bool:
        """Separate the components of x and y; False (nothing changed) if they are already one."""
        rx, ry = self.find(x), self.find(y)
        if rx == ry:
            return False
        self.sep[rx].add(ry)
        self.sep[ry].add(rx)
        return True


def resolve(pairs: Iterable[Pair], canons: Iterable[Canon], live: Mapping[str, int]) -> Resolution:
    """Resolve decisions into components, cannot-links and canons; `live` maps key text -> id.

    Pairs are applied in this order: `decided_at` newest first; at equal `decided_at`, every `same`
    before any `different`; any remaining tie by (a, b) key order. A pair that contradicts what was
    already applied is SUPERSEDED. The order is total, so the result never depends on input order.
    """
    outcomes: dict[tuple[str, str], Outcome] = {}
    walk = _Walk()
    # Decisions sharing one timestamp come from one old group, where `same` pairs are explicit choices
    # and `different` pairs are only implied by not being in the group. They conflict only when a newer
    # decision already broke that old picture, and then the join should survive: same goes first.
    ordered = sorted(
        pairs,
        key=lambda p: (-p.decided_at.timestamp(), p.kind != DecisionKind.SAME, p.a, p.b),
    )
    for p in ordered:
        if p.a not in live or p.b not in live:
            outcomes[(p.a, p.b)] = Outcome.DEAD
            continue
        x, y = live[p.a], live[p.b]
        ok = walk.same(x, y) if p.kind == DecisionKind.SAME else walk.different(x, y)
        outcomes[(p.a, p.b)] = Outcome.ACCEPTED if ok else Outcome.SUPERSEDED

    members: dict[int, set[int]] = {}
    for track_id in walk.parent:
        members.setdefault(walk.find(track_id), set()).add(track_id)
    components = sorted((frozenset(m) for m in members.values() if len(m) >= 2), key=min)
    cannot_link = frozenset(
        frozenset((i, j))
        for r, others in walk.sep.items()
        for o in others
        for i in members[r]
        for j in members[o]
    )

    live_canons: dict[int, datetime] = {}
    dead_canons = 0
    for c in canons:
        if c.track not in live:
            dead_canons += 1
            continue
        track_id = live[c.track]
        if track_id not in live_canons or c.decided_at > live_canons[track_id]:
            live_canons[track_id] = c.decided_at
    return Resolution(components, cannot_link, live_canons, outcomes, dead_canons)


@dataclass(frozen=True)
class VerdictDecision:
    """A wanted / skip verdict on a track group (its canon's key text) or an alias (its key text)."""

    kind: VerdictTarget
    key: str
    verdict: Verdict
    note: str | None
    decided_at: datetime
    origin: DecisionOrigin


@dataclass(frozen=True)
class Reject:
    """The owner's "this alias matches no track of my library", on the alias's key text."""

    alias: str
    decided_at: datetime
    origin: DecisionOrigin


@dataclass(frozen=True)
class Bind:
    """The owner's "this alias is this track": the alias's key text and the track's key text."""

    alias: str
    track: str
    decided_at: datetime
    origin: DecisionOrigin


@dataclass(frozen=True)
class FilePair:
    """A decision about two files, named by their content hashes (stored with a < b); today only "same"."""

    a: str
    b: str
    kind: DecisionKind
    decided_at: datetime
    origin: DecisionOrigin


@dataclass(frozen=True)
class Label:
    """The owner's version label on one file, named by its content hash."""

    content_hash: str
    label: str
    decided_at: datetime
    origin: DecisionOrigin


def label(content_hash: str, text: str, decided_at: datetime, origin: DecisionOrigin) -> Label:
    """Build a Label; ValueError on an empty hash or label, or a naive `decided_at`."""
    if not (isinstance(content_hash, str) and content_hash):
        raise ValueError(f"a version label names a content hash, got {content_hash!r}")
    if not (isinstance(text, str) and text.strip()):
        raise ValueError(f"a version label is a non-empty str, got {text!r}")
    require_aware(decided_at)
    return Label(content_hash, text, decided_at, origin)


@dataclass(frozen=True)
class MainChoice:
    """The owner's "this file plays in its group", named by the file's content hash."""

    content_hash: str
    decided_at: datetime
    origin: DecisionOrigin


def main_choice(content_hash: str, decided_at: datetime, origin: DecisionOrigin) -> MainChoice:
    """Build a MainChoice; ValueError on an empty hash or a naive `decided_at`."""
    if not (isinstance(content_hash, str) and content_hash):
        raise ValueError(f"a main file choice names a content hash, got {content_hash!r}")
    require_aware(decided_at)
    return MainChoice(content_hash, decided_at, origin)


def file_pair(x: str, y: str, kind: DecisionKind, decided_at: datetime, origin: DecisionOrigin) -> FilePair:
    """Build a FilePair with ordered ends; ValueError on identical or empty hashes, or a naive time."""
    if not (x and y and isinstance(x, str) and isinstance(y, str)):
        raise ValueError(f"a file pair names two content hashes, got {x!r} and {y!r}")
    if x == y:
        raise ValueError("a file pair decision needs two different files")
    require_aware(decided_at)
    a, b = sorted((x, y))
    return FilePair(a, b, kind, decided_at, origin)


@dataclass(frozen=True)
class Follow:
    """The owner's follow of one source playlist, named by service and playlist name (`name_key` its key)."""

    service: str
    name_key: str
    name: str
    mode: FollowMode
    decided_at: datetime
    origin: DecisionOrigin


def follow(service: str, name: str, mode: FollowMode, decided_at: datetime, origin: DecisionOrigin) -> Follow:
    """Build a Follow keyed by `playlist_key(name)`; ValueError on an empty service or name, or naive time."""
    if not (isinstance(service, str) and service):
        raise ValueError(f"a follow names a service, got {service!r}")
    if not (isinstance(name, str) and name.strip()):
        raise ValueError(f"a follow names a playlist, got {name!r}")
    require_aware(decided_at)
    return Follow(service, playlist_key(name), name, FollowMode(mode), decided_at, origin)


# A seen track: `[provider, the source's own track id]`.
type SeenId = tuple[str, str]


@dataclass(frozen=True)
class Seen:
    """Every track one source playlist (service + name key) ever listed, sorted; mirrored: unrebuildable."""

    service: str
    name_key: str
    track_ids: tuple[SeenId, ...]


@dataclass(frozen=True)
class Decisions:
    """Every owner decision of one mirror document, each section sorted the way the document lists it."""

    pairs: list[Pair] = field(default_factory=list)
    canons: list[Canon] = field(default_factory=list)
    verdicts: list[VerdictDecision] = field(default_factory=list)
    rejects: list[Reject] = field(default_factory=list)
    file_pairs: list[FilePair] = field(default_factory=list)
    labels: list[Label] = field(default_factory=list)
    follows: list[Follow] = field(default_factory=list)
    seen: list[Seen] = field(default_factory=list)
    mains: list[MainChoice] = field(default_factory=list)
    binds: list[Bind] = field(default_factory=list)


_MBID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")


def parse_mbid(value: object) -> str:
    """A MusicBrainz id, lower-cased and stripped; ValueError unless it is a UUID string."""
    if not isinstance(value, str) or not _MBID.fullmatch(value.strip().lower()):
        raise ValueError(f"not a MusicBrainz id: {value!r}")
    return value.strip().lower()


def mbid_key(mbid: str) -> str:
    """The stored key text of a gap verdict (#56): the MusicBrainz id as a JSON string.

    JSON like every other key: the `jsonb` comparisons over `wantedverdict.key` may cast every row, kind
    filter or not, so a bare id would fail there. A JSON string never equals a track or alias key array.
    """
    return json.dumps(parse_mbid(mbid))


def parse_target_key(kind: VerdictTarget, text: str | list) -> str:
    """The key text of a verdict's target, parsed by its kind; ValueError on a malformed key.

    A gap's key is the bare MusicBrainz id in the document.
    """
    if kind.musicbrainz:
        return mbid_key(parse_mbid(text))
    return key_text(parse_key(text) if kind is VerdictTarget.TRACK else parse_alias_key(text))


V2 = 2
MIRROR_VERSION = 3


def is_legacy(data: object) -> bool:
    """True for the old version-less mirror shape (a dict with no "version")."""
    return isinstance(data, dict) and "version" not in data


def _parse_time(value: object) -> datetime:
    """Parse an ISO `decided_at`; ValueError when unparsable or naive."""
    if not isinstance(value, str):
        raise ValueError(f"decided_at must be an ISO string, got {value!r}")
    at = datetime.fromisoformat(value)  # ValueError on garbage
    require_aware(at)
    return at


def _dump_pairs_canons(pairs: Iterable[Pair], canons: Iterable[Canon]) -> dict:
    """The `pairs` and `canons` sections, pairs sorted by (a, b) and canons by track."""
    return {
        "pairs": [
            {
                "a": key_list(parse_key(p.a)),
                "b": key_list(parse_key(p.b)),
                "kind": p.kind.value,
                "decided_at": p.decided_at.isoformat(),
                "origin": p.origin.value,
            }
            for p in sorted(pairs, key=lambda p: (p.a, p.b))
        ],
        "canons": [
            {
                "track": key_list(parse_key(c.track)),
                "decided_at": c.decided_at.isoformat(),
                "origin": c.origin.value,
            }
            for c in sorted(canons, key=lambda c: c.track)
        ],
    }


def dump_v2(pairs: Iterable[Pair], canons: Iterable[Canon]) -> dict:
    """Build the v2 document (pairs and canons only): what the one-off group migration writes."""
    return {"version": V2, **_dump_pairs_canons(pairs, canons)}


def _target_list(kind: VerdictTarget, key: str) -> list | str:
    """A verdict target's key text back in the document's form: a list, or a gap's bare MusicBrainz id."""
    if kind.musicbrainz:
        return json.loads(key)
    return key_list(parse_key(key) if kind is VerdictTarget.TRACK else parse_alias_key(key))


def dump_v3(d: Decisions) -> dict:
    """Build the v3 mirror document from every decision, each section in a deterministic order."""
    return {
        "version": MIRROR_VERSION,
        **_dump_pairs_canons(d.pairs, d.canons),
        "verdicts": [
            {
                "kind": v.kind.value,
                "key": _target_list(v.kind, v.key),
                "verdict": v.verdict.value,
                "note": v.note,
                "decided_at": v.decided_at.isoformat(),
                "origin": v.origin.value,
            }
            for v in sorted(d.verdicts, key=lambda v: (v.kind.value, v.key))
        ],
        "rejects": [
            {
                "alias": list(parse_alias_key(r.alias)),
                "decided_at": r.decided_at.isoformat(),
                "origin": r.origin.value,
            }
            for r in sorted(d.rejects, key=lambda r: r.alias)
        ],
        "binds": [
            {
                "alias": list(parse_alias_key(b.alias)),
                "track": key_list(parse_key(b.track)),
                "decided_at": b.decided_at.isoformat(),
                "origin": b.origin.value,
            }
            for b in sorted(d.binds, key=lambda b: b.alias)
        ],
        "file_pairs": [
            {
                "a": f.a,
                "b": f.b,
                "kind": f.kind.value,
                "decided_at": f.decided_at.isoformat(),
                "origin": f.origin.value,
            }
            for f in sorted(d.file_pairs, key=lambda f: (f.a, f.b))
        ],
        "labels": [
            {
                "content_hash": lb.content_hash,
                "label": lb.label,
                "decided_at": lb.decided_at.isoformat(),
                "origin": lb.origin.value,
            }
            for lb in sorted(d.labels, key=lambda lb: lb.content_hash)
        ],
        "mains": [
            {"content_hash": m.content_hash, "decided_at": m.decided_at.isoformat(), "origin": m.origin.value}
            for m in sorted(d.mains, key=lambda m: m.content_hash)
        ],
        "follows": [
            {
                "service": f.service,
                "playlist": f.name,
                "mode": f.mode.value,
                "decided_at": f.decided_at.isoformat(),
                "origin": f.origin.value,
            }
            for f in sorted(d.follows, key=lambda f: (f.service, f.name_key))
        ],
        "seen": [
            {
                "service": sn.service,
                "playlist": sn.name_key,
                "tracks": [list(t) for t in sorted(sn.track_ids)],
            }
            for sn in sorted(d.seen, key=lambda sn: (sn.service, sn.name_key))
        ],
    }


def _seen_ids(value: object) -> tuple[SeenId, ...]:
    """A seen set's `tracks` list as sorted unique pairs; ValueError on anything but `[str, str]` items."""
    if not isinstance(value, list):
        raise ValueError(f"a seen set's tracks are a list, got {value!r}")
    ids: set[SeenId] = set()
    for item in value:
        if not (isinstance(item, list) and len(item) == 2 and all(isinstance(x, str) and x for x in item)):
            raise ValueError(f"a seen track is [provider, id], got {item!r}")
        ids.add((item[0], item[1]))
    return tuple(sorted(ids))


def _load_sections(data: dict) -> Decisions:
    """Read every section present in `data` (a missing one is empty); ValueError on anything malformed.

    Later formats add sections without a version bump, so a key this reader does not know is ignored.
    """
    try:
        pairs = [
            pair(
                key_text(parse_key(e["a"])),
                key_text(parse_key(e["b"])),
                DecisionKind(e["kind"]),
                _parse_time(e["decided_at"]),
                DecisionOrigin(e["origin"]),
            )
            for e in data.get("pairs", [])
        ]
        canons = [
            Canon(key_text(parse_key(e["track"])), _parse_time(e["decided_at"]), DecisionOrigin(e["origin"]))
            for e in data.get("canons", [])
        ]
        verdicts = []
        for e in data.get("verdicts", []):
            kind = VerdictTarget(e["kind"])
            note = e.get("note")
            if note is not None and not isinstance(note, str):
                raise ValueError(f"a verdict note is a str or null, got {note!r}")
            verdicts.append(
                VerdictDecision(
                    kind,
                    parse_target_key(kind, e["key"]),
                    Verdict(e["verdict"]),
                    note,
                    _parse_time(e["decided_at"]),
                    DecisionOrigin(e["origin"]),
                )
            )
        rejects = [
            Reject(
                key_text(parse_alias_key(e["alias"])),
                _parse_time(e["decided_at"]),
                DecisionOrigin(e["origin"]),
            )
            for e in data.get("rejects", [])
        ]
        binds = [
            Bind(
                key_text(parse_alias_key(e["alias"])),
                key_text(parse_key(e["track"])),
                _parse_time(e["decided_at"]),
                DecisionOrigin(e["origin"]),
            )
            for e in data.get("binds", [])
        ]
        file_pairs = [
            file_pair(
                e["a"],
                e["b"],
                DecisionKind(e["kind"]),
                _parse_time(e["decided_at"]),
                DecisionOrigin(e["origin"]),
            )
            for e in data.get("file_pairs", [])
        ]
        labels = [
            label(e["content_hash"], e["label"], _parse_time(e["decided_at"]), DecisionOrigin(e["origin"]))
            for e in data.get("labels", [])
        ]
        mains = [
            main_choice(e["content_hash"], _parse_time(e["decided_at"]), DecisionOrigin(e["origin"]))
            for e in data.get("mains", [])
        ]
        follows = [
            follow(
                e["service"],
                e["playlist"],
                FollowMode(e["mode"]),
                _parse_time(e["decided_at"]),
                DecisionOrigin(e["origin"]),
            )
            for e in data.get("follows", [])
        ]
        seen = []
        for e in data.get("seen", []):
            if not (isinstance(e["service"], str) and isinstance(e["playlist"], str) and e["playlist"]):
                raise ValueError(f"a seen set names a service and a playlist, got {e!r}")
            seen.append(Seen(e["service"], playlist_key(e["playlist"]), _seen_ids(e["tracks"])))
    except (KeyError, TypeError, AttributeError) as exc:
        raise ValueError(f"malformed decision document: {exc!r}") from exc
    return Decisions(
        sorted(pairs, key=lambda p: (p.a, p.b)),
        sorted(canons, key=lambda c: c.track),
        sorted(verdicts, key=lambda v: (v.kind.value, v.key)),
        sorted(rejects, key=lambda r: r.alias),
        sorted(file_pairs, key=lambda f: (f.a, f.b)),
        sorted(labels, key=lambda lb: lb.content_hash),
        sorted(follows, key=lambda f: (f.service, f.name_key)),
        sorted(seen, key=lambda sn: (sn.service, sn.name_key)),
        sorted(mains, key=lambda m: m.content_hash),
        sorted(binds, key=lambda b: b.alias),
    )


def load_v2(data: dict) -> tuple[list[Pair], list[Canon]]:
    """Read a v2 mirror document into sorted pairs and canons; ValueError on anything malformed."""
    if not isinstance(data, dict) or data.get("version") != V2:
        raise ValueError(f"not a version {V2} decision document")
    d = _load_sections({"pairs": data.get("pairs"), "canons": data.get("canons")})
    return d.pairs, d.canons


def load_v3(data: object) -> Decisions:
    """Read a v3 mirror document into every decision; ValueError on anything malformed."""
    if not isinstance(data, dict) or data.get("version") != MIRROR_VERSION:
        raise ValueError(f"not a version {MIRROR_VERSION} decision document")
    return _load_sections(data)


def load_document(data: object) -> Decisions:
    """Read a v2 or v3 decision document; ValueError on any other shape (the old version-less one too)."""
    if isinstance(data, dict) and data.get("version") == V2:
        return Decisions(*load_v2(data))
    return load_v3(data)
