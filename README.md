# Airdrome

**Move your music library — and a decade of listening history — off Spotify, Apple Music,
Last.fm and ListenBrainz onto self-hosted [Navidrome](https://www.navidrome.org/).**

Leaving a streaming service is easy. Leaving without losing anything is not. Your files sit
in one pile, your play counts live in a Spotify JSON export, your ratings in an Apple
`Library.xml`, your playlists in three places that disagree with each other — and none of
them agree on how to spell an artist's name. Navidrome will happily serve the files and
knows nothing about the rest.

Airdrome is the missing step. It ingests every export you have, resolves the same song
across all of them into one canonical track, binds those tracks to the actual files on
disk, organizes the library, and writes the play counts, ratings and playlists into
Navidrome. Every stage is idempotent: run it, import another export, run it again.

`airdrome status` tells you where a migration stands at any point (example output):

```console
$ airdrome status
Environment
Database     connected postgresql+psycopg://localhost:5437/postgres
Library dir  /srv/music (12,431 files)
Navidrome    configured, not running

Imported
Source tracks     18,204
Source playlists  313
Scrobbles         214,880

Canonical (land)
Tracks           12,908
Aliases matched  9,731 / 10,402
Plays            198,447
Playlists        296

Files
Bound to tracks    12,431 / 12,908
Organized on disk  12,431

Dedup
Twins                1,204 in 517 group(s)
Decisions same       312
Decisions different  176
Canon choices        12
Superseded           4
Dead                 0
```

## How it works

The interesting problem isn't reading the exports — it's that **no two sources identify a
song the same way**, and a scrobble from 2014 has nothing but three strings of text to
connect it to a FLAC on your disk.

- **A canonical hub.** Every source is imported raw and untouched (`SourceTrack`,
  `SourcePlaylist`, `TrackAlias`), then *landed* into one canonical `Track`
  graph. Sources are never edited in place, so a re-import is always safe and the raw
  record stays available when a matching rule changes.
- **An identity ladder, strongest evidence first.** A file reaches its track by MusicBrainz
  recording id (read from tags, or looked up on AcoustID), then by its acoustic fingerprint
  (chromaprint), then by its tags — and every binding records which rung made it, so automatic
  merges can be listed and audited. Untagged rips work: the fingerprint says "you already have
  this recording" without any tagging first.
- **Fuzzy matching in the database.** Scrobble metadata is bound to canonical tracks with
  PostgreSQL trigram similarity (`pg_trgm`) over normalized text, with a tunable threshold —
  so "Sigur Rós — Untitled #1" and "Sigur Ros - Untitled 1 (Vaka)" land on the same track
  instead of two.
- **Deduplication you can correct.** The same album ripped twice, plus a stream copy, plus
  the remaster — grouped by configurable flag-sets (artist/album/year) and collapsed onto a
  canon. Automatic where it's confident; where it isn't, you decide through the MCP server, and
  your manual same/different decisions (the newest wins) survive a full database rebuild.
- **Your player owns its playlists.** You edit them in Navidrome, or through your AI client; Airdrome keeps
  a copy in its database and never merges, renames or deletes one behind your back. A streaming service's
  playlist gets into Navidrome only when you pick it: once, or kept as a mirror beside your own.
- **Idempotent stages.** Every command fills gaps rather than redoing work, which is what
  makes a migration you run over several weeks, as exports trickle in, actually tractable.

Design rationale, rejected alternatives and the measured data behind each decision live in
[`docs/design/`](docs/design/).

## Requirements

- Python **3.14+**
- [uv](https://docs.astral.sh/uv/)
- Docker (for the bundled PostgreSQL, which provides the `pg_trgm` fuzzy matching used
  throughout deduplication and alias matching)
- `fpcalc` from [Chromaprint](https://acoustid.org/chromaprint) on the `PATH` (Debian/Ubuntu:
  `apt install libchromaprint-tools`) — fingerprints every audio file
- Optional: an AcoustID **application** key (register one at
  [acoustid.org/new-application](https://acoustid.org/new-application); the account's user key
  will not work) for `maint acoustid`

## Setup

```bash
# Install dependencies into .venv
uv sync

# Start PostgreSQL (listens on port 5437)
docker compose up -d
```

Then create a `.env` file at the project root (see [Configuration](#configuration)). A minimal
config matching the bundled `compose.yml`:

```ini
DB_DSN = postgresql+psycopg://postgres:postgres@localhost:5437/postgres
LIBRARY_DIR = /path/to/your/organized/library
```

The database schema is applied automatically on the first CLI invocation — there's no
manual migration step for normal use.

## Configuration

All settings load from a `.env` file at the project root (`airdrome/conf.py`).

| Variable           | Required | Default | Purpose                                                                                             |
|--------------------|----------|---------|-----------------------------------------------------------------------------------------------------|
| `DB_DSN`           | ✅        | —       | PostgreSQL connection string, e.g. `postgresql+psycopg://postgres:postgres@localhost:5437/postgres` |
| `DB_ECHO`          |          | `False` | Log every SQL statement (debugging)                                                                 |
| `LIBRARY_DIR`      | ✅        | —       | Destination root for organized files. Must be empty on a fresh install.                             |
| `DECISIONS_FILEPATH` |        | `LIBRARY_DIR/.airdrome/decisions.json` | Where the retired decisions file sits; no longer written (see below) |
| `NAVIDROME_DB_DSN` |          | `None`  | Path to Navidrome's SQLite database (required for `navi push`)                         |
| `NAVIDROME_USER`   |          | `None`  | Navidrome username that play counts / ratings are written for                                       |
| `NAVIDROME_PORT`   |          | `4533`  | Port Airdrome probes to refuse `navi push` while Navidrome is running                                   |
| `NAVIDROME_URL`    |          | `None`  | Navidrome's base URL, e.g. `http://localhost:4533` (needed for playlists)                           |
| `NAVIDROME_PASSWORD` |        | `None`  | `NAVIDROME_USER`'s password (needed for playlists; sent only as a salted token in the request body)      |
| `NAVIDROME_MUSIC_ROOT` |      | `/music` | Where Navidrome sees the library's `Library/` folder                             |
| `MIRROR_PERIOD_HOURS` |       | `None`  | How often `airdrome mcp` acts on `🛫 Trash` and rebuilds the playlist mirrors, in hours (unset: never on its own) |
| `ACOUSTID_CLIENT_KEY` |       | `None`  | AcoustID application key for fingerprint lookups (unset disables the lookup)                        |
| `LISTENBRAINZ_USER` |         | `None`  | ListenBrainz user whose new listens `sync listenbrainz` / `sync all` pull (unset disables the pull) |
| `LISTENBRAINZ_USER_TOKEN` |   | `None`  | That user's token (ListenBrainz → Settings → User token); sent only as the `Authorization` header  |
| `AIRDROME_MCP_TOKEN` |        | `None`  | Secret token in the MCP server's URL (required for `airdrome mcp`; see *MCP server*)                |
| `AIRDROME_MCP_PORT` |         | `8765`  | Localhost port of the MCP server                                                                    |
| `MUSICBRAINZ_CACHE_DIR` |     | `LIBRARY_DIR/.airdrome/musicbrainz` | Where the `gaps` commands keep MusicBrainz's answers                 |
| `PICARD_BIN`       |          | `picard` | The Picard 3 executable `tag stage` loads the copies into                                             |
| `SEARCH_DIRS`      |          | `[]`    | Music folders the MCP `search_music` tool walks, as a JSON list (`["/home/me/Music"]`); the library is always searched |

## Supported sources

`airdrome import` auto-detects the source by inspecting the file/folder contents.
Use `--as <name>` to force one when detection is ambiguous or fails.

| `--as` name    | Source               | Format                                 | Provides                     |
|----------------|----------------------|----------------------------------------|------------------------------|
| `apple_xml`    | Apple iTunes XML     | `Library.xml` plist                    | tracks, playlists            |
| `apple_ms`     | Apple Media Services | export zip/folder                      | tracks, playlists, scrobbles |
| `spotify`      | Spotify              | account-data export (`YourLibrary.json`, `Playlist*.json`; zip or folder) | tracks, playlists |
| `listenbrainz` | ListenBrainz         | `.jsonl` export                        | scrobbles                    |
| `lastfm`       | Last.fm              | CSV export (`artist,album,track,date`) | scrobbles                    |
| `folder`       | Music folder         | any directory of mp3/m4a/flac/ogg/opus/wav/aiff/wma | tracks          |

## Migration pipeline

A full migration runs roughly in this order. Every command is idempotent — re-running is
safe and only fills gaps. Add `--dry-run`/`-n` to any write command (except `navi push`) to roll
back instead of committing. A command that stops on an error or Ctrl-C rolls back too, so a crash
never leaves a half-applied pass in the database (`sync` keeps the playlists it had already finished).

```bash
# 1. Import every source you have (one invocation, any mix of exports / folders)
airdrome import ./exports/itunes/Library.xml ./exports/Apple_Media_Services.zip \
                ./exports/my_spotify_data.zip /mnt/music

# 1b. Read recording ids, md5 and fingerprints of the files (land also fingerprints what it needs)
airdrome maint enrich --workers 8
airdrome maint acoustid            # optional: fill missing recording ids from AcoustID

# 2. Build the canonical graph from everything imported: unify Track
#    records, bind on-disk files, then augment/match/copy scrobbles into play history.
airdrome land                      # --threshold tunes fuzzy matching

# 3. Organize the bound files into LIBRARY_DIR (copies by default; --move to move)
airdrome organize                  # add --move to move instead of copy

# 4. Deduplicate canonical tracks (fuzzy trigram matching)
airdrome dedup                                 # automatic, flag-set driven, plus your manual decisions

# 5. Pick the source playlists you want in Navidrome: once, or kept as a mirror
#    (written through its API: Navidrome keeps running)
airdrome playlists list
airdrome playlists import apple "Chill"       # once; the playlist is yours from then on
airdrome playlists mirror spotify "Curated"   # "🛬 Curated", exactly the source on every run

# 6. Pull new plays from ListenBrainz, rebuild the mirrors and copy Navidrome's playlists
airdrome sync all                   # never prompts

# 7. Push play counts + ratings to Navidrome (stop Navidrome first — writes its SQLite DB directly)
airdrome navi push
```

### The live loop

The exports are history; new plays come from one place, ListenBrainz. Connect Spotify to your
ListenBrainz account (ListenBrainz → Settings → Connect services), and let Navidrome scrobble there too:

1. Navidrome: keep `ListenBrainz.Enabled` (`ND_LISTENBRAINZ_ENABLED`, on by default) and
   `EnableScrobbleHistory` (`ND_ENABLESCROBBLEHISTORY`, on by default — `navi push` counts Navidrome's
   own plays from it; with it off, a play made in Navidrome and not yet pulled would vanish from its
   count on the next push).
2. In Navidrome's UI, Personal → ListenBrainz: paste your ListenBrainz user token.
3. Put `LISTENBRAINZ_USER` and `LISTENBRAINZ_USER_TOKEN` in `.env`.

Then, whenever you want the player up to date: `airdrome sync all` with Navidrome running, then stop it,
`airdrome navi push`, start it. A listen made in Navidrome comes back from ListenBrainz and is still counted once:
Navidrome already holds it, at the same second.

## Command reference

Run any command with `--help` for its full options; help never connects to the database.

### `airdrome status`

Read-only snapshot of where you are. Shows config sanity (database connectivity, `LIBRARY_DIR`
state, whether Navidrome is configured and currently running) and per-stage counts (imported
sources, canonical tracks/aliases/plays/playlists, files bound and organized, dedup groups,
decisions). Never writes and never applies migrations — safe to run anytime, and
it reports an unreachable database instead of failing.

### `airdrome import <path>...`

Auto-detect the source at each `<path>` and import its tracks, playlists, and scrobbles.
Accepts any number of paths; each is detected and ingested independently.

Music folders are compared against the library first (unless it is empty). Repeats are collapsed
(identical bytes, identical audio), and each recording is reported once:

- **new** — nothing in the library matches it by recording id, fingerprint or tags
- **have** — the library already holds a copy at least as good (bitrate)
- **upgrade** — a higher-bitrate copy than any the library has; `organize` then puts it in
  `Library/` and moves the old main file to `Copies/`
- **removed** — a copy of a track you took out with `trash`; skipped, whatever its quality

Only new recordings and upgrades are imported; with `-n` the report is all you get. Files that are
not imported are remembered by path, size and mtime, so the next run does not fingerprint them
again (a `-n` run does not keep that memory). A new file with no title tag that matches nothing
is imported unbound and counted on its own line: tag it, then run `maint enrich` and `land`.

- `--as <name>` — force a source for every path (see table above)
- `--no-tracks` / `--no-playlists` / `--no-scrobbles` — skip a data kind
- `--dry-run`, `-n`

Global flags: `-v/--verbose` shows per-item detail (file picks, misses); `-q/--quiet`
suppresses non-essential output.

### `airdrome land`

Build the canonical graph from everything imported — run once, after all imports. Unifies source
tracks into canonical `Track` records (no playlists: pick those with `playlists`) and binds on-disk files (Apple's own
file naming first, then recording id → fingerprint → tags for the rest), then augments, matches
scrobbles to tracks (submitted recording id → exact tags → fuzzy), and materializes them into
`TrackPlay` play history. Last, it moves each track's date added back to its earliest evidence
(the export's date added, the file dates, the first play; anything before 1990 or in the future is
ignored) and prints how many dates moved earlier. Idempotent.

- `--threshold`, `-t` — fuzzy alias-match similarity (default `0.4`)
- `--dry-run`, `-n`

### `airdrome organize`

Copy (default) or move bound files into `LIBRARY_DIR`; picks the best copy (explicit before
unmarked before clean, then lossless before lossy, then bitrate, then container) as each track's main,
unless the owner chose the file that plays (the `choose_main_file` MCP tool).

- `--move`, `-m` — move files instead of copying them
- `--dry-run`, `-n` — plan only: reports the paths and count a real run would produce, and still
  reports a missing source or an occupied destination, but writes nothing to disk.

Every file gets its own place. When two tracks would land on the same path, the one already placed
keeps it, and otherwise the one with the lower id; the other gets the next free number
(`Title 2.mp3`). A file sitting at a destination that airdrome did not put there (it is not in the
database) stops the run instead.

The main file always ends up in `Library/`, the only folder Navidrome sees. A main left in `Copies/`
(a rebuild carried old paths over, or `dedup` picked a copy as the better file) moves to a free
`Library/` path; if another file of its group holds the group's `Library/` path, the two swap places.
Only the main stays in `Library/`: another file of its group found there (two tracks placed apart,
then joined by `dedup`) moves to `Copies/`, so the player shows each recording once. An album or
compilation loses that track in Navidrome. A file already in the library is always moved, never
copied, whatever the mode.

When an `import`ed upgrade replaces a main file of another format (say a FLAC for an MP3), or a main
moves in from `Copies/`, Navidrome sees the old file removed and a new one added. Once Navidrome has
scanned the change, run `navi push` (Navidrome stopped) so the play counts and ratings land on the
new file.

### `airdrome dedup`

Rebuild `canon_id` from recording identity + flag-sets + your manual decisions. Tracks sharing a
recording id, or whose fingerprints match with durations within 2 s, are grouped first; a wider
duration gap is not joined. Two tracks you marked "different" are never joined automatically, and
two you marked "same" are always joined, even across recording ids (the newest decision wins when
they contradict). There is no interactive review: decisions are made through the MCP tools. In a
group joined only by a manual "same", the main file always comes from the canon's own version. Inside a group the original album is canon, unless you own ≥ 2 tracks of the
compilation/OST it is also on.

- `--set`/`-s` `"artist,album,year"` — comparison flag-set (repeatable; multiple sets union-merge
  their groups). With no `--set`, the recommended sets are used: `artist,duration`, `artist,year`,
  `album_artist,duration` and `artist,album`. The last one joins a Spotify saved track (no album
  artist, length or year) to the file of the same song; a blank album never counts as a match.
- `--canon`/`-c` — which group member becomes canon: `added` (earliest added, default) or `year`
  (oldest release; a year of 0, a tag without a date, counts as no year and sorts last)

### Your decisions are kept in the database

Deciding which of five copies of a song is the real one, which missing songs you want, and which
scrobbled names are not songs of yours is work you do by hand. Those decisions (same / different pairs,
canon choices, wanted / skip verdicts, rejected and bound aliases, playlist mirrors, version labels, main file
choices) live in the database, which is migrated rather than rebuilt and backed up (see *Schema changes*
and *Backup and restore*). They name tracks by title / artist / album / album artist and aliases by
title / artist / album, never by a database id, so `land` and `dedup` re-apply them to whatever they
rebuild.

Until 2026-12-22 every decision was also copied to `LIBRARY_DIR/.airdrome/decisions.json` (or the older
`duplicates.json`), and `land` and `dedup` brought it back into an empty database on their own. Once a
restore from a real backup was checked, that copy stopped: the file is no longer written or read on its
own, and a stale one is never brought back by accident. Keep it as an archive; `dedup-import` still
reads it.

### `airdrome dedup-import <path>`

Load decisions from a file into the database — an archived `decisions.json`, seeding a second library
from the first, or reviving an old backup. The path is required: an archive is older than the database,
and a verdict you cleared since would come back. Idempotent;
newest wins row by row. Accepts every format: a version 2 or 3 file keeps its timestamps, and an old
version-less group file is converted with the same conversion rules as the migration script, each group
decided now in file order. The library's own file in the old format is refused (convert it with
`scripts/migrate_dedup_groups.py`, from the old database — see *Recreating the database*). It writes
only the database.

### `airdrome playlists list` / `import` / `mirror` / `unmirror`

Streaming services are read-only sources, and none of their playlists goes into Navidrome until you pick it.
`SERVICE` is `apple` (both Apple exports: same-name playlists are one, read by the newest copy) or `spotify`.

- `list [--service SERVICE]` — every imported source playlist: name, service, tracks, whether it is mirrored.
- `import SERVICE NAME...` — build the playlists in Navidrome **once**. Each is an ordinary playlist of yours
  from then on: later exports change nothing in it. Refused when Navidrome already has a playlist of that
  name: rename or delete that one first.
- `mirror SERVICE NAME...` — keep each playlist in Navidrome as a playlist of its own, `🛬 NAME`, exactly the
  source's newest copy (tracks and order). Built now and on every run; your edits of its tracks in Navidrome
  are overwritten. Rename it as you like. Delete it in Navidrome and the mirror ends. A playlist of yours
  with the source's own name is never touched. One mirror per name across services.
- `unmirror SERVICE NAME...` — end the mirror; the playlist stays, yours from then on.

Mirrors run on `sync apple`, `sync spotify` and `sync all`, when your AI client asks, and — with
`MIRROR_PERIOD_HOURS` set — every that many hours while `airdrome mcp` runs.

A playlist waits while one of its tracks was imported but not landed yet: run `airdrome land`. A track with
no file in your library is left out and counted; a mirror takes it once the file is there.

Names ignore case and surrounding spaces; an unknown name fails the command before anything is
written. Every write takes `--dry-run`/`-n`.

### `airdrome sync listenbrainz|apple|spotify|navidrome|all`

`sync listenbrainz` pulls your new listens from the ListenBrainz API (`LISTENBRAINZ_USER`), stores
them as scrobbles the way the export import does, matches only their names to tracks and copies them into
play history. It starts three days before the newest listen it already has, because a listen can reach
ListenBrainz after newer ones did; listens already stored are skipped, so a re-run adds nothing. Navidrome
may keep running. `--since YYYY-MM-DD` starts from a date instead.

`sync apple` / `sync spotify` rebuild that service's **mirrors** in Navidrome; `navidrome` acts
on the `🛫 Trash` playlist when you have one (see `trash`), then reads your playlists in Navidrome into
airdrome's copy; it does not run the mirrors. `sync all` pulls ListenBrainz (when configured), acts on
`🛫 Trash`, rebuilds every mirror, then refreshes the copy. A mirror that cannot
be built is reported and the others still run.

Navidrome always wins: the copy takes its names, tracks and order, and a playlist deleted there is deleted in
airdrome. Playlists are told apart by their ids, not their names: two of one name both stay. If most of
them are suddenly gone from Navidrome (a new database), the copy is kept and the command says so; `sync
navidrome --replace` takes Navidrome's word for it. Songs airdrome does not know are
left out of the copy and untouched in Navidrome.

- `--dry-run`/`-n`

Navidrome stays **running**: playlists go through its API (`NAVIDROME_URL`, `NAVIDROME_USER`,
`NAVIDROME_PASSWORD`). Turn on *Report Real Path* for the `airdrome` player once (Navidrome → Players, after a
first run creates it): without real paths the run stops before any write.

### `airdrome trash run` / `list` / `undo` / `purge`

Take a song out of your library from the player: put it in the playlist `🛫 Trash`.

- `run` — make that playlist when Navidrome has none; for each song in it, move every file of the track (its
  copies too) to `LIBRARY_DIR/.airdrome/quarantine/`, and empty the playlist. `-n` lists each file and where it
  would go. Once the playlist exists, `sync navidrome`, `sync all` and (with `MIRROR_PERIOD_HOURS` set) the
  running `airdrome mcp` do the same on their own; until your first `trash run` nothing does.
- `list` — the removed tracks and how many of their files are still in the quarantine.
- `undo TRACK_ID...` — put tracks back, each file at the path it had.
- `purge TRACK_ID...` / `purge --all` — delete the quarantined files **for good**, after a question (`-y` skips
  it, `-n` only lists). Nothing else in airdrome deletes them.

A removed track keeps its plays, is never offered as wanted or as a gap, and an `import` reports any copy of
it as **removed** and skips it. Your source folders are never touched. After a purge `undo` still works: a file whose
source is there comes back with the next `organize`, and a track with no file left can be imported again. A song airdrome
does not know stays in the playlist and is named. Navidrome notices the moved files on its next scan.

### `airdrome navi push`

> ⚠️ Writes directly to Navidrome's SQLite database. **Stop Navidrome first** — the CLI refuses
> to run while it's listening on `NAVIDROME_PORT`. Pass `--yes`/`-y` to skip the prompt.

Pushes play counts + ratings for `NAVIDROME_USER`. (Playlists are `airdrome sync`'s.) A track whose main file Navidrome does not have (it sits in `Copies/`, or Navidrome has not
scanned it yet) is not counted as synced: the summary reports "N tracks not in Navidrome", and `-v`
lists them. Run `organize`, let Navidrome rescan, and push again. Each play becomes one Navidrome scrobble on the group's main file, and the count is the number
of scrobbles, so pushing twice changes nothing. A play Navidrome itself made (it came back through
ListenBrainz) is added only when Navidrome has no scrobble at that second on any file it still has.

### `airdrome maint renormalize`

Recompute the `_norm` text fields for tracks, aliases, and files (escape hatch for a
normalization-rule change, instead of a full reimport).

### `airdrome maint enrich`

Re-read every known file from disk: tags, MusicBrainz recording id, AcoustID id, md5, and the
chromaprint fingerprint (needs `fpcalc`). It reads the **source** file while it exists (the library
copy only for a file `organize --move` moved). Unchanged files are skipped unless `--force`. Changes no
binding; prints how many files carry a recording id and a fingerprint, and how many files' tags
changed and gained a recording id since the last run.

A source whose bytes changed (re-tagged in Picard) is copied over its library copy, and your version
labels and file-pair decisions on it move to its new bytes when the audio is the same.

- `--workers N` — parallel `fpcalc` processes (default 4)
- `--force`, `--dry-run`/`-n` (a dry run does not touch the library copies either)

### `airdrome maint untagged`

List the files with no MusicBrainz recording id, grouped by folder, most played first — the files to
tag in Picard. Each path is the source file (the one to tag). Read-only.

- `--limit N` — folders to print (default 30, `0` = all); the files written below are always all
- `--picard FILE` — write a command file that loads every listed file: `picard -e FROM_FILE FILE`
- `--files FILE` — write the paths, one per line

### Tagging with Picard

airdrome writes no tags into your files; it lists what to tag and picks the result up. Tag the
**source** files (where you imported them from), never the library copies: the library is rebuilt from
the sources, so an edit there would be lost. For a whole artist, the tagging workspace below does the
legwork; this is the by-hand way.

1. `airdrome maint untagged --picard ~/to-tag.txt` — the untagged files, most played folders first.
2. In Picard: `picard -e FROM_FILE ~/to-tag.txt` (or drag in the folders it printed), Scan or Lookup,
   check the matches, Save. Keep **Rename files** and **Move files** off (Options → File Naming): a
   moved source is a file airdrome no longer finds. Keep **Clear existing tags** off too: it can drop
   an explicit/clean marking, which decides the main file. Keep **Preserve timestamps** off: Navidrome
   re-reads a file only when its modification time moved (the library copy keeps the source's).
3. `airdrome maint enrich` — picks up the changed sources and refreshes their library copies; the
   summary line counts tags changed and recording ids gained.
4. `airdrome dedup` — the new recording ids regroup tracks.
5. `airdrome sync all`, then stop Navidrome, `airdrome navi push`, start Navidrome. If Navidrome does not
   show the new tags, run a full rescan in its UI.

Nothing watches the source folders: run step 3 yourself after tagging. Re-running `import` on the
folder does not pick a re-tag up (a known file is reported as `have`); `maint enrich` does. Its summary
also counts organized files whose source is gone — a source Picard moved shows up there.

### `airdrome tag fetch` / `plan` / `stage` / `adopt` / `clean` — the tagging workspace

Tag one artist at a time with airdrome proposing the edition and track of every file, re-cutting files
cut at the wrong track boundaries, and loading them into Picard already placed. You never edit the
sources during the work: Picard edits copies in `LIBRARY_DIR/.airdrome/tagging/<artist>/work/`, and
`adopt` puts your saves back. Needs `ffmpeg` (re-cuts), `fpcalc`, and Picard 3 (`PICARD_BIN`, default
`picard`).

1. `airdrome tag fetch "Coldplay"` — reads every edition of the artist's albums, EPs and singles from
   MusicBrainz (one request a second; kept on disk, so the rest is offline). `--type live` (or
   `compilation`, …, `all`) reads other kinds too.
2. `airdrome tag plan "Coldplay"` — per proposed edition: its date, country and medium, and each file on
   its track with the length difference. `re-cut #N` marks a wrong cut; `ambiguous` an edition tie you
   pick. Files no edition explains are listed last.
   A file marked explicit is never put on a clean track, nor a clean one on an explicit track. When an
   unmarked file fits an explicit and a clean edition alike, both are shown as `explicit or clean`.
   An edition your files are already tagged from is kept (`tagged`) unless another edition of the same
   album clearly fits better: it explains more of the files, or is clearly closer in length. Then it is
   marked `review` and both are shown side by side. `fits nowhere` marks a file that fits its edition
   badly while no other edition does better: its tags stay.
   MusicBrainz lists some editions without track lengths. Files go there only when no known length fits, by
   recording id or by at least two titles of the folder, and are marked `length unknown`: check them in
   Picard. A file left with no edition says why: no such album at this artist; found, lengths unknown;
   found, not fetched (run `tag fetch`, then `tag plan` and `tag stage`, with all the `--type`s shown: they
   replace the default kinds); found, no track fits; or no album tag to look up.
   `tag plan` with no artist lists the artists with untagged files, most played first.
3. `airdrome tag stage "Coldplay"` — copies the files that need work (`-r <release id>` for one
   whole edition, repeatable; `--all` also the files already tagged). An edition under `review`, or
   `explicit or clean`, is skipped until you pick a side with `-r`. It re-cuts the wrong cuts (MP3; others are staged uncut), writes the release and
   release track ids into the copies and sends them to Picard (`--no-picard` to skip). Your sources are
   only read. In Picard keep **Move files** and **Rename files** off, check, and Save.
4. `airdrome tag adopt "Coldplay"` — every copy you saved with a recording and a release id replaces its
   source (only if the source is unchanged since staging; the original goes to `replaced/`), and the
   files are re-read: library copies refreshed, your decisions on each file carried over (a re-cut one
   too). Copies you have not saved stay staged; run it again later.
5. `airdrome tag clean "Coldplay"` — deletes the originals in `replaced/` whose new file airdrome has
   picked up (the source, the database row and the library copy all hold the new bytes); the rest are
   kept with the reason. The only command that deletes audio.
6. Then as after any tagging: `airdrome dedup`, and the Navidrome steps above.

`stage`, `adopt` and `clean` take `--dry-run`/`-n`. The AI tools `tagging_plan`, `tagging_stage` and
`tagging_adopt` do steps 2–4 from the kept MusicBrainz answers.

### `airdrome maint acoustid`

Look up fingerprinted files that have no recording id on AcoustID (needs `ACOUSTID_CLIENT_KEY`,
about 3 requests per second). A recording id is stored only when the best result scores ≥ 0.9 and
names exactly one recording; everything else is counted as ambiguous. Database only — nothing is
written into the files.

- `--limit N` — look up at most N files
- `--dry-run`/`-n` — the lookups still happen; nothing is saved

### `airdrome gaps release` / `artist` / `playlist`

What the library lacks, read against MusicBrainz through the ids Picard writes into the files
(recording, release, release group, album artist). These are the only commands that ask MusicBrainz:
one request a second, each answer kept under `MUSICBRAINZ_CACHE_DIR`, so a rerun asks nothing again
(an artist's list of releases is asked again after a week, or with `--refresh`). Your *wanted* /
*skip* calls on a gap are made from the AI client (`set_verdict`, see *MCP server*).

- `gaps release [RELEASE_ID...]` — per release: owned / total and the tracks no file has. A track the
  library has from another release (a single, the original album) is not missing: such a release is
  *complete by group*. With no ids, every release a file was tagged from is checked (`--artist NAME`
  for one artist's) and only releases with a gap are listed; `--all` lists the complete ones too. A
  release where only one track is owned (usually a song from a playlist) is left out and counted in
  the summary; `--one-track` lists those too. A release you gave a verdict to is always listed.
  The first run over a large library takes a while (a second per release).
- `gaps artist NAME|ARTIST_ID` — the artist's release groups no file is from. By default the
  discography only: albums and EPs, remix albums included; `--type single` (or `live`, `compilation`,
  `soundtrack`, …, `all`) adds other kinds. Releases credited to several artists count for each. A
  single whose songs are all on a release group you skipped is hidden with it.
- `gaps playlist RELEASE_ID [--name NAME]` — build a playlist of a release (a game or film soundtrack, a
  compilation) in Navidrome, once: each track plays from the file of its group, whatever album holds it — the version you
  chose to play, too. Missing tracks are left out and listed; to pick up tracks you got
  since, delete the playlist and build it again. A name Navidrome already has is refused. `-n` makes nothing.

Files tagged before this release carry no release ids yet: after a database rebuild, `import` and
`land` read them; on an existing database, run `maint enrich --force` once.

## MCP server

`airdrome mcp` lets an AI client (Claude Code) read your library and make point edits: the two
*wanted* lists (part 1 = tracks in your library with no file yet; part 2 = what you listened to but
have no file for, most played first), a word search over the library and your music folders on disk
(`SEARCH_DIRS`: what you have, where, and which files were never imported), a track card, unmatched scrobbles with bind candidates,
the gaps (`release_gaps`, `artist_gaps`: what `airdrome gaps` fetched — the server never asks
MusicBrainz itself) and the pipeline counts; edits are a *wanted*/*skip* verdict (on a track, an
alias, or a gap: a missing recording, a release, a release group), *same*/*different* track, the canon of a group
(the track it is shown as), *same* files or a version label for an unsure pair, and binding or rejecting
scrobble aliases. Every edit commits at once and survives later `land` and `dedup` runs;
they are kept in the database with every other decision.
There are no library-wide actions.

The AI client can also edit Navidrome's playlists directly while it runs:
list them, show one, add, remove, reorder, rename, create and delete. Each edit goes straight into
Navidrome, songs airdrome does not know included, and airdrome's copy follows at once, so the next
`sync navidrome` has nothing to undo. If Navidrome cannot be reached the edit fails with that message and
nothing is saved or queued. An edit the next run would undo is refused with the reason: changing the tracks
of a mirror, or a name another playlist already has.

It can build playlists too: list the source playlists, import one once, mirror or unmirror one, run every
mirror now, and make a playlist of a release whose tracklist `airdrome gaps` already fetched.

The server listens on `127.0.0.1` only, and the secret token in its URL is the only access control:

```bash
# 1. Generate a token and put it in .env
python -c "import secrets;print(secrets.token_urlsafe(32))"   # → AIRDROME_MCP_TOKEN=<token> in .env

# 2. Run the server
uv run airdrome mcp

# 3. Register it with Claude Code, in your local (untracked) scope; run this in the directory you
#    start Claude Code from (local scope is per project directory), with AIRDROME_MCP_PORT if you set one
claude mcp add --transport http --scope local airdrome http://127.0.0.1:8765/mcp/<token>

# 4. Check it: "airdrome: ... - ✓ Connected" while the server runs
claude mcp list
```

`--scope local` and `--scope user` both keep the URL in `~/.claude.json`, outside any repo; `user`
makes it available in every directory. A tool added later (a new release) appears after the client
reconnects (`/mcp` in Claude Code, or a new session).

To keep it running on one box, run it as a systemd **user** service (not installed by airdrome):

```ini
# ~/.config/systemd/user/airdrome-mcp.service
[Unit]
Description=Airdrome MCP server
# The database container may come up after login: the server refuses to start until it is
# reachable and at the current schema, and on-failure retries.
After=network-online.target

[Service]
WorkingDirectory=/path/to/airdrome
# --no-sync: never touch the venv on a restart; run `uv sync` yourself after a pull.
ExecStart=/path/to/uv run --no-sync airdrome mcp
Restart=on-failure
RestartSec=15

[Install]
WantedBy=default.target
```

```bash
systemctl --user daemon-reload
systemctl --user enable --now airdrome-mcp
loginctl enable-linger "$USER"      # keep it running while you are logged out
journalctl --user -u airdrome-mcp   # its log (the token is never in it)
# after a pull: uv sync (if dependencies changed), then
systemctl --user restart airdrome-mcp
```

A schema change needs `uv run alembic upgrade head` (or a recreated database) before the restart:
the server refuses to start on an older schema. If you cap its memory (`MemoryMax=`), leave room for
a replan, which loads every track and fingerprint (about 1 GB on a library of ~19k tracks and ~6.4k
files).

**Edit latency.** A verdict, a reject, a bind, a version label or *same files* takes well under a
second. *Same* / *different* track and *choose canon* replan the whole library (exactly what the next
`dedup` would do for the tracks the edit reaches): ~2 s on that library. `review_pairs` takes ~1 s;
the wanted lists 1–4 s. The server keeps the fingerprint matches of the recording scan between calls
and recomputes them (~10 s, once) only when a fingerprint it has not seen appears — after an `import`
+ `land` or a `maint enrich` from the CLI.

`airdrome mcp` never migrates. It refuses to start unless the database is at the current schema:
when it is merely behind, run `uv run alembic upgrade head`; when it carries a revision the scripts
no longer know (a database from before the migrations were squashed), recreate it — see
*Recreating the database* below.

The server never prints or logs the token (its startup line shows `/mcp/<redacted>`, and the HTTP
access log is off). **Never put the URL in `.mcp.json`** — that file is tracked, and the token
would land in git.

## Development

```bash
ruff check .          # lint
ruff format .         # format
uv run pytest         # tests (require PostgreSQL running)

# Migrations — only when changing airdrome/models.py: a NEW revision on top, never an edit of a shipped
# one (tests/test_migrations.py holds both), then pin its sha256 in that test's SHIPPED
uv run alembic revision --autogenerate -m "<message>"
uv run alembic upgrade head
uv run alembic downgrade -1
```

### Upgrading past 2026-12-22 (#96)

Remove `NAVIDROME_PLAYLISTS` from `.env`: the setting is gone (playlists always go through the API) and an
unknown one is refused. `--yes`/`-y` is gone too, from every command but `navi push`. Take a dump first: the migration makes airdrome's playlists what Navidrome held at the
last sync, and drops the rest (tracks with no file, and playlists Navidrome never had; the source playlists
still list them).

### Schema changes

The database is kept, not rebuilt: a new airdrome version that changes the schema brings a migration,
and the first command you run applies it (`airdrome status`, `mcp` and `--help` never do; run any
other command, or `uv run alembic upgrade head`). Restart a running `airdrome mcp` after updating: it
refuses a database behind its code. Before updating, keep a fresh dump (below) to go back to.

### Backup and restore

`scripts/backup/dump-db.sh OUT_DIR` writes `OUT_DIR/airdrome.dump`, a whole-database dump (`pg_dump`
custom format, uncompressed so a file backup deduplicates it day to day), checked by reading it back
before it replaces the previous one. It runs `pg_dump` inside the compose container
(`AIRDROME_DB_CONTAINER`, default `airdrome-db-1`; `AIRDROME_DB_NAME`, default `airdrome`), so the host
needs no Postgres tools. Run it as the step before your file backup (restic's `run-before`, say), so
every snapshot carries a consistent dump; the database's own files are not a backup.

A backup counts once a restore of it was checked. Take a dump back out of a real snapshot and run:

```bash
uv run python scripts/restore_check.py /path/to/airdrome.dump
```

It restores the dump into a scratch database beside yours (`<db>_restore_check`, dropped afterwards
unless `--keep`), migrates it, and compares its decisions entry by entry and its row counts table by
table with your live database (`--decisions FILE` compares the decisions with a file instead). Exit 0 means everything came back. Writes to
the live database after the dump was taken show up as differences.

To put a dump back as the live database (stop `airdrome mcp` and anything else connected first):

```bash
docker compose exec db dropdb -U postgres --force airdrome
docker compose exec db createdb -U postgres airdrome
docker compose exec -T db pg_restore -U postgres -d airdrome --no-owner --exit-on-error < airdrome.dump
uv run alembic upgrade head    # a dump from an older version is migrated like any database
```

### Recreating the database

Only a database from before the 2026-12-01 squash of the migrations is recreated rather than
migrated: no migration reaches it. Everything in it is rebuilt from your exports; the one hand-made
part, your decisions, comes back from the decisions file such an install still keeps in
`LIBRARY_DIR/.airdrome/` (it predates the backup), through `dedup-import`. Every command refuses a database stamped with an
unknown revision and points here (a revision written by a *newer* airdrome is the other cause: update
airdrome instead).

```bash
# 0. Only if the decisions file has no "version" (an install from before pair decisions): convert the
#    hand-made groups from the OLD database now — once it is dropped, nothing can read them.
uv run python scripts/migrate_dedup_groups.py ~/duplicates.v2.json   # read-only; review its report

# 0b. Only if the decisions file is still `duplicates.json` (an install from before decisions.json): wanted
#     verdicts and rejected aliases lived only in the OLD database. Carry them into a v3 file now
#     (read-only; merges the decisions file, or the one from step 0 with --mirror; review its report).
uv run python scripts/carry_over_decisions.py ~/decisions.v3.json [--mirror ~/duplicates.v2.json]

# 1. Back up the decisions file (the durable copy of your hand-made decisions)
cp "$LIBRARY_DIR"/.airdrome/*.json ~/   # decisions.json and/or duplicates.json, or your DECISIONS_FILEPATH

# 2. Dump the old database (so a conversion can be re-run if the rebuilt library leaves decisions
#    dead), then drop and recreate it (compose service `db`, the DB named in DB_DSN)
docker compose exec -T db pg_dump -U postgres -Fc airdrome > ~/airdrome-old.dump
docker compose exec db dropdb -U postgres airdrome
docker compose exec db createdb -U postgres airdrome

# 3. Rebuild it — the first command applies the schema. Import the decisions first (they name tracks
#    by key, so they need no rows), before `land`, so a rejected alias is never matched and its plays
#    never copied. The file: the one from step 0b, else the v2 file from step 0, else the
#    decisions.json (or duplicates.json) you copied in step 1.
uv run airdrome dedup-import ~/decisions.v3.json
uv run airdrome import <path>...
uv run airdrome land
uv run airdrome dedup          # re-applies the pairs and canon choices
uv run airdrome organize       # last: every group's main into Library/ (also one left in Copies/)
uv run airdrome status         # Dedup → Dead should be ~0
```

If you carried the old `library_path`s over instead of starting from an empty `LIBRARY_DIR`, files
the rebuilt database no longer records (repeats collapsed at import) still sit at their old paths.
`organize` refuses to place a file over one of them and stops: move such files out of `Library/`
first (they are the ones on disk with no `library_path` row), then run it.

A non-zero *Dead* count means decisions name tracks the rebuilt library spells differently. Restore
the dump into a scratch database (`pg_restore`) and re-run the script against it (`--dsn`) to check.

If the server is running (or anything else holds a connection, such as the postgres MCP server in
`.mcp.json`), stop it first or `dropdb` refuses; `dropdb --force` closes those connections.
