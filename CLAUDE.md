# CLAUDE.md

Guidance for AI coding agents working in this repository. These instructions OVERRIDE
default behavior — follow them exactly.

## How project knowledge is organized

Durable knowledge lives in git, split by the question it answers — not in a chronological
journal and not in out-of-tree auto-memory. When you settle something worth keeping, put it
where its *reader* will look:

| Doc | Reader | Answers |
|---|---|---|
| **README.md** | a user running the tool | install / configure / run; observable command behavior |
| **[docs/model.md](docs/model.md)** | anyone changing behavior | the domain model: the terms, their states and the rules, each with the test that holds it; the law for behaviour |
| **[docs/design/model-notes.md](docs/design/model-notes.md)** | someone asking why a rule is so | the reasons, examples and live-run figures behind the model's rules (not the law) |
| **CLAUDE.md** (this file; `AGENTS.md` links to it) | an agent about to edit the code | where things live, load-bearing invariants, conventions, workflow |
| **[docs/design/](docs/design/)** | someone asking *why* | rationale, rejected alternatives, designed-but-unbuilt plans |
| **[ROADMAP.md](ROADMAP.md)** | planning next work | to-do ideas, open questions, agreed-but-unbuilt (summaries that link to docs/design/) |

Keep this file a **current-state map** — terse facts an editor needs in context. Push the *why*
(and the alternatives you rejected) into `docs/design/` and link to it; don't inline long
rationale here. Auto-memory is reserved for cross-project personal facts with no home in the repo.

## Project

Airdrome migrates a music library plus scrobble/play history from cloud services
(Spotify, Apple Music, Last.fm, ListenBrainz) into [Navidrome](https://www.navidrome.org/),
a self-hosted music server: ingest metadata, deduplicate tracks, organize files on disk,
sync play history and playlists.

Single-user, personal-data project. The database is durable: schema changes are migrations, and it is
backed up (see *Migrations*).

## Commands

The interpreter lives in `.venv`. Anything using project packages runs via `uv run <cmd>`
or with the venv activated (`.venv/Scripts/activate` on Windows).

```bash
uv sync                       # install (Python 3.14+)
docker compose up -d          # PostgreSQL on port 5437 (provides pg_trgm)
ruff check . && ruff format .  # lint + format (also pre-commit hooks)
uv run pytest                 # tests (need PostgreSQL up)
airdrome --help
```

Runs share the Postgres server, so each creates its own databases beside `DB_DSN`'s (`<db>_<pid>…_test`,
`factories.scratch_name`) and drops them at the end; name a new test database through it. A killed run leaves
its databases behind, safe to drop.

## CLI surface

End-to-end flow: `import <path>...` → `land` → `organize` → `dedup` → `playlists import`
(or `mirror`) → `sync all` → `navi push`. Every write command is idempotent and takes `--dry-run`/`-n` (rolls back
instead of committing) — except `navi push`, which has none. Global `-v/--verbose` shows per-item detail (file picks, misses);
`-q/--quiet` suppresses non-essential output (both on the root callback, set via
`console.set_verbosity`). Run any command with `--help` for flags.

The top level is the pipeline plus `status` and `mcp`; seven groups hold the rest — `playlists` (pick
source playlists), `sync` (pull plays, act on the inbox, rebuild the mirrors, refresh the copy), `navi` (stats
destinations), `maint` (housekeeping), `gaps` (what the library lacks, against MusicBrainz), `tag` (the
tagging workspace) and `trash` (removed tracks and the quarantine).

- **`status`** — read-only "where am I?" snapshot: config sanity (DB connectivity, `LIBRARY_DIR`
  state, Navidrome config + whether it's running) and per-stage counts (imported / landed /
  files / dedup / synced). Bypasses the root callback's session setup (early return keyed on the
  command name) and opens its own session, so it reports an unreachable DB instead of crashing —
  and never applies migrations. Lives in `terminal/status.py`.
- **`import <path>...`** — auto-detect each source and ingest its tracks/playlists/scrobbles.
  Per-source and dumb; pass many paths or a directory. `--as <source>` forces a source for
  every path; `--no-tracks`/`--no-playlists`/`--no-scrobbles` skip a kind. All importers
  resolve up front, so an unrecognized/ambiguous path fails before anything is written.
  `--as spotify` still has to pass `detect` (`Importer.forced_needs_detect`): the streaming history it
  once read is refused, not misread.
  **Music folders** (any directory; mp3/m4a/flac/ogg/opus/wav/aiff/wma) go in as one batch, by one
  rule whatever the library holds (no special first import). `classify` (`library/scan.py`) collapses
  repeats (copies `surely_same`, `library/sameness.py`) and reports each recording as **new** /
  **have** / **upgrade** / **unsure** against the library's bound files (the ladder's rungs,
  `match_file`) and its *pending* ones (imported, not yet landed; and earlier recordings of the same
  batch). `have`/`upgrade` need `surely_same` with a file of the matched group, `upgrade` also a higher
  `file_rank` than the group's best candidate at the same advisory; a tags-only, id-only or long-gap
  match is `unsure` (with a `reason`); a matched track with no file gets its first one as `new`; a match, by any
  rung, to a group whose every file is removed is `removed` (see *Removal*).
  Everything but `have` and `removed` (`scan.SKIPPED`) is written as an **unbound** `TrackFile` — **import binds nothing; `land`
  does**, so an export landed later still binds its files by path. The copies collapsed into an
  imported file date it through `TrackFile.copies_date`; a skipped `have` copy lowers its group's
  date (or a pending file's `copies_date`). Probes of loose files are cached in `ScanCache` (path + size + mtime → md5, fingerprint,
  tag id), so skipped files are not re-fingerprinted; a miss is probed on `PROBE_WORKERS` threads
  (`fpcalc` + md5; the session stays on the main thread), since every folder is now fingerprinted.
- **`land`** — build the canonical graph from *everything imported* (run once, after all
  imports). Five numbered steps (printed via `console.step`): `do_unify` → `augment_aliases`
  → `match_aliases` → `copy_plays` → `refresh_date_added`. Step 1 binds files by the in-memory Apple
  path rebuild, then the identity ladder; its summary counts bindings per method. Step 5 lowers each
  track's `date_added` to its earliest evidence and prints "N dates moved earlier" (see *Date added*
  below). `-t/--threshold` (fuzzy alias
  match, default 0.4). **`land` makes no playlist** (no `--rebuild-playlists`, no `-m`): only
  a build takes one from a source (*Building playlists from a source*), so a re-landed snapshot never
  brings back a removed track.
