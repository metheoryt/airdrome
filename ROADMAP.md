# Airdrome Roadmap

The single place to track to-do ideas, open design questions, and agreed-but-unbuilt
work. Code-level "how it works today" lives in [CLAUDE.md](CLAUDE.md); this file is for
what we *want to do next*.

**For agents:** skim this file at the start of any non-trivial task so suggestions line
up with the plan. When a new idea surfaces in conversation — a feature, a "we should
eventually…", a design we settle on but won't build yet — **ask whether to add it here**,
and if yes, drop it under the right section with a status marker. When an item ships,
fold the durable design into CLAUDE.md and remove it here.

Status legend: 💡 idea (unscoped) · 🧭 designed (settled, not built) · 🔨 in progress ·
🅿️ parked. Done items are deleted, not checked off — git history is the archive.

---

## Now

The immediate, next-up work.

- **Next: the Spotify library importer** (💡 under *Ingest sources*; unblocked — the real export
  arrived 2026-09-16, field mapping in the MCP spec's *Spotify library importer*). The MCP server
  v1 with `wanted` shipped 2026-10-18 (`airdrome mcp`; current state in CLAUDE.md, design in
  [docs/superpowers/specs/2026-10-18-airdrome-mcp-design.md](docs/superpowers/specs/2026-10-18-airdrome-mcp-design.md));
  the importer makes part 1 of `wanted` cover Spotify liked songs + own playlists.
- 💡 **Public access to the MCP server** via latitude / cyphy.kz — the same secret token link
  (owner: no OAuth, single user), so claude.ai and the phone can reach it.
- **Order agreed (owner, 2026-10-18):** pair-decision storage (shipped) → Spotify
  library importer → MCP playlist tools → MCP duplicate review (both below, under *MCP server —
  next on the server*). The importer first because `wanted` part 1 is incomplete without it;
  playlists before duplicates because they need no storage change.

### MCP server — follow-ups from the v1 review (2026-10-18)

A read of the shipped server with fresh eyes. These wait for the owner's verdict after trying it
(he judges by use, not by imagining).

- 💡 **Part 2 is assembled in Python per call.** `wanted_scrobbled` builds all ~51k rows (track
  groups + collapsed unmatched aliases), filters, sorts and slices in Python: 2 s per page, 3.1 s
  at `limit=200`. Fine on localhost, will drag over the network / on the phone. Push the verdict
  filter, the sort and the page into SQL (a UNION of the two row kinds), or materialize the list.
- 💡 **Point edits replan the whole library (owner-accepted, 2026-10-18).** `edits._decide` runs
  `plan_dedup` over every track so an edit equals the next `dedup`; measured ~0.19 s at 1,600 tracks +
  300 pairs, extrapolated ~2 s at ~16k tracks. Measure on the live-size DB at rollout and scope the
  replan if it is slow.
- 💡 **`reject_aliases` vs. verdict `skip` read alike** ("not this track" vs. "don't want it"). The
  docstrings disambiguate; a rename to `unbind_aliases` would make the tool list self-explanatory.
- 💡 **Rank part 2 by listening days, not raw plays (owner, 2026-10-18).** A track left on repeat
  inflates its count: "Crickets in the Rain" (an Apple sleep-sounds EP) has 263 plays from four
  nights, 45–80 a night, and tops the list over tracks played for years. Sort by distinct days with
  a play (keep `plays` and `months` in the row); a repeat loop then counts as the nights it ran.
- 💡 **Blank-artist unmatched rows never get `similar_with_file`** (e.g. "Crickets in the Rain",
  263 plays): the score is half title, half artist, and a blank artist scores 0, so the 0.6 bar
  is unreachable. Either score on title alone when the artist is blank, or say so in the row.
- Note, not a task: `claude mcp list` / `claude mcp get airdrome` print the registered URL, token
  included, to the terminal. Known and accepted for a localhost single-user link; rotate the
  token if a transcript leaks.

- 🧭 **Playlist editing tools (`merge` + `dedup-members`).** A new `playlists` command
  group: `merge <base> <other>...` folds human-specified near-duplicate playlists into one
  (tombstone table keeps it durable across re-`land`); `merge --same-name` auto-groups by
  name (newest anchors), replacing `land --merge-playlists`; `dedup-members [<name>...]`
  collapses canon-duplicate member rows. Pure canonical-hub edits — `sync` carries them out.
  Full design + the data that scoped it:
  [docs/design/playlist-tools.md](docs/design/playlist-tools.md).
  - **Migration the design predates: the merges already in the DB are recorded nowhere.**
    `merge_by_name=True` folds an absorbed source playlist in *without* giving it a canonical
    of its own — its `SourcePlaylist` row survives untouched and the surviving canonical keeps
    only the newest `source_id`. That is stable while the flag stays (a second
    `--merge-playlists` run skips the absorbed names via the `preexisting_ids` guard, creating
    nothing), but the first `land` *without* it runs `_unify_per_source`, which keys on
    `(platform, source_id)` and mints a fresh canonical for every absorbed source — silently
    taking the merges apart. The 2026-09-09 rebuild is in exactly this state: 317 canonicals
    from 766 source playlists, every collapse implicit. So removing the flag (decision #2) has
    to backfill a `playlist_merge` tombstone for each source playlist that currently holds no
    canonical of its own, in the same change.

- 💡 **`land` step 3/4 (alias→track matching) is slow.** Re-measured 2026-10-17 on a rebuild of
  the live library: **42:51** for 79,051 aliases (26,764 matched) — the alias ladder (submitted id → exact → fuzzy)
  left it about where it was (~48 min on 2026-09-09).
  Unprofiled — measure before assuming. (Step 1's ~40-minute `ILIKE` storm is gone: the identity
  ladder's in-memory path index binds the live library's files in ~2 min.)

### MCP server — next on the server (owner, 2026-10-18)

Both stay point edits on one playlist or one group; `sync`, `land` and `dedup` remain CLI-only
(the v1 spec's rule).

- 💡 **Playlist tools.** The model is ready for them: Airdrome is the hub, `sync` carries hub
  edits to Navidrome, and `land` never re-unions an existing playlist, so an MCP edit survives
  every later run. "Which playlists hold this track" is already on the track card.
  - *Reads:* list playlists (name, size, sources), a playlist's members, find by name, **compare
    two playlists** (shared / only in A / only in B).
  - *Edits:* add / remove a track, create, rename, delete a playlist.
  - *From the 🧭 design above:* `merge <base> <other>...` and `dedup-members` as tools — judgment
    work where an AI proposing and the owner confirming beats a CLI flag. **Carries the same
    migration debt:** the by-name merges already in the DB are recorded nowhere, and the first
    `land` without `--merge-playlists` takes them apart; the `playlist_merge` tombstone backfill
    lands in the same change.
  - Size: about two days.
- 💡 **A web app for the owner's queues** (owner, 2026-11-28): unsure duplicates, censored pairs,
  playlists to follow and their modes, the quality target, settings — edited in a browser. Revisits
  the 2026-10-18 call ("the TUI goes, work goes through MCP"): judging explicit vs clean needs
  listening to both side by side, which a chat cannot do. Same domain functions as MCP; MCP stays.
- 💡 **Duplicate review.** v1 has *same* / *different*; missing is what the removed `dedup -r` TUI did:
  - *A review queue:* automatic groups ranked by confidence, groups whose members carry two
    recording ids, fingerprint matches rejected only by the duration gap, decisions naming a
    track no longer in the library (dead).
  - *Edits:* confirm an automatic group, choose the canon, reset a group, resolve a dead-member
    group.
  - Builds on the pair-decision storage (`CanonChoice` already exists; its MCP writer lands here).

---

## Identity & acquisition (architecture review, 2026-10-16)

The review's one finding: the three places that still feel off — iTunes-shaped file binding,
the playlist 3-way merge, the size of dedup — share a cause. **Track identity is built from
strings and paths, and every subsystem patches that its own way** (`ILIKE` on a rebuilt Apple
path, weighted `pg_trgm`, the exact 4-tuple unique key, flag-set buckets). The items below are
one programme. **Decided 2026-10-16 (build order):** (1) identity ladder + fingerprints,
(2) `wanted`, (3) Spotify as a live remote. The 🧭 items are settled; 💡 ones still want their own
discussion. **(1) is built (2026-10-17)** — current state in CLAUDE.md *Identity ladder*, design
and acceptance numbers in [docs/design/identity-ladder.md](docs/design/identity-ladder.md); still
open from it: upgrading an agreeing binding's method, relocation on re-bind (fs-reconcile #12),
writing ids into tags, `organize` layouts other than Apple's.

Live numbers that scoped it (2026-10-16): 13,243 canonical tracks after dedup, **6,879 of them
with no file anywhere in their group**; 6,986 files, all bound; 202,584 plays; 26,745 / 79,051
aliases matched. The file-less half is mostly streaming pass-through (tracks played once or
twice and never added), but it also hides unmatched duplicates of tracks that *were* listened
to, and the odd gem that never reached the library — so it is classified, never cut by play
count alone.

- 💡 **Release identity: one release, one spelling (owner, 2026-10-19).** Track dedup does not unify
  releases. There is no Album entity, and an album is a string on each track, so Navidrome builds a
  release from each main file's tags. One release then splits across spellings. Example:
  "Points of Authority / 99 Problems / One Step Closer" exists as *Collision Course* (2004,
  "Jay-Z and Linkin Park"), *Collision Course - EP* ("JAY-Z & LINKIN PARK", today's streaming form)
  and an "Explicit Version" (Jay-Z). Needs:
  - a release grouping: MusicBrainz release-group id, else album + album artist normalized for case
    and look-alike letters (Jay-Z's current spelling swaps a Latin letter for a homoglyph);
  - one spelling chosen per release, not per track;
  - `organize` writing that spelling into the tags.
  - **a decision re-key step.** Changing the spelling of title, artist, album or album artist changes
    a track's natural key, so the stored decisions (`PairDecision`, `CanonChoice`) that name the old key
    must be re-keyed with it, or they go dead (`status` → Dedup → Dead).
  **Default spelling: the one at release time, not today's streaming form (owner: "так честнее").**
- 💡 **`wanted` — the file-less tracks as a first-class list, classified.** Signals, not a play
  threshold: plays spread over months vs. one session, membership in any playlist, loved /
  rated, present in a *library* source (Apple XML / Spotify saved) vs. streaming-history only,
  and an unresolved near-duplicate of a track that has a file (run the ghost dedup first).
  Reasons `missing` and `upgrade` (bitrate under a cutoff). Output feeds the acquisition loop
  below and the Telegram bot's upload feature.
- 💡 **Acquisition loop over Soulseek.** `wanted` → CSV for `slsk-batchdl`, or `slskd`'s REST
  API directly → drop folder → `ingest_one` (fs-reconcile layer 3) → fingerprint confirms it is
  the wanted recording. Soulseek is the right network for single tracks; torrents are not.
  **Avoid Lidarr**: its metadata server was down or rate-limited through 2025–2026 (issue
  #5498, reopened 2026-01). Reference designs: Soularr (`cutoff_unmet` = upgrades),
  DroppedNeedle v2 (2026-07, Lidarr-free wanted→slskd→tag→organize→auto-upgrade).
- 🧭 **Spotify as a live source (read-only); pushing to it is a manual command.** Reversed
  2026-11-28 (owner, `docs/model.md`): the 2026-10-16 call was a bidirectional `writable` Spotify
  remote; now every streaming service is a source airdrome reads and never syncs into. Spotify's Web
  API makes it a live source polled instead of a snapshot import; Apple Music is the same kind of
  remote, an export until its API is usable. Navidrome stays the one read-write remote. Copying a
  playlist into a streaming service is a one-off command. Loved / ratings then want the parked
  "extend the hub model to tracks" item.
- 💡 **Scrobbles going forward: multi-scrobbler → ListenBrainz; Airdrome backfills history only.**
  multi-scrobbler forwards live plays from Spotify, Apple Music and Subsonic/Navidrome (~33
  sources). Reinforces the Last.fm/Spotify importer sunset under *Ingest sources*.
- 💡 **Open: PostgreSQL → SQLite + in-memory fuzzy (rapidfuzz).** Postgres is required only for
  `pg_trgm`, and the 40-minute `land` shows the indexes are not carrying the load at 16k tracks.
  One file, no Docker, is the beets-like feel. Decide after the identity ladder lands — it
  changes how much fuzzy matching is left.
- 🅿️ **beets as the library layer** (import / organize / `chroma` fingerprints / `duplicates`
  with `duplicate_action: upgrade`, 2.14) with Airdrome reduced to history + playlists +
  Navidrome writes. Would halve Airdrome but beets wants to own the layout. Revisit only if the
  library half still feels heavy after the identity ladder.
- Reference points from the 2026-10 survey: Navidrome 0.64 (plugins since 0.61, faster m3u
  import, smart playlists still beta, no play-count import — the direct SQLite write stays);
  NaviSync (Last.fm → Navidrome plays), NaviSpot / navify (Spotify playlists → Subsonic with a
  missing-track report); Picard 3.0 (`picard-cli`, plugin API). No project found with a
  per-remote base for playlist reconcile — that part is Airdrome's own.

---

## Playlist management

Navidrome is a player, not a library manager, and playlists are the one entity Airdrome
can't shape indirectly through file tags (unlike track metadata). So playlists need a
first-class management story of their own. **Built (2026-06-08):** `airdrome sync` reconciles
playlists across remotes — Airdrome as hub, every peer a remote with a per-`(playlist, remote)`
base, and conflicts auto-resolved per track by the last remote that edited it. "How it works
today" lives in CLAUDE.md *Playlist reconcile*; the long-form rationale + rejected alternatives are in
[docs/design/playlist-reconcile.md](docs/design/playlist-reconcile.md).
`land --rebuild-playlists` still nukes and rebuilds from source.

Where playlists are edited (2026-10-16): Spotify / Apple Music *and* Navidrome, both live — see
*Identity & acquisition* for what that settles (the 3-way engine stays; Spotify becomes a live
writable remote).

- 💡 **Backend orphan cleanup after merge.** When `playlists merge` absorbs a playlist, its
  Navidrome counterpart is left as a stale orphan (its `PlaylistLink` is gone, so `sync` neither
  updates nor deletes it). Deleting backend playlists that no longer map to any canonical is its own
  concern with its own risk surface. See [docs/design/playlist-tools.md](docs/design/playlist-tools.md)
  *Follow-up*.

- 🅿️ **Parked (own discussion): extend the hub/remotes/base model to tracks** (metadata,
  ratings, loved, play history reconciled per-remote against a base). Same engine as the
  playlist reconcile, richer conflict surface (which *field* wins, not just membership). Play
  counts already flow one-way via `navi push` stats; the general version makes that base-aware.
  See [docs/design/playlist-reconcile.md](docs/design/playlist-reconcile.md) for the parked note.

### Complementary editing tools (independent of the above)

- 💡 **m3u round-trip.** Export resolved playlists as `.m3u`, edit in any external tool,
  re-import. Pro: zero bespoke UI. Con: needs stable file-path ↔ Track resolution on
  re-import, and on-disk paths must match the organized library.
- 💡 **More playlist tools in the CLI.** `merge` + `dedup-members` are designed (see *Now*);
  rename, split, reorder remain unscoped ideas. Reorder fights reconcile decision #2 (ordering
  is not a semantic), so it needs its own justification. Keeps everything in the canonical model.

---

## Telegram bot

A bot to manage the Airdrome library from the phone. Built incrementally, one feature at
a time.

### Feature 1 — "Upload a file for a track" 💡

Goal: fill in missing audio files for tracks that have play history but no file on disk
(the long tail of "I listened to this a lot but never had the file").

Flow:

1. User uploads a music file to the bot.
2. Bot downloads it, analyzes it (Mutagen tags, same path as `TrackFile.enrich()` /
   the folder scanner), and verifies/updates the file's tags.
3. System searches for a matching `Track`. A match can also be **pre-selected** before
   upload — the user picks the target track first, then sends the file for it.
4. Track discovery in the bot, two ways:
   - **Search** by title/artist.
   - **Browse handy lists**, e.g. *"top listens without any file"* — high-play-count
     tracks that have no bound `TrackFile`. (Feasible against current models: `Track`
     play history via `TrackPlay`/aliases, file presence via `TrackFile`.)
5. If the track **already has a file**, the bot sends the existing file back with its
   metadata and prompts for what to do with the *uploaded* one:
   - **Delete** the upload,
   - **Move to Copies** (ties into the `copies_dir` concept from the reconcile design), or
   - **Leave** — keep the existing file, discard the upload.

Open questions: where uploaded files land before binding (a staging/watch folder?
overlaps with the reconcile `watch` design), how tag verification decides accept vs.
correct, auth (single-user — lock to one Telegram user id), and how this rides on the
not-yet-built `ingest_one()` per-file pipeline.

Later bot features: TBD — capture them here as they come up.

---

## Filesystem ⇄ Airdrome reconcile (🧭 designed, not built)

A settled design for self-repairing organize, a watch folder, and a tag `reconcile`
pipeline. Core mental model is three hops; organize is only the last:
`file tags --enrich--> TrackFile metadata --unify--> Track identity --organize--> disk location`.
Tag changes do nothing physical until they reach the Track.

Full design — 12 settled decisions and the three-layer build order — lives in
[docs/design/fs-reconcile.md](docs/design/fs-reconcile.md). Headlines:

- Self-repairing organize via a per-file location state machine (move from `absolute_path`,
  report missing rather than fabricate); ships first as a standalone layer.
- A `content_hash` (full-file md5) column on `TrackFile` for watch idempotency.
- `ingest_one()` per-file pipeline + `watch` (poll first, `watchdog` later) + a `reconcile`
  command (re-enrich → unify → organize). This underpins the Telegram bot's upload feature.

---

## Ingest sources

- 🧭 **Sunset the Last.fm and Spotify scrobble importers; ListenBrainz is the one scrobble
  entrance.** ListenBrainz imports listens *from* Last.fm, Spotify and friends, so anything
  those importers could read is reachable through a ListenBrainz export — including a history
  that predates the ListenBrainz account, which is backfilled there and then exported. Two
  parsers for the same plays is not redundancy we get anything for.

  **The measurement that settled it (2026-09-09, live library).** Sampling 300 dated rows of
  the real Last.fm CSV against the imported ListenBrainz history: **300/300 already present
  within ±90 s, but only 4/300 to the second.** The CSV is minute-resolution and
  `get_fresh_scrobbles` dedupes on the exact timestamp (see CLAUDE.md), so importing it would
  have added ~200k duplicate plays that nothing downstream catches. ListenBrainz is also a
  strict superset in range and volume: 2011-04-17 → 2026-06-06 / 221,601 plays, against the
  CSV's 201,456 dated rows ending 2025-12-28. **And that CSV was never an official export** —
  it came from a third-party site that crawled Last.fm, so `LastFmImporter.detect`'s
  "headerless artist,album,track,date" signature encodes one unofficial scraper's shape, not
  a format Last.fm publishes.

  **Removal is clean because both are scrobble-only** (`provides = DataKind.SCROBBLES`, no
  tracks or playlists): delete `cloud/lastfm/`, `LastFmImporter`, `SpotifyImporter` and their
  imports in `ingest/sources.py`, and the `lastfm` value from `import --as`. It also retires
  two loose auto-detect signatures — a headerless 4-column CSV and a bare JSON record list —
  that can only ever mis-claim someone's file.

  **`cloud/spotify/` is not deleted wholesale** — see the library importer below. Only its
  scrobble half goes (`scrobbles.py`: `SpotifyScrobbleParser`, `get_spotify_streaming_history`,
  `get_spotify_scrobbles`, `SpotifyRecord`). If the library importer lands, it inherits the
  `spotify` name and the `--as spotify` value, and their meaning changes with it: **the
  streaming-history export stops being an accepted input** and `detect` keys on the library
  files instead. Retire the scrobble half in the same change that adds the library one, or
  `--as spotify` silently means the wrong thing in between.

  **What stays, and why:** `_ScrobbleImporter` (still two subclasses) and `apple_ms`, which is
  not a scrobble-only source — it carries `TRACKS | PLAYLISTS | SCROBBLES`, and Apple Music
  play history has no reliable route into ListenBrainz. `AppleScrobbleParser` stays with it.

- 💡 **Spotify *library* importer (saved tracks + own playlists) from the account-data export.**
  Spotify is where the listening actually happens now, and Airdrome cannot see that library at
  all: `SpotifyImporter` is scrobble-only. Scope agreed 2026-09-09: **saved tracks
  (`YourLibrary.json`) and self-authored playlists (`Playlist*.json`)** → `SourceTrack` and
  `SourcePlaylist`/`SourcePlaylistTrack`, i.e. `provides = TRACKS | PLAYLISTS`. Saved *albums*
  are out — there is no Album entity and the export gives an album name without its track list,
  so they cannot expand. Followed playlists are out — they change under you and edits cannot go
  back.

  **Unblocked, and next up.** The account-data export (requested 2026-09-09) arrived 2026-09-16
  as `~/Загрузки/my_spotify_data.zip`: `YourLibrary.json` (763 saved tracks; track = `artist`,
  `album`, `track`, `uri`) and `Playlist1.json` (62 playlists, 3,364 items; item = `trackName`,
  `artistName`, `albumName`, `trackUri`, `addedDate`) — no duration, no album artist. The field
  mapping is written down in
  [docs/superpowers/specs/2026-10-18-airdrome-mcp-design.md](docs/superpowers/specs/2026-10-18-airdrome-mcp-design.md)
  (*Spotify library importer*). The `Streaming_History_Audio_*.json` already on disk is the
  *extended history*, a different file with a different shape (`master_metadata_track_name` /
  `_album_album_name` / `_album_artist_name`, `spotify_track_uri`, `ts`, `ms_played`).

  Three findings from scoping it, so they need not be re-derived:
  - **Identity is not a problem.** `unify` keys a `SourceTrack` onto a canonical `Track` by
    title/artist/album/album_artist — the four fields the export carries — and `_upsert_track`
    backfills NULLs from whichever source has them. Spotify rows join existing tracks and
    inherit `year`/`duration_ms`/`track_number` from the Apple or file side; ones Airdrome has
    never seen become file-less canonical tracks, which is exactly the acquire-later list the
    Telegram bot's upload feature wants.
  - **`expects_local_file` already returns `False`** for any non-`APPLE_XML` provider, so
    Spotify tracks are not reported as missing files. No change needed there.
  - **File binding still runs for them anyway** ("attempted for every source track regardless"),
    so every imported Spotify track adds ~18 more `ILIKE` scans to the pass measured above —
    and `possible_locations` rebuilds *Apple* paths from Spotify metadata, which can mis-bind a
    Spotify row to a file that merely path-matches. Either land the batching fix first, or gate
    the filename pass on providers that can actually name a file.

  One behaviour to decide when it is built, not now: with the habitual `land --merge-playlists`,
  a Spotify playlist sharing a name with an Apple one merges into it. Probably wanted, but it is
  a choice, not a default to inherit silently.