- **`organize`** — copy (default) or `--move`/`-m` bound files into `LIBRARY_DIR`.
  The main is `TrackGroup.pick_main` — the owner's chosen file (`MainFileChoice`, the run's
  `main_choices` loaded once), else the best copy by `file_rank` (advisory tier, lossless, kbps, container).
  (The `FileOrganizer`/`organize_library` engine still defaults to *move*; only the CLI defaults to copy — the
  safer, non-destructive user default.) The per-file "picking best" lines are verbose-only.
  `--dry-run` is threaded into `FileOrganizer` (not just the session rollback): `transfer`
  checks both preconditions, then returns the planned path without creating directories or
  calling `shutil` — so `library_path` and the count are the real ones, and the summary reads
  "would be moved/copied". **Every file its own path:** `FileOrganizer` keeps a run-wide taken
  set (casefolded relative paths, seeded in `organize()` from every non-null `library_path`, added
  to as soon as a path is planned); `_free_rel` numbers past a taken path (`Title 2.mp3` in
  `Library/`, `Title 1.mp3`… in `Copies/`) and skips a numbered candidate already on disk, but a
  foreign file (no DB row) at the *plain* path still raises `FileExistsError` — a crashed run's
  leftovers must not be numbered past. `organize()` walks `pending_canons` (one canon per group, by
  id: groups with an unplaced file, an `is_main` file under `Copies/` *or a non-main file under
  `Library/`*), so the lower id keeps the
  plain path; a placed path is never given away. So a dry run plans
  exactly what a real run writes, collisions included. **Upgrade swap**: when a group's best file
  (unplaced, or placed in `Copies/`) is not the one already placed in `Library/`, `swap_upgrade`
  moves the old main to the next free `Copies/` path and puts the best file at the freed `Library/`
  path. Nothing is overwritten: if the upgrade's transfer fails, the old main goes back unless the
  upgrade already landed (then the DB records the upgrade as main); a partial upgrade under a new
  extension is removed. **Main in `Copies/`, no `Library/` file in its group** (#55):
  `relocate_main` moves it to `_free_rel(Library/)`. **A copy in `Library/` beside its main** (#58: two
  groups placed apart, joined later; or a main moved by the owner's choice): `evict_copies` moves it to
  the next free `Copies/` path, once the main sits in `Library/`, in every branch of `transfer_track`
  and counted as a transfer. All three take a file already in the library from its place (`_origin`:
  always a move, whatever `--move` says), else from `source_path` in the run's mode; `_undo_swap` keys
  "source gone" on that same origin. These are the only relocations; any other re-bind relocates
  nothing (fs-reconcile #12). A changed path reads to Navidrome as a remove + add — `navi push` after
  its rescan.
- **`dedup`** — batch rebuild of `Track.canon_id` from recording-identity groups
  (`normalize/dedup/recording.py`) + N flag-sets, layered with the manual pair decisions (see
  *Decisions*; they win over automatic grouping both ways). Prints each group, then a summary
  with superseded / dead decision counts.
  `-s/--set` (repeatable, comma-separated fields; title always implicit), `-c/--canon`
  (`added`/`year`; the compilation rank leads `canon_order` for every group, so `-c` only breaks
  ties after it). With no `--set` the CLI uses `RECOMMENDED_SETS` (see *Dedup tuning notes*);
  the `auto_deduplicate` library function still falls back to a single all-fields set. There is
  no interactive review: manual decisions go through the MCP tools.
- **`dedup-import FILE`** — the one way a decisions file enters the DB (idempotent; newest wins row by
  row; `store.import_document`), for a *foreign* or archived file. FILE is required: the library's own
  `decisions.json` is frozen since #84, and importing it unasked would bring back what was deleted since. Reads a v2 or v3 file as is and the old version-less group file by
  converting each group with the migration's conversion rules, decided at import time in file order —
  except the library's own file (either name), which is refused in that format (it is converted from the
  old DB by the migration script). Writes only the DB. See *Decisions file* below.
- **`playlists list [--service S]` / `import S NAME...` / `mirror S NAME...` / `unmirror S NAME...`**
  (`terminal/playlists.py`) — `S` is a service (`apple`, `spotify`). `import` builds the named playlists in
  the player once; `mirror` records a mirror and runs it at once; `unmirror` ends it and leaves the
  playlist. Every name is checked first (`BuildError`, exit 1, nothing written); every write takes `-n`.
  `import`, `mirror` and `gaps playlist` write the player, so they go through
  `terminal/player.py`. See *Building playlists from a source* below.
- **`sync listenbrainz [--since DATE]`** — the live play pull (`scrobbles/pull.py`, docs/model.md *Scrobble*): `ListenBrainzClient` (`cloud/listenbrainz/api.py`, urllib, token only in the
  `Authorization` header, `ListenBrainzError` messages never carry it) pages `GET /1/user/<u>/listens`
  forward by `min_ts` (the API answers the *oldest* `count` after it; `min_ts=0` would mean "latest", so
  it starts at 1), from `pull_start` = newest `LISTENBRAINZ`/`NAVIDROME` scrobble − `REFETCH` (3 days:
  late arrivals). `store_listens` stores them through `ListenBrainzListParser` (the export's parser
  rules), then runs `land`'s alias steps on the touched aliases only (`maybe_complete_alias`,
  `do_match_aliases(only_ids=)`, `copy_alias_plays`) and `refresh_date_added` on their tracks. A listen
  with `submission_client == "navidrome"` is stored with `platform = NAVIDROME` (no schema change).
  Navidrome need not be stopped. `sync all` runs the same pull first when `LISTENBRAINZ_USER` is set.
  The parser keeps one record per moment across the whole batch (the first seen), the model's "one
  scrobble per moment".
- **`sync apple` / `sync spotify` / `sync navidrome` / `sync all`** — a service subcommand rebuilds that
  service's mirrors in the player (`run_mirrors`; with none it needs no player); `navidrome` acts on an
  existing inbox (`trash.empty_inbox`), then refreshes airdrome's copy of the player's playlists
  (`copy.refresh`: only reads the player) and runs no mirror;
  `sync all` = plays, the inbox, every mirror, then the copy, in one adapter. **`terminal/player.py` is the one way a
  command reaches the player**: `check_player` (its API settings), then `open_player` (the adapter; a
  `SubsonicError` exits 1). Navidrome keeps running; only `navi push` needs it stopped.
- **`navi push`** — requires Navidrome stopped (probes `NAVIDROME_PORT`, prompts unless
  `-y/--yes`, then writes its SQLite DB directly). Pushes play counts + ratings for
  `NAVIDROME_USER`. (Playlists moved to `sync`.) A main with no Navidrome `MediaFile` makes
  `update_track` return None (not 0, a real count); `sync_all` reports those as "N tracks not in
  Navidrome" and returns `SyncCounts(synced, missing, plays)`.
- **`maint renormalize`** — recompute `_norm` fields on tracks, aliases, and files (the escape
  hatch for a normalization-rule change, instead of a full reimport).
- **`maint enrich`** — re-enrich pass over existing `TrackFile`s (fs-reconcile #11): tags, ids,
  md5 from `tag_path` (the source while it exists, else the library copy), fingerprint via `fpcalc`
  (`--workers`). Skips unchanged files unless `--force`; a fingerprint is reset only when the bytes
  changed. Changes no binding. It is the Picard pickup (#52, docs/model.md *File*, manual — nothing
  watches the sources): a source whose md5 moved is copied over its library copy (`_refresh_library_copy`,
  `.part` + `os.replace`, behavioral `dry_run`), and when the audio is the same (`sameness.same_audio`:
  bytes or fingerprint within the gap, ids and advisory ignored) its version labels, main file choices
  and file pairs move
  to the new hash (`store.carry_file_decisions`; the old row stays only while another file has those
  bytes).
  Summary counts tags changed (`_TAG_FIELDS`), recording ids gained, copies refreshed, decisions moved.
- **`maint untagged`** — read-only list of files with no `recording_mbid` (AcoustID ids count as ids),
  by folder of `tag_path`, most played first (plays of each file's dedup group, a group once per folder;
  `library/untagged.py`). `--picard F` writes `LOAD <shlex-quoted path>` lines for `picard -e FROM_FILE F`
  (Picard has no playlist loader), `--files F` one path per line, `--limit N` folders printed.
- **`maint acoustid`** — fills `recording_mbid` (method `acoustid`) for fingerprinted files without
  one, only when the top AcoustID result scores ≥ 0.9 and names one recording. `--limit N`. Needs
  `ACOUSTID_CLIENT_KEY`; an invalid key aborts, any other failure is counted.
- **`gaps release [MBID...] [--artist A] [--all] [--one-track]` / `gaps artist NAME|MBID [--type T]... [--refresh]` /
  `gaps playlist MBID [--name N] [-n]`** (`terminal/gaps.py`, #56; docs/model.md *Gap*, *Release
  playlist*) — the only commands that reach MusicBrainz (`cloud/musicbrainz/api.py`, online client);
  `release`/`artist` only read, `playlist`
  builds one playlist in the player, once. See *Gaps* below.
- **`tag fetch ARTIST [--type T]... [--refresh]` / `tag plan [ARTIST]` / `tag stage ARTIST [-r MBID]...
  [--all] [--no-picard] [-n]` / `tag adopt ARTIST [-n]` / `tag clean ARTIST [-n]`** (`terminal/tag.py`,
  #66; docs/model.md *Tagging workspace*) — `fetch` is `make_plan` on the online client (it fills the
  cache); every other one runs offline. `plan` with no artist lists `untagged_artists` (most played
  first). `stage` writes only workspace files (behavioral `dry_run`), `adopt` writes sources then runs
  `reenrich` on the subset, `clean` deletes proven originals. See *Tagging
  workspace* below.
- **`trash run [-n]` / `list` / `undo ID... [-n]` / `purge ID...|--all [-y] [-n]`** (`terminal/trash.py`,
  #126; docs/model.md *Removal*, *Quarantine*) — `run` is one pass over the `🛫 Trash` inbox and the only thing
  that makes that playlist; `purge` is the only thing that deletes a removed file. See *Removal* below.
- **`mcp`** — serves the MCP tools (`mcpserver/`) over streamable HTTP on `127.0.0.1:AIRDROME_MCP_PORT`
  at `/mcp/<AIRDROME_MCP_TOKEN>`. Like `status` it bypasses the root callback (same early return) and
  **never migrates**: it exits 1 without a token, or off head (`migrations.schema_state()`: `behind` →
  "run `uv run alembic upgrade head`"; `unknown` revision, e.g. pre-squash → "recreate the DB", README
  *Recreating the database*). It reads no decisions file. Edit and verdict tools hold one module-level
  write lock (`write` in `server.py`; sync tools run in a threadpool, and an edit replans the library
  from what it reads, so two overlapping edits would each plan without the other's decision), and the
  server sets `mask_error_details=True`, so only `ToolError` messages
  reach the client. Same/different edits (`library/edits.py`) store one pair decision (`origin=mcp`), then replan
  the whole library (`plan_dedup` with the CLI's recommended sets) and apply the plan to the tracks the
  edit can reach (`edit_scope`), so the result equals the following `dedup` run; `is_main` is re-picked
  only for the touched roots (`recompute_main_files(s, root_ids)`). Only `EditError` refusals are an
  unknown id and `a == b`; a manual `same` crosses recording ids. It runs uvicorn
  on `server.http_app(path=...)` with `access_log=False` instead of `FastMCP.run`, because both the
  access log and FastMCP's own "Starting MCP server … on http://…/<path>" line print the path, and
  the path is the token. `test_server_logs_never_contain_token` guards this end to end.

## Architecture

### Data flow

1. **Import** (`ingest/`) — `import` auto-detects each source and writes raw
   `SourceTrack`/`SourcePlaylist`/`TrackFile` + `TrackAlias`/`TrackAliasScrobble` rows.
   Format parsers live under `cloud/` (Spotify, Last.fm, ListenBrainz, iTunes XML, Apple
   Media Services) plus a local folder scanner. `maint enrich` / `maint acoustid` add identity
   evidence to existing files.
2. **Land** (`library/unify.py`, `library/ladder.py`, `scrobbles/`) — unify source rows into
   canonical `Track`s (no playlists), bind files (Apple path rebuild first, then the identity ladder
   for the rest — see *Identity ladder*), then augment aliases, bind them through the alias
   ladder, and copy scrobbles into `TrackPlay` history, then lower each track's date added to its
   earliest evidence (`library/dates.py`). Needs the full picture.
3. **Organize** (`library/organize.py`) — move/copy bound files into a structured directory.
4. **Deduplicate** (`normalize/dedup/`) — group duplicates by recording identity (shared
   recording id, close fingerprint) ahead of the flag-set buckets; twins link to a canon via
   `Track.canon_id`. Manual decisions (`PairDecision`, `CanonChoice`, keyed by track natural key) are
   resolved newest-first by `normalize/dedup/decisions.py` and layered over the automatic groups by
   `auto.plan_dedup`; see *Decisions*. Rationale: [docs/design/dedup-decisions.md](docs/design/dedup-decisions.md).
5. **Sync** — push play counts + ratings into Navidrome's SQLite DB (`navidrome/`); rebuild the
   playlist mirrors and refresh the copy of Navidrome's playlists (`playlists/`, see *Building playlists from a
   source* and *The copy of the player's playlists*).

Off the pipeline, for the owner's AI client:

- **`wanted/`** — `verdicts.py` stores the owner's `wanted`/`skip` call (`WantedVerdict`, on the key of
  a group's canon or of one alias, joined back to rows by key; `skip` beats `wanted`); `lists.py` builds
  the two paged wanted lists (library groups with no file; file-less played groups + unmatched scrobbled
  aliases).
- **`library/edits.py`, `library/card.py`** — manual point edits (`mark_same`/`mark_different` stored
  as pair decisions — `mark_same` with the owner's canon stored as a `CanonChoice` before the
  replan; `suggest_canon` names the higher advisory tier when none is given, never picks it —
  `mark_same_files` as a `FilePairDecision` that only ever clears `unsure` and re-picks the main,
  `set_version_label` — the one narrow re-bind: a `VersionLabel` on the file's hash, every bound file
  of those bytes moved to the get-or-created track with that `version`, a `different` pair between the
  two tracks, both mains re-picked; `None` drops the label and moves the files back —
  `choose_canon` as the newest `CanonChoice` then the same replan as same/different —
  `choose_main_file` as a `MainFileChoice` on the file's hash after dropping the group's other choices,
  `clear_main_choice` dropping them all, both re-picking only that group's main —
  `bind_aliases`/`reject_aliases`) and the track card / unmatched-alias candidates. **`apply_plan`
  writes in two phases** (unlink every moved track, flush, then link): a canon swap inside a group is
  otherwise a cycle in one flush (`CircularDependencyError` on `Track.canon`).
- **`library/search.py`** — `search_music`: whole-word match (last word a prefix, never substrings —
  `a-ha` normalizes to `aha`, inside `baha`) over track norms and over paths *relative to* each search
  root; a matching folder folds its subtree and names its subfolders with no audio (cover art left
  behind). Walked on every call, no cache but the word splitter's.
- **`library/review.py`** — `review_pairs`: the owner's review list, computed on every call (no queue
  table): each `unsure` file against the best file of its group it is not decided about (`file` rows),
  and the recording scan's length-gap track pairs (`tracks` rows); every side shows its advisory. A
  pair drops out once a pair or file-pair decision covers it, or a main file choice names either file.
- **`wanted/gaps.py`, `playlists/release.py`** — the gaps and release playlists; see *Gaps* below.
- **`playlists/edits.py`** (#92) — the AI's edits of the player's playlists through the Subsonic adapter
  (list, show, add, remove, reorder, rename, create, delete), on the player's song ids. Order per edit:
  refuse what the next run would undo (track edits on a mirror, by `PlaylistMirror.player_id`; a name
  the player has — a retry after a lost answer must not duplicate —, readonly, a reorder that is not an exact permutation, a removal
  whose index no longer holds the song named with it), hold the edit in the adapter,
  `copy.keep` (the copy := the player's list, held writes included; makes the copy when there is none), then
  `adapter.commit()` last. Deleting a mirror's playlist deletes the mirror.
  The adapter counts write calls (`write_calls`) and `SubsonicError.answered` says the player refused a
  call outright: the server reports "nothing was changed" only then or before any write, else "may have
  reached the player".
- **`mcpserver/`** — `build_server(engine)` wraps those as 36 FastMCP tools; each call runs in its own
  `tool_session`. A tool's docstring is what the AI reads, so semantics belong there. The playlist tools
  (`player`) build a `SubsonicAdapter` per call and turn a `SubsonicError` (a `RuntimeError`, which the
  server would mask) into a `ToolError`. `mirrors_run` is `several`: it commits mirror by mirror, so its
  error says the ones before the failure are done.
- **`mcpserver/schedule.py`** (#95) — a daemon thread of `airdrome mcp` acting on the inbox (`run_trash`,
  #126), then running every mirror, each
  `MIRROR_PERIOD_HOURS` (unset: no thread; no player set up: a note, no thread), the first time at start, a failed run
  again after `RETRY_SECONDS`. Holds the server's `WRITE_LOCK`; prints changes, stuck mirrors and errors only
  (an unexpected error by its type alone: a database error's text holds values).

### Import / source design

- One `Importer` ABC in `ingest/base.py` (named `Importer`, not `Source`, to avoid colliding
  with the `Source` enum): `provides: ClassVar[DataKind]`, `classmethod detect(path)`,
  no-op `import_tracks/playlists/scrobbles`, and `ingest()` running them in dependency order.
  `sources.py` holds the concrete importers; `registry.py` (`detect`/`BY_NAME`) is loud on 0
  or >1 matches.
- `Source` is one StrEnum collapsing platform + provider (APPLE_XML, APPLE_MS, SPOTIFY,
  LASTFM, LISTENBRAINZ, NAVIDROME) with a `.service` property (both Apple values → "apple").
  Apple is one *service* but two *export providers*; the (provider, source_id) split is
  load-bearing — fine granularity is canonical, coarse "service" is derived.
- Apple Media Services exports bury activity files in a *nested* zip (layout varies), so
  `AppleMsImporter.detect` recurses into nested zips.
- Folder scan writes only `TrackFile`; `do_unify` resolves orphan `TrackFile`s through the
  ladder (no `SourceTrack(FOLDER)` layer, no FOLDER enum value). `read_tags` (`library/tags.py`)
  decodes mutagen's bytes values (MP4 freeform, ID3 UFID) explicitly — `str(bytes)` breaks id
  equality across containers.
- **Spotify is the account-data export** (`cloud/spotify/library.py`, `SpotifyImporter`, `provides =
  TRACKS | PLAYLISTS`; `detect` keys on `YourLibrary.json` / `Playlist*.json`, zip or folder).
  `YourLibrary.json` `tracks` → `SourceTrack(SPOTIFY, source_id=uri)` plus one synthetic playlist
  "Liked Songs" (`source_id="liked"`, file order); `Playlist*.json` → `SourcePlaylist(source_id=name
  key, date_modified=lastModifiedDate)`, members from `item.track` (each once), tracks of playlists
  become `SourceTrack`s too (date added = earliest `addedDate`). The owner's own playlists and those of others cannot be
  told apart (`collaborators` is always empty), so all come in and the owner's pick decides; same-name
  playlists of one export are one copy; another export adds a copy (`store_copy`, see *Building
  playlists from a source*).
  `localTrack` items are skipped and counted. No streaming history (the scrobble half is retired).
- **The Apple path rebuild binds `apple_xml` rows only** (`_bind_track_files`): other providers' rows
  reach their files through the ladder.
- **An `apple_xml` `SourceTrack` is keyed by its Persistent ID** (`source_id`; the `Track ID` is
  renumbered between exports and kept only as `extra.apple_track_id`, #42; rows from before that were
  re-keyed by `c8d2f05b7a14`, #105). `do_import_tracks` returns a `TrackImport` (created / updated /
  skipped): a stored row is rewritten from the export in place (same id, same `track_id`)
  unless the row's `extra.export_date` (the plist `Date` it was written from) is newer; a track with
  no persistent id is skipped and counted. `native_id` still reads `extra.persistent_id` first, which
  equals `source_id` for an imported row.

### Session lifecycle

Sessions are created centrally in the root `app` callback (`terminal/app.py`) and stored as
`AppState(session, dry_run)` on `ctx.obj`; a close hook commits, or rolls back under
`--dry-run`. A commit that fails there is rolled back, reported in red ("nothing was saved") and
exits 1 — the command has already printed its summary by then. **Only a command that returned
normally is committed** (`typer.Exit(0)` counts as normal): on any other exception — an error,
`typer.Exit(n≠0)`, Ctrl-C — the close hook rolls back and never raises, so the command's own
traceback or exit code reaches the user (#8). The hook cannot see the exception itself: standalone
Typer raises `Exit(0)` from `ctx.exit()` inside `with ctx:` even on success, so `_RootGroup.invoke`
sets `ctx.meta["airdrome.failed"]` and `_finalize` reads it. A command therefore never needs its own
`session.rollback()` before refusing. `upgrade_to_head()` runs inside the
callback (not at import), so a bare `airdrome`, `status`, `mcp` and any help request skip it. Click
runs the root callback *before* a subcommand parses its own `--help`, so the root group
(`_RootGroup`) keeps the raw argv in `ctx.meta` and `_wants_help` returns early on a help token
before any `--`; without it `<sub> --help` migrated the live DB (an `alembic` crash, 2026-10-17).
A bare group (`airdrome maint`) still migrates before printing its help.
`upgrade_to_head` asks `schema_state()` first and raises `UnknownRevisionError` on an unknown stamp;
the callback prints `RECREATE_HINT` (shared with `mcp`) and exits 1 instead of alembic's traceback.
Typer vendors its own Click (`typer._click`): use `typer.Context`, never `import click`.
`expire_on_commit=False` keeps ORM objects populated after a commit, so
code (and MCP tools building their answer) can read them without a reload.

**When adding a CLI command:** take `ctx: typer.Context` first, read `state: AppState =
ctx.obj`, set `state.dry_run = dry_run` if exposed, pass `state.session` to business logic.
Business logic takes `s: Session` and uses `s.flush()` for intermediate persistence — it
must **not** call `s.commit()`. Intentional exception: a build
(`playlists/build.py`, `mirrors.run_mirrors`) commits once per playlist, right after the player took it, so the id of a playlist already made is never lost; its `dry_run` returns the plan before
any flush. The second exception is `library/removal.py` with `playlists/inbox.py`: a removal has to be durable
before the player and the disk follow it.
`test_cli_dry_run.py` runs every write command with and without `-n` on the real callback (the `trash` group in
`test_trash.py`). The MCP server is the
second session owner outside the callback: `mcpserver.session.tool_session` opens one session per
tool call, commits on success, rolls back on any exception — so a
tool call is one transaction, and the domain functions it wraps still only flush (a build is the exception
above).

**A rollback only undoes the DB.** A command that also writes outside the session — files,
an external backend — must take `dry_run` as a *behavioral* argument and skip the side effect
itself; `state.dry_run` alone is not enough (see `organize`, and the mirrors of `sync`).
The other way to satisfy the rule is to hang the side effect off the commit itself (an
`after_commit` listener), so a rollback never reaches it.

### Key models (`models.py`)

- **`Track`** — canonical track; normalized `_norm` title/artist/album fields; unique on
  (title, artist, album, album_artist, version) with `NULLS NOT DISTINCT`, so that raw tuple names at
  most one track (it is what a decision's key is). `version` is NOT NULL, `""` unless the owner labeled a
  file (`VersionLabel`): **pin it in every natural-key lookup** (`ladder._tags_key` takes the file's
  label, `unify` and Apple sources `""`, the alias exact rung prefers `""`), or a labeled twin makes the
  lookup ambiguous. Self-referential `canon_id` links a twin to its
  canon — and is *terminal* (a canon is never itself a twin; no chains), so readers resolve
  with a single hop. `canon_folded` marks a twin outside its canon's *core* (joined only through a
  manual decision); `TrackGroup.core_members` / `main_candidates` read it (see *Navidrome integration*).
- **`PairDecision`** — a manual `same` / `different` about two tracks, each named by its natural-key
  JSON text (`key_a < key_b`, unique per unordered pair), with `decided_at` and `origin`
  (`mcp` | `import` | `migrated`). **`CanonChoice`** — a manual pick of a track as its group's canon
  (unique per track). **`WantedVerdict`** — `kind` (`track` | `alias`, or a gap's `recording` | `release` | `release_group`,
keyed by MusicBrainz id, see *Gaps*) + `key` text, unique per
  target, with `verdict`, `note`, `decided_at`, `origin`. **`AliasReject`** — an alias key, unique.
  **`AliasBind`** — an alias key (unique) + `track_key`, the key text of the canon it was bound to (#88). No FKs
  to `Track` or `TrackAlias` on any of them: a decision outlives the row and a rebuilt DB; one naming no
  live row is *dead* and nothing cascades. Keys compare raw columns, never `_norm`; in SQL a key text
  column is compared as `jsonb` against `jsonb_build_array(<raw columns>)` (`store.key_json`,
  `track_key_json`, `alias_key_json`, `is_rejected`) — exact, NULL-safe, hashable.
- **`TrackFile`** — audio file on disk with Mutagen-extracted metadata; `is_main` flags the
  best copy (`file_rank`: explicit > unmarked > clean, then lossless, kbps, container; `codec`,
  `advisory` read from the file); `library_path` is the organized destination; `enrich()` reads tags,
  ids, codec, advisory and md5 from `tag_path` into the row (no fingerprint — `fingerprint_files` adds it).
  `tag_path` is the copy the owner tags: `source_path` while it exists, else the library copy
  (`organize --move`); `absolute_path` (library copy first) stays what organize/acoustid/search read.
  `unsure` marks a file bound beside files it is not surely the same as (set at bind, see *Identity
  ladder*): `main_candidates` leaves it out unless nothing else is left. `copies_date` is the earliest
  date of the copies import collapsed into it, read as date-added evidence.
- **`VersionLabel`** — the owner's version label on one file (`content_hash` unique, `label`,
  `decided_at`, `origin`); no FK. Mirrored as `labels`. A labeled file skips the recording-level rungs
  and the Apple path rung and binds by tags to the track with that `version`.
- **`MainFileChoice`** — the owner's "this file plays in its group" (#58; `content_hash` unique,
  `decided_at`, `origin`); no FK. Mirrored as `mains`. `TrackGroup.pick_main` (the one picker every
  `is_main` writer calls: `recompute_main_files`, `organize`) returns the group's file with the newest
  choice, over `file_rank`, the core and `unsure`; a hash in no file of the group is ignored there.
  Import's "upgrade" outcome still compares with the best candidate by rank, not the choice.
- **`FilePairDecision`** — the owner's "same" about two files (`hash_a < hash_b`, content hashes, unique
  per pair), `kind`, `decided_at`, `origin`; no FKs. Mirrored as the `file_pairs` section.
- **`TrackAlias`** — one scrobble-source entry per unique (title, artist, album) — no platform column,
  and without NULLS NOT DISTINCT, so two aliases can share a key when a field is NULL (they then share
  one verdict or reject).
- **`TrackAliasScrobble`** — an individual play event; `copy_plays` materializes matched
  aliases into canonical **`TrackPlay`** history.
- **`PlaylistMirror`** — the owner's rule to keep one source playlist in the player: `service`
  (`Source.service`), `name_key` (unique together), display `name`, `decided_at`, `origin`; no FKs. In a
  decisions document as `follows`. `player_id` (unique, None before the first run) is the player's id of its
  playlist, the only thing that finds it; not in the document, and an import never clears it.

### Normalization & matching (`normalize/`, `match.py`)

All text fields have `_norm` variants (lowercased, accents stripped). Fuzzy dedup and alias
matching use PostgreSQL trigram similarity (`pg_trgm`), weighted artist/album_artist 75%,
album 25%. Threshold defaults to 0.4.

### Identity ladder (`library/ladder.py`, `library/fingerprint.py`, `normalize/dedup/recording.py`)

Rationale, calibration and acceptance numbers:
[docs/design/identity-ladder.md](docs/design/identity-ladder.md).

- **Rung order.** File → track: Apple path rebuild first (in memory, `PathTailIndex`; beats the
  file's tags), then `resolve_file`: recording id → fingerprint → tags, a new `Track` from tags
  last. Alias → track: the owner's `AliasBind` first, then player-submitted id → exact tags → trigram
  fuzzy; the ListenBrainz-mapped id
  only breaks ties, never binds or groups. Every binding records `BindMethod` + confidence
  (`TrackFile.bind_*`, `TrackAlias.match_*`, `Track.canon_*`).
- **`Track` rows are never re-keyed or merged.** Recording identity groups tracks as twins, which
  keeps the natural keys (title, artist, album, album artist) and the pair decisions that name them valid.
- **One recording id per group.** A track's id is the one its files agree on (`recording_of_track`);
  disagreeing files leave it with none (`dedup` reports it as conflicted). Nothing binds or links
  across two ids. A manual `different` is a hard, transitive cannot-link in `dedup` — unless a newer `same` joined the
  two (newest wins). A manual `same` is the one thing that crosses recording ids.
- **The fingerprint representative** of a track is its highest-bitrate fingerprinted file, never
  `is_main` (which `dedup` itself rewrites), so `dedup` is idempotent.
- **Fingerprints:** stored as signed int32 (mask `0xFFFFFFFF` before comparing). `FP_MATCH = 0.89`;
  a match links only when durations differ by ≤ 2 s (`FP_MAX_DURATION_GAP`), else it is a review
  candidate. `similarity` compares fingerprints packed into one integer each (shift + mask + XOR +
  `bit_count` per offset, exactly the per-item score; `test_packed_similarity_equals_the_item_by_item_score`
  keeps the old loop as the reference). `FingerprintIndex` takes each key once (`add` raises on a
  repeat) and keeps a bucket's first key as a plain int. The fingerprint matches are the bulk of every
  scan (~10 s on the live library); everything else in a replan is ~2 s.
- **`MatchCache`** (`recording.py`, #50) — the MCP server's one cache: the matches between
  *fingerprints*, each named by the md5 of its bytes (`md5(array_send(fingerprint))`, read in SQL on
  every scan by `_file_rows`, ~0.25 s); each scan maps its tracks' representatives onto them afresh
  (tracks sharing one fingerprint match each other, as the index did). Valid while it covers every
  representative fingerprint: a file moving between tracks (a version label, a `land` re-bind) or going
  away rebuilds nothing; an unseen fingerprint rebuilds, whoever wrote it, so nothing invalidates it by
  hand. Recording ids, durations, canon order and both union-finds are re-read every scan.
  `tool_session(engine, matches)` installs it in `session.info`; the CLI and the test `session` fixture
  run uncached. Its lock makes a rebuild single-flight (an index is ~0.5 GB while
  built). `scan_recordings` reads files from the database (`_file_rows`), never `Track.files`.
  `plan_dedup` loads the tracks once in canon order and hands them (and their rank) to the scan, the
  flag-sets, `_one_file_joins` and every `merge_overlapping_groups`.
- **One sameness rule** (`library/sameness.py`, `compare` / `surely_same`): identical bytes, or a
  fingerprint match within the gap with no counter-evidence (two recording ids, a different advisory —
  unmarked counts as its own). Import collapse and outcome, the bind step and `review_pairs` all use it.
- **Unsure at bind.** `resolve_file` flags a bound file `unsure` when its group (`peer_files`: the
  group's other sure files, else all of them) has files and it is surely the same as none, unless a
  `FilePairDecision` covers the pair (`LadderContext.same_files`). A recording id or tags group a copy
  but never let it replace one. Rebuilt only when a file is bound; not a queue.
- **A rejected alias is one whose key has an `AliasReject`** (`reject_aliases`, which also unbinds it
  with `match_method = None` and deletes its `TrackPlay` rows): matching skips it whatever its
  `match_method` (`_unbound_aliases` NOT EXISTS), and `bind_aliases` deletes the reject. Nothing reads
  `match_method == MANUAL` as "rejected". Never unbind with `alias.track = None` — `Track.aliases` is
  delete-orphan, so that deletes the alias; set `track_id = None`.
- **A bound alias is one whose key has an `AliasBind`** (`bind_aliases`, keyed by the canon's natural key;
  `reject_aliases` deletes it). `do_match_aliases` applies it before the ladder (`binds_by_alias` +
  `live_keys`, read once per run; MANUAL, 1.0, to the canon of the named track), in `land` and the live
  pull alike; a bind naming no live track is dead and leaves the alias to the ladder. A key never holds
  both: `import_decisions` keeps the newer (`_settle_bind_or_reject`; the reject on a tie).
- **`ACOUSTID_CLIENT_KEY`, `AIRDROME_MCP_TOKEN`, `LISTENBRAINZ_USER_TOKEN` and `NAVIDROME_PASSWORD` are `SecretStr`s** and
  every Typer app sets `pretty_exceptions_show_locals=False`; never print any of them.

### Decisions (`normalize/dedup/decisions.py`, `store.py`) and the retired file (`mirror.py`)

Why pairs, and the rejected alternatives: [docs/design/dedup-decisions.md](docs/design/dedup-decisions.md).

Every owner decision (pairs, canon choices, wanted verdicts, alias rejects and binds, ...) is hand-made and
lives in the DB alone, which is durable and backed up (*Migrations*). Until #84 the DB was recreated on a
schema change, so every commit that touched a decision also rewrote `LIBRARY_DIR/.airdrome/decisions.json`,
and `land`, `dedup`, the MCP server and most write commands restored empty tables from it. **That file is
retired** (2026-12-22, after a restore from a real backup snapshot passed `scripts/restore_check.py`):
nothing writes it and nothing restores from it on its own — a stale file brought back automatically would
revive decisions the owner since changed. The live one is kept as a frozen archive, never deleted.
`dedup-import` is the one reader (an archived or foreign file); `mirror.py` keeps only the path helpers
(`readable_mirror`: the old `duplicates.json` when only it exists; `is_live_mirror`) and `write_mirror`,
which the two migration scripts below use. `DECISIONS_FILEPATH` (old name `DUPLICATES_FILEPATH`) still
names the library's file, `settings.decisions_file` resolves it. `export_decisions` (the v3 document) is
what the restore check compares.

- **Resolution** (`decisions.resolve`, pure): pairs apply newest first; at an equal `decided_at` every
  `same` before any `different`, then by key order, so the result never depends on row order. A
  `same` joins two components unless an accepted (newer) `different` separates them; a `different`
  separates unless a newer `same` already joined them; the loser is *superseded*. An end naming no live
  track makes the decision *dead*: ignored, kept, counted (`status`, `auto_deduplicate`). A group's
  canon is the newest `CanonChoice` among its members, else `canon_order`.
- **Format v3** (`MIRROR_VERSION`): `{"version": 3, "pairs": [{a, b, kind, decided_at, origin}],
  "canons": [{track, decided_at, origin}], "verdicts": [{kind, key, verdict, note, decided_at, origin}],
  "rejects": [{alias, decided_at, origin}], "binds": [{alias, track, decided_at, origin}] (#88, added
  without a bump), "file_pairs": [{a, b, kind, decided_at, origin}]}` (file
  pairs by content hash, `a < b`), `"labels": [{content_hash, label, decided_at, origin}]` — both added
  without a bump, absent in older files; track keys as `[title, artist, album, album_artist]` plus the
  version only when it is not empty (`TRACK_KEY_FIELDS`, `key_list`/`key_text`; `parse_key` reads 4 or 5
  items, so unversioned keys and old mirrors stay byte-identical; `store.track_key_json` builds the same
  4/5 shape in SQL with a `CASE`), alias keys as `[title, artist, album]` (`ALIAS_KEY_FIELDS`),
  deterministic order. `"follows": [{service, playlist, decided_at, origin}]` (the mirrors; `playlist` the
  display name, keyed by `playlist_key` on read; the `mode` and the `seen` section of a file from before #95
  are ignored) and `"mains": [{content_hash, decided_at, origin}]`
  (#58) were added the same way. Every section is
  optional on read and unknown top-level keys are ignored, so later sections need no bump. `load_v2` stays (v2 = pairs + canons; `scripts/migrate_dedup_groups.py`
  still writes it); `load_document` reads either.
- **Upsert rule, everywhere:** a row replaces an existing one on the same pair / track / target / alias
  only if strictly newer; so an import keeps the file's timestamps and newest wins row by row.
  `import_decisions` rejects any decision listed twice and clamps a future `decided_at` to now. An MCP
  edit that lands at or before the stored row's time is placed 1 µs after it (`store.edit_time`: the edit
  is the newest by definition).
- **A track verdict is stored on the key of the group's canon** (verdicts on other members' keys and on
  their bound aliases' keys are deleted); it is never re-keyed on `dedup`: `group_verdicts` folds every
  member's verdict, so one keyed on a canon that later became a twin still counts.
- **`DECISION_TABLES` / `PLAYLIST_TABLES`** (`store.py`) name the decision tables: what a migration must
  carry and what the tests' rebuild (`factories.wipe_all_but_decisions`) keeps.
- **Carrying over an install from before #14** (once, before the rebuild):
  `uv run python scripts/carry_over_decisions.py OUT [--mirror PATH]` reads the OLD schema's
  `wantedverdict` (joined to `track` / `trackalias`) and the rejects (`track_id IS NULL AND
  match_method = 'MANUAL'` — the old ORM stored enum names) with raw SQL, read-only, merges them into the
  decisions file and writes OUT as v3 (origin `migrated`; rejects had no time, so they are decided now).
- **Migrating an existing install** (once): `uv run python scripts/migrate_dedup_groups.py OUT` reads
  the live `dedupgroup` tables (before the schema change; `normalize/dedup/legacy.py` holds the
  conversion) and writes a v2 file plus a report of the overlapping clusters. Review it, `pg_dump` the
  old DB (always, not a plain drop: the conversion can then be re-run), recreate the DB, then
  `import` → `dedup-import <the v2 file>` → `land` → `dedup`; `status` should show ~0 dead decisions.
  README *Recreating the database* says so too. `dedup-import` refuses the library's own file in the old
  format, since importing it onto itself drops (before `land`) or reorders (after it) the decisions.

### Removal (`library/removal.py`, `playlists/inbox.py`)

docs/model.md *Removal*, *Quarantine* are the spec (#126); docs/design/model-notes.md *Removal and the
quarantine* keeps the reasons.

- **`Removal`** (`key` text of a track, unique; in `DECISION_TABLES`, not in the retired decisions document) is
  the decision, one row per member of the removed group. **`TrackFile.removed`** is computed from it by
  `persistence.flag_removed`: at the head of every `recompute_main_files` and at the end of `do_unify`. A file is
  removed when its track is, or when its group has a removed member and nothing *placed* that is not.
- **`library_path` holds the quarantine path** while a file waits there (`quarantined`, `place` = the path without
  the prefix; `_seed_taken` reserves `place`). `settle` moves every file whose place disagrees with its flag,
  both ways, and is safe to run at any time; a purge nulls the path and keeps the row.
- **Two kinds of reader.** What places, plays, tags or shows files skips `removed` (`TrackGroup.live_files`,
  `main_candidates`, `pending_canons`, `reenrich`, `untagged`, the tagging plan, review, acoustid). What answers "do we
  know this recording" keeps them: the ladder, the recording scan, `_one_file_joins`, `classify`,
  `lists._filed_roots`. A new query over `TrackFile` has to pick one.
- **Gaps** hold them apart (`Holdings.removed`, entry state `removed`): neither had nor missing, and a release
  known only by removed files is not checked.
- `lock` (a transaction-level advisory lock; also taken by `organize_library`) keeps the server's schedule and a
  command from moving files at once, and expires the session: nothing read before the wait is trusted.

### Date added (`library/dates.py`)

`Track.date_added` is the earliest evidence of the track: a `SourceTrack.date_added`, the dates of
its files (`file_dates`: min of mtime, ctime and birth time, over `source_path` and the library
copy) and its first `TrackPlay`. Each value outside 1990-01-01..now is dropped on its own.
`refresh_date_added(s, ids=None)` only ever lowers the stored date (`min(stored, evidence)`), so a
re-run changes nothing. It runs as `land` step 5, after a folder import binds files, and after
`bind_aliases`; a skipped `have` copy at folder import lowers its group canon directly
(`lower_date_added`), since that file is stored nowhere. `_file_defaults` seeds a track made from
tags with `file_dates`, and `organize` copies with `shutil.copy2` so a library copy keeps its mtime.
No column stores file dates: they are re-read with `stat` each time.

### Gaps (`wanted/gaps.py`, `cloud/musicbrainz/api.py`, `playlists/release.py`)

docs/model.md *Gap* and *Release playlist* are the spec (#56); docs/design/model-notes.md *Gaps* keeps the
finer points and the reasons.

- **Ids come from the tags only**: `TrackFile.release_mbid`, `release_group_mbid`, `album_artist_mbids`
  ("; "-joined; some files hold several ids "/"-joined in one value, so `gaps.mbid_ids` splits on both, #68; `tags._text` joins an ID3 frame's `.text` list the same way —
  `str(frame)` NUL-joins, which Postgres text refuses) are read by `read_tags`
  (Picard's `MusicBrainz Album Id` / `Release Group Id` / `Album Artist Id` in each container) at scan
  and `enrich`; nothing looks them up. `holdings(s)` reads every *bound* file once: `had` (recording id
  → canon root), owned releases (their recordings, album-artist norms and ids), owned release groups, and `album_artist_ids`: per credited name (album artist, else the track artist when the file names none) the files carrying exactly one album-artist id other than Various Artists' (`VARIOUS_ARTISTS_MBID`). `artist_mbids_named` reads only that, so a compilation's album artist never becomes a track artist's id (#68).
- **Had = a bound file carries the recording id.** No title fallback, so a recording verdict can never
  meet a track verdict on one song (a recording id only comes from a file).
- **Merged recording ids** (`release_view`): a tracklist entry nothing has asks `mb.recording_id` (a
  `/recording/<id>` lookup, kept for good; a merged id answers under the id it leads to) of each bound
  file with the entry's normalized title whose id the tracklist does not list (`Holdings.by_title`); a
  match counts as had (and `here` when that file is from this release). Titles only pick whom to ask,
  so a run costs a lookup per such candidate, not per file. Every reader of a release goes through it
  (`release_gaps`, `build_release_playlist`); offline an unlooked-up id is no evidence.
- **`MusicBrainz` client**: urllib, injectable `fetch`/`clock`/`sleep`/`now` (tests use a canned
  server, never the network); `MIN_INTERVAL` 1 s between request starts, 503/429/network retried
  `RETRIES` times with doubling `BACKOFF`, 404 → `NotFoundError`, nothing cached on error. One JSON file
  per request URL (sha1) under `settings.musicbrainz_cache`; releases kept for good, browses and searches
  `LIST_TTL` (a week; `refresh=True` re-asks them). `offline=True` serves the cache (stale too) and raises
  `NotCachedError`: **the MCP tools are offline** (`server._offline`) — a tool call never waits on
  1 req/s, and only the CLI writes the cache. Generic User-Agent naming the app and its repo only.
- **Gap verdicts** are `WantedVerdict` rows of kind `recording` / `release` / `release_group` whose `key`
  is the MusicBrainz id **as JSON text** (`decisions.mbid_key`): the `jsonb` comparisons over
  `wantedverdict.key` (`group_verdicts`, `_on_tracks`) may cast every row whatever the kind filter, so a
  bare id would make them fail. The mirror writes the bare id (`_target_list` / `parse_target_key`).
  `set_verdict` / `clear_verdict` take `recording_mbid` / `release_mbid` / `release_group_mbid` (one
  target in all). A release's verdict falls back to its release group's.
- **Singles under a skip** (`_singles_under_skips`) browse releases by release group with recordings,
  only when singles are in the view and a skipped group exists; a skip filter hides nothing.
- **Release playlist**: `build_release_playlist` maps each tracklist entry through `had` to the canon and
  builds the playlist in the player once (*Building playlists from a source*); a name the player has is
  refused, so an acquired track means deleting it and building again.
- **One track owned** (#63, `_one_track`): of the *owned* releases (`--artist` included), one with gaps
  where `here + by_group == 1` and no verdict on it, its group or a listed entry is left out unless
  `one_track` (CLI `--one-track`); `ReleaseReport.hidden_one_track` counts only rows that would
  otherwise be listed (after the skip/verdict/complete filters). A named release is never hidden.

### Tagging workspace (`tagging/`)

docs/model.md *Tagging workspace* is the spec (#66); docs/design/model-notes.md *Tagging workspace* keeps
the finer points and the reasons.

- **`plan.py`** — `artist_files` (artist/album-artist norm naming the artist in whole words, or the
  artist id in `album_artist_mbids`; a gone source is reported, never staged); `editions` (the artist's
  release groups by `DEFAULT_TYPES` + the groups the files are tagged from, via
  `MusicBrainz.release_group_releases`, which parses the same browse `release_group_recordings` caches;
  bootlegs/pseudo-releases dropped); `match`, the greedy matcher: per round every edition `_explain`s
  the files left (recording id or title key within `TITLE_MIN`, length within `LEN_TOL`; plus wrong-cut
  runs: consecutive tracks in one folder, same container, running difference back within
  `RECUT_CLOSE`), the best by `_rank` (count, fit beyond `EQUAL_SPREAD`, official, the files' medium,
  earliest date, mbid) is taken. **Only files with no release id in their tags reach it** (#69): the
  others are grouped by the edition they name (`tagged_editions`: the group's kept list, else
  `mb.release(id)`, which follows a merged id and supplies a missing group; unreadable → `Plan.uncompared`,
  left alone) and `judge`d against the official editions of its group over all those files: `kept`, or
  `review` with the better edition whole in `PlanRelease.rival` (`Fit`: files within `LEN_TOL`, mean gap;
  thresholds `OWN_GAP`, `CLOSER_BY`). Judged editions seed `match`, so an untagged file joins its folder's.
  Title similarities are memoized per key pair: the editions share few
  titles, so a round is a dict lookup per file.
  **No lengths** (#112): `match` runs `_match_folders` twice, `_explain` over every folder, then
  `_explain_untimed` over the files left, so lengths always win; `PlanEntry.length` None is the mark
  (`PlanRelease.untimed`). `why_unmatched` gives each unmatched file its `Why` by its album tag.
  **Explicit / clean** (#110): `ReleaseTrack.advisory` (recording's disambiguation, else release's;
  `disambiguation_advisory`), `ArtistFile.advisory`; `_best_track` never returns a contradicting track, which
  is the one place matching, re-cuts, folder leftovers and `judge` go through. `_rank` then prefers tracks
  carrying a marked file's own mark; `_other_version` marks an unmarked explicit-or-clean tie `ambiguous`
  with the other edition as `rival`, which `stage` skips until named.
- **`workspace.py`** — `Manifest` / `Entry` in `manifest.json` (version 1), saved whole after each
  release staged and each file adopted. No status field: `Entry.open` is `new_hash is None`.
  `stage` recomputes nothing from the DB — it takes a `Plan`, and by default only its entries that need
  work (`PlanEntry.tagged` false), never an edition with a `rival` (under review, or explicit-or-clean) unless
  named; `adopt` pairs copies by path, else by
  `same_audio` against the staged fingerprint (refusing a copy that fits two entries), checks the
  source md5 against `origin_hash`, copies the original into `replaced/` (verified) and the save onto
  the source via `.part` + `os.replace`, then `reenrich(file_ids=…, vouched={origin: new})` — the
  vouched pairs move the owner's decisions even across a re-cut. `clean` proves source md5, row hash and
  library copy md5 before unlinking.
- **`recut.py`** (ffmpeg concat demuxer + `-ss/-t` stream copy, `-map_metadata 1` keeps each source's
  tags; every output checked against its length), **`hints.py`** (the only tag writer: album id +
  release track id per container), **`picard.py`** (`picard -e LOAD mbid://release/<id>… <path>…`,
  spawned detached: with no Picard running that process is the GUI).
- MCP `tagging_plan` / `tagging_stage` / `tagging_adopt` call the same functions on `_offline()`;
  stage and adopt hold the write lock.

### Navidrome integration (`navidrome/`)

`navidrome/models.py` maps Navidrome's SQLite schema read-only; sync writes `Annotation`
(play counts, ratings) per user and checkpoints WAL before writes. `navi push` adds one `Scrobbles` row
per `TrackPlay` on the group's main file and sets `play_count` to the row count (a total, not an
increment). **A `NAVIDROME` play is skipped when the user has a `Scrobbles` row at that second on any
non-`missing` media file** (`TrackSyncer._has_scrobble`): Navidrome's `playTracker.Submit` records
`scrobbles.submission_time = ts.Unix()` and its ListenBrainz agent sends `listened_at = ts.Unix()`, so the
echo is the same second; every other play keeps the exact (main file, second) check, so a play pushed
onto a former main file is still re-pushed onto the new one. Track sync is
dedup-group-aware: exactly one `is_main` file exists per group (owned by whichever member
has the best copy — often a twin, not the canon), but plays are **summed** and rating/loved
**aggregated** across the whole group, so plays on other members aren't dropped. Both writers
keep the one-main invariant — `organize` picks it across canon+twins, and
`recompute_main_files` re-picks it whenever the canon graph changes (library-wide after `dedup`; scoped
to the touched roots after a point edit). **Core rule:** in a manually folded group the main comes from
the canon's *core* (the canon plus the twins automatic grouping alone joins to it; `canon_folded` False
on them), so a folded-in higher-bitrate file never becomes main; the whole group is the fallback only
when the core has no file (`TrackGroup.main_candidates`). `organize`'s upgrade swap and import
`classify`'s "upgrade" bar use the same candidates; when the main is already placed, `organize` puts
only manually folded files into `Copies/` (unless an upgrade swap runs, where every unplaced file goes
there). Selection only flips the
flag; the next `organize` relocates only for the upgrade swap (a better copy displacing the
placed main) and for a main left in `Copies/`, and any other relocation is the reconcile roadmap.

**Playlists go through the Subsonic API** (`subsonic/`, #91), the only way airdrome touches them:
`SubsonicClient` POSTs every call as a form with token auth (`t` = md5(password + salt)) in the body,
never the URL, and its errors name the server and the call only (`SubsonicError`, Subsonic `code` kept;
injectable `post`). `SubsonicAdapter` **holds writes until `commit`** (the API has no transaction): track
edits, renames and deletions per playlist, sent as one `createPlaylist(playlistId, songId…)` per changed list
(an emptied list as one `updatePlaylist` removing every position: Navidrome keeps the list when
`createPlaylist` names no song), then the renames, deletions last; `rollback` drops them. Two writes are
immediate: `create` (the copy needs the id) and `take_out` (the inbox: by position, from the read it makes). With `dry_run` any write call raises before it is sent: a dry run
stops before its writes, and this catches the caller that forgot. Tracks map by path: `__enter__` pages
`search3` with an empty query once and keeps song id ↔ path under `NAVIDROME_MUSIC_ROOT`; Navidrome reports
real paths only with *Report Real Path* on for the `airdrome` player, and a run with songs but none under the
root raises `SongPathsError` before any write. `locked` = OpenSubsonic `readonly` (smart or `sync`; a
file-backed playlist without `sync` is editable); `list_playlists` keeps `owner == user`. `navi push` stays on
the SQLite file. Tests: `tests/subsonic_fake.py` is a real localhost HTTP server answering like Navidrome 0.65
over the test's Navidrome file (`NavidromeStore`); `tests/test_playlist_names.py` holds the shared `player`
fixture (a test module importing its helpers imports `player` too).

### The copy of the player's playlists (`playlists/copy.py`)

docs/model.md *Playlist* is the spec. The hub, its merge bases and the three-way merge that were here until
#96: [docs/design/playlist-reconcile.md](docs/design/playlist-reconcile.md).

- `Playlist` is a copy of one player playlist, found by `player_id` (unique, NOT NULL) and never by name.
  Entries are canons, in the player's order, repeats kept; a song airdrome does not index is not in it.
- **`refresh`** reads the copies' ids, then the whole player, then writes: a player failing half way changes
  nothing. It compares through today's canons (`_stored`), so a `dedup` alone is no change. A listing without
  most of the copied playlists is a lost player (`Refreshed.lost`): nothing is touched until `sync navidrome
  --replace`, and `mirrors._run` ends no mirror (`player_lost`). It never writes the player.
- **`_set`** locks the copy's row until the commit (the server and a command are two processes).
- **`keep`** sets one copy, for an AI edit (`edits.py`) and a build (`build.py`), just before the player's own
  commit.
- A track with no file is in no copy, so nothing about *wanted* may read `PlaylistTrack`: `wanted_library`
  counts the current **source** playlists (`source_remote.current_playlists`, grouped by name with
  `norm.playlist_key_sql`, which folds less than `playlist_key`), and the track card lists both
  (`playlists`, by the player's ids; `source_playlists`).

### Building playlists from a source (`playlists/build.py`, `mirrors.py`, `source_remote.py`)

docs/model.md *Playlist namespace* and *Mirror* are the spec; docs/design/model-notes.md *Building playlists
from a source* keeps the finer points and the reasons (#95).

- **A source remote is per service** (`SourcePlaylistRemote(s, service)`, `SERVICE_PROVIDERS`: `apple`
  = `apple_xml` then `apple_ms`; `spotify`): one `SourcePlaylistView` per name key, its `track_ids` the
  members of the **newest** row of the name alone (latest `date_modified` across providers, undated last,
  a tie to the provider order, then the row `current_copies` gives first; #43), each as its canon (None
  before `land`).
- **One build**: `landed_tracks(view)` (a `BuildError` while an entry is None; each canon once), then either
  `plan_new` + `make` (a name the player has, or no song at all, is a `BuildError`; every check of a call runs
  before its first write) or `rewrite` (a mirror's own playlist, sent only when its songs differ). Tracks
  the player has no song for go to `Built.no_song`. `copy.keep` sets airdrome's copy to exactly the songs sent, so the
  next `refresh` changes nothing. A release playlist is `plan_new` + `make`
  on the release's canons. `build.refuse_name` (empty or taken) and `build.create_kept` (player write +
  copy, no commit) are shared with the AI edits (`edits.create` / `rename`).
- **A mirror is found by `player_id` only.** `adapter.get(player_id)` returning None ends it (the row is
  deleted); an error of the player raises and ends nothing. `_run` locks the row `FOR UPDATE` until its
  commit, since the server's schedule and a `sync` are two processes. A `BuildError` makes the run `STUCK` with
  the reason and the others go on; a `SubsonicError` stops them.
- `PREFIX` (`🛬 `) names a new mirror; a rename in the player is kept.
- **A `SourcePlaylist` row is one export's copy** (#94): `(provider, source_id)` names the playlist and is
  not unique. Every importer stores through `cloud.sources.store_copy`: a copy of the same date, name,
  description and members is found again (only `imported_at` moves), anything else is a new row; a stored
  copy's members are never touched. **Every reader goes through `current_copies`** (latest date, undated
  last, then latest `imported_at`), so older copies reach no build and no name. The import summary counts
  new copies and those not current. The date is `SourcePlaylist.date_modified`: Spotify's `lastModifiedDate`, Media
  Services' per-playlist `Playlist Items Modified Date`, and for the iTunes XML (no playlist dates) the
  plist's `Date` header (`export_date`). An XML item's `Track ID` is renumbered between exports, so
  `do_import_playlists` resolves it through the same export's `Tracks` to the persistent id, and the
  stored `SourceTrack` by that `source_id` (#31, #42).
- **Limits:** a mirror reads only the newest Apple row of a name, so a track only the other Apple export
  lists is not in it. A playlist built once never gets a track whose file arrives later.

### Migrations

**The database is durable** (#84, the owner's call 2026-12-20): it is migrated, never recreated.
The revisions are one line: the squashed `2026_12_01_initial_schema` (which also runs `CREATE
EXTENSION pg_trgm`), then one revision per schema change. On a model change: edit models →
`uv run alembic revision --autogenerate -m "..."` against a database at head → review it → add its
sha256 to `SHIPPED` in `tests/test_migrations.py`. **Never edit a shipped revision** — a database that
applied it never sees the edit (#88 put `aliasbind` into the initial revision in place; the live DB,
stamped at it, had no such table until #84 moved it into `2026_12_21_alias_bind`). `test_migrations.py`
holds the rules: head on an empty DB equals the models (`compare_metadata`), downgrade-to-base and back
works, one head, every file matches its pin. The rest of the suite still builds its schema with
`create_all`. Schema is auto-applied at CLI startup (`upgrade_to_head`); `alembic/env.py` keeps a url it
is given, so `migrations.build_config(url)` / `upgrade_to_head(url)` migrate another database
(the tests' scratch DB, the restore check's).

**Only evidence and decisions must survive a migration** (docs/model.md): a migration may drop and
recreate a projection table (groups, bindings, canons, mains, plays) and leave `land` / `dedup` to
refill it, but must carry evidence (sources, aliases, scrobbles, files and `TrackFile.library_path`)
and every decision table.

**Backup** (`airdrome/backup.py`, `scripts/backup/dump-db.sh`, `scripts/restore_check.py`): a whole-DB
`pg_dump -Fc -Z0` inside the DB container, read back in full before it replaces the last one (`--list`
alone passes a truncated dump), staged for the box's file backup; the restore check restores a dump into
`<db>_restore_check`, migrates it, and compares its decisions export (and every table's `count(*)`) with
the live DB's, or the decisions with a file (`--decisions FILE`). Snapshot `fda7ff4c` (2026-12-22)
passed it, which retired the decisions file (#84). An unknown stamp (`RECREATE_HINT`) now means a newer
airdrome migrated the DB, or it predates the squash — only the latter is recreated (README *Recreating
the database*).

**Scratch DB in a workspace:** `docker compose up` collides on 5437 with the main checkout's
`airdrome-db-1` (airdrome-35); create a database on it instead (`docker exec airdrome-db-1 psql -U
postgres -c 'create database airdrome<N>'`) and point the workspace `.env`'s `DB_DSN` at it.

## Configuration (`conf.py`)

A pydantic-settings `Settings` loads from `.env` at the project root; the `settings`
singleton is imported wherever config is needed.

| Variable | Default | Purpose |
|---|---|---|
| `DB_DSN` | — | PostgreSQL DSN (required) |
| `DB_ECHO` | `False` | SQLAlchemy query logging |
| `LIBRARY_DIR` | — | Root for organized files (required; empty on first run) |
| `DECISIONS_FILEPATH` | `LIBRARY_DIR/.airdrome/decisions.json` | Where the retired decisions file sits; `dedup-import` takes its path as an argument, and refuses this one in the old group format (`settings.decisions_file`; `DUPLICATES_FILEPATH` still accepted) |
| `MUSICBRAINZ_CACHE_DIR` | `LIBRARY_DIR/.airdrome/musicbrainz` | MusicBrainz answer cache of the `gaps` commands (`settings.musicbrainz_cache`) |
| `PICARD_BIN` | `picard` | The Picard 3 executable `tag stage` sends `-e LOAD` to |
| `SEARCH_DIRS` | `[]` | Music folders `search_music` walks besides `LIBRARY_DIR` (JSON list; `settings.search_roots`) |
| `NAVIDROME_DB_DSN` | `None` | Path to Navidrome's SQLite DB, for `navi push` |
| `NAVIDROME_USER` | `None` | Navidrome user that owns synced play counts/ratings |
| `NAVIDROME_PORT` | `4533` | Port `navi push` probes to confirm the server is stopped |
| `NAVIDROME_URL` | `None` | Navidrome's base URL, for everything about playlists |
| `NAVIDROME_PASSWORD` | `None` | `NAVIDROME_USER`'s password, a `SecretStr`, for playlists (never print it) |
| `NAVIDROME_MUSIC_ROOT` | `/music` | Where Navidrome sees `Library/` (stripped from its real paths), for playlists |
| `MIRROR_PERIOD_HOURS` | `None` | How often `airdrome mcp` rebuilds the mirrors, in hours; unset disables it |
| `ACOUSTID_CLIENT_KEY` | `None` | AcoustID *application* key for `maint acoustid` (never print it) |
| `LISTENBRAINZ_USER` | `None` | ListenBrainz user the live pull reads; unset disables it |
| `LISTENBRAINZ_USER_TOKEN` | `None` | That user's token, a `SecretStr` (never print it) |
| `AIRDROME_MCP_TOKEN` | `None` | Secret path segment of the MCP server URL; `airdrome mcp` refuses without it (never print or log it) |
| `AIRDROME_MCP_PORT` | `8765` | Localhost port `airdrome mcp` listens on |

`/data/`, `/navi/`, `/dist/`, `.env` are gitignored. Treat `data/` as local runtime state the
user backs up separately — don't optimize its serialization for "cleaner git diffs"; only
round-trip correctness matters.

## Workflow

- `docs/model.md` is the domain model: the terms, their states and the rules with the test that holds each. Read it before a change.
- **Model first.** A change that adds a concept or changes what a concept means or a rule in
  [docs/model.md](docs/model.md) edits that file first (same commit or the one before), then the code.
  A new rule names the test that holds it, or says `Held by: nothing`; a rule the owner decided carries
  their login and the date. Keep the model short: the why goes to docs/design/model-notes.md.
- Solo project, no PRs. Work directly on `main` by default. Branch from `main` only when the
  task is serious/risky or there is already a lot of uncommitted work in progress; when done and
  confirmed, **squash-merge** the branch back into `main` and delete it.
- **Check the current branch before committing** (`git branch --show-current` / `git status`) —
  don't assume the branch from earlier in the session; a merge between turns can land you back on
  `main` unexpectedly.
- Always `git push` after committing/merging to `main`; **never force-push**.
- Cover changes with meaningful tests; lean on pytest fixtures heavily.
- Give every function and method a one-line docstring.
- Comment non-obvious code, explaining the decision — the more complicated, the more explicit.
- Call out places that can be simplified as you go.

## Conventions

- Line length 110 (Ruff), target `py314`, rules `E,F,I,W,UP,B,SIM,C4,PIE,RUF,ANN`.
- Imports: first-party `airdrome` group separated; `factories` known-local; two blank lines
  after the imports block.
- All datetimes are timezone-aware UTC.
- Use `get_or_create()` for idempotency; re-running commands is safe.
- `typer.Argument`/`typer.Option` sentinels as defaults are intended (exempt from B008);
  optional no-op ingest/sync hooks are exempt from B027.
- Ruff's select list also carries **`ANN`** (annotation presence) — gortex's native Python
  resolver keys off declared types, so a missing param/return annotation is a lost graph edge,
  not just style. `ANN` is ignored wholesale for `tests/*`, `alembic/versions/*.py` and
  `alembic/env.py`; `ANN401` (bare `Any`) is scoped to `models.py` and `cloud/sources.py`, the
  two genuinely dynamic boundaries — anywhere else a bare `Any` is an error.
  <!-- src: airdrome e0daf7a | 2026-09-12 -->
- Type checking is **`ty`** (`uvx ty check`), configured in `pyproject.toml`.
  `[tool.ty.environment]` pins it to `.venv` / 3.14 — without that every first-party and
  third-party import degrades to unresolved and the diagnostics are noise — and
  `[tool.ty.src]` covers `airdrome`, `tests`, `alembic`. It is in neither pre-commit nor the
  pytest gate, so run it by hand; it carries a standing nonzero diagnostic count (mostly
  pre-existing `| None` narrowing gaps), which is a baseline to compare against rather than a
  clean bar to hold.
  <!-- src: airdrome e0daf7a | 2026-09-12 -->

## Dedup tuning notes

- Recommended `dedup` sets (precise yet mass): `-s "artist,duration" -s
  "artist,year" -s "album_artist,duration"` — reaches ~98% of the reckless `artist`-only
  ceiling while gating every merge on a matching duration OR year, so edits/remixes/live cuts
  don't collapse. A fourth set, `-s "artist,album"`, is gated by the album instead: it is what
  joins a source row with no album artist, duration or year (a Spotify saved track, an Apple row
  without album artist) to its song's file track as a twin (#33; docs/model.md *Group*). Measured
  on a live-DB copy (2026-11-29): 287 / 743 liked songs reach a file, and 0 new joins between two
  groups that both have files. These four are codified as `RECOMMENDED_SETS`
  (`normalize/dedup/grouping.py`) and are the no-`--set` CLI default. Nothing joins such a row at
  `land` (#32's land-stage join was reverted for this one rule).
- **One file group** (#38, `auto._one_file_joins`, after the sets, whatever `--set` is): `plan_dedup`
  merges every other grouping (manual included), then a group with no file and no known length joins the group of the same
  `(title_norm, artist_norm)` when exactly one group with a file has that key, as an extra automatic raw
  group (`onefile#N`, linked `DEDUP_FLAGS`; a manual `different` still vetoes it in the second merge).
  Two or more file groups is `ambiguous` (counted in the `dedup` summary). It brings back the saved
  tracks on a compilation or single that #35's blank-gate rule cut off from the album's file.
- Bare `-s "artist"` is dangerous (no discriminator). "All fields" only finds exact-dup files.
- `compute_auto_dedup_groups` skips a track when *all* selected non-title key fields are blank, and
  in a set gated by one field, a track whose gate is blank (unknown, not shared; #33, #35): the
  duration in a set comparing it but not the year, the year (0 too) in one comparing it but not the
  duration, the album in one comparing neither. The all-fields set compares both, so it still matches
  blanks as equal (exact duplicates).
- A playlist's copy holds canons, and a canon may own no file (its twin holds the main):
  `SubsonicAdapter.from_canonical_track` reads the main file of the whole group.
- `loved` is deliberately out of canon ordering — a group's loved status is derived from the
  whole group, so it must not decide which member is canon. The merge re-query must use the
  same `canon_order(strategy)` or single vs. merged groups disagree on `group[0]`.

## Roadmap

[ROADMAP.md](ROADMAP.md) tracks forward-looking work (the MCP server's next tool sets, playlist
management, a Telegram management bot, the filesystem ⇄ Airdrome reconcile pipeline). Read it at the
start of any non-trivial task.

**When a new idea surfaces** in a dialog — a feature, a "we should eventually…", or a design
we settle on but won't build now — **ask the user whether to add it to ROADMAP.md**, and
record it there if they agree. When an item ships, move its current-state into this file (and
mark its `docs/design/` write-up built), then remove it from the roadmap.
