# Model notes: the why behind the domain model

**Not the law.** [docs/model.md](../model.md) is the domain model: the terms and the rules, each with the
test that holds it. This file is the long-form model it replaced (2026-12-18, #72), kept for what the
short form has no room for: the owner's reasons, examples, figures from live runs and the finer points of
a rule. Where the two disagree, `docs/model.md` wins; a change of behaviour edits `docs/model.md`, and this
file only when its reasoning changes too.

- **The dumbest rule that works wins.** Prefer a rule the owner can hold as one fact ("playlists are
  matched by name") over a flexible one that needs a set of invariants to predict. Less flexibility is
  an accepted price (owner, 2026-11-28).

## The big picture

Airdrome takes a person's music history out of streaming services (Apple Music, Spotify, Last.fm,
ListenBrainz) and their audio files, and builds **one library** from it: which songs they have, which
files hold them, how often and when they played them, and their playlists. It then pushes that library
into a self-hosted player (Navidrome) and keeps playlists in step with it.

Three layers, bottom up:

1. **Raw evidence** — what the exports and the disk say, kept as imported: source tracks, source
   playlists, files, aliases, scrobbles. Never edited by hand.
2. **The library** — what airdrome concludes: tracks, their groups, plays, playlists.
3. **The owner's decisions** — what the owner said by hand: same / different, canon, wanted /
   skip, reject an alias. They outrank everything airdrome concludes on its own.

The database is disposable (recreated on schema change). Raw evidence is re-imported; the library is
rebuilt; **only the owner's decisions cannot be rebuilt**, so they must survive a recreate. Disposable
is a property of the development phase, not a goal (owner, 2026-12-15): once airdrome is in real use the
database should rarely if ever be rebuilt, and a lost one should be restorable from what airdrome already
keeps on disk (the sources, the library, the decisions file).

## Raw evidence

### Source
`Source` (enum). Where a piece of evidence came from: `apple_xml`, `apple_ms`, `spotify`, `lastfm`,
`listenbrainz`, `navidrome`. Apple is one *service* but two *export providers*; the provider is the
identity, the service is derived.

### Source track
`SourceTrack`. A track as one service's library export lists it (Apple, Spotify). Raw, one row per service id.
- The service id must be stable across exports. The iTunes XML's is the track's *Persistent ID*: its
  `Track ID` is renumbered between exports. A track with no persistent id is skipped.
- An iTunes XML re-import updates the row of the same id from the export, unless the stored row comes
  from a newer export (the plist's `Date` header; an undated side updates), the same rule as a source
  playlist's members. (The other importers keep a stored row as it is; Spotify only moves its date
  added earlier.)

### Source playlist
`SourcePlaylist`, `SourcePlaylistTrack`. A playlist as a service export lists it. Read-only: airdrome
reads it and never writes back.
- **Each row is one export's copy, kept whole** (owner, 2026-12-20, #94). Copies are matched by what they say,
  not by the export's file: importing the same export again finds its copies, an import first made without
  tracks (`--no-tracks`) is completed by a further copy, and a Media Services or Spotify playlist nobody
  changed between two exports is stored once. An iTunes XML copy is dated by its export, so every XML export
  adds one copy of each playlist.
- **Dates cannot order every copy**: Spotify's Liked Songs has none and other Spotify dates are days. The last
  import decides there (`imported_at`), so importing an old undated export after a newer one makes the old one
  current until the newer is imported again, as before #94.
- Rejected: a key hashed from the export's content. It has nowhere to say that Liked Songs went back to an
  earlier state (A, B, A).

### File
`TrackFile`. An audio file on disk, with the tags, ids, checksum and fingerprint read from it.
- Its MusicBrainz ids come from the tags Picard writes: the **recording** (the performance), the
  **release** it was tagged from (one edition of an album, single or compilation), that release's
  **release group** (every edition of it) and the album artists. A file without them is simply not
  part of the gaps (*Gaps*).
- A file is **bound** to at most one track, and records how (`BindMethod`) and how sure.
- A file has its own place in the organized library (`library_path`), stored in the database: one
  place per file, never shared. When two tracks would get the same path, one gets a number in the
  file name (`Title 2.mp3`, the next free one), as copies already do: within one run, the track with
  the lower id (the canon's id for a group) keeps the plain path; a path already placed is never taken
  away, so a newcomer takes the number whatever its id.
- **The owner tags the source file, never the library copy** (owner, 2026-11-30). Tagging is manual
  work, and the library is rebuilt from the sources, so an edit to a copy would be lost. The owner tags
  with MusicBrainz Picard; airdrome writes no tags into a source or a library copy. **The one exception
  is the tagging workspace** (owner, 2026-12-15, #66, amending 2026-11-30): airdrome writes two hint ids
  (release and release track) into its own workspace copies, Picard writes the real tags there on the
  owner's Save, and adopt then puts those saved bytes over the source (*Tagging workspace*). A file moved
  into the library (`organize --move`) has no source left: its library copy is the one to tag (by hand;
  the workspace skips it).
- **A re-tagged source is picked up by `maint enrich`** (#52): it reads the source, and when its bytes
  changed it re-reads tags and ids, re-fingerprints, and copies the source over the library copy, so
  Navidrome gets the new tags. The file stays the same file: same track, same main flag, same unsure
  flag (a re-tag never rebinds; a new recording id regroups only through `dedup`).
- **The owner's decisions follow a re-tagged file.** Version labels, main file choices and file-pair
  decisions name a
  file by its content hash, which a re-tag changes. When the audio is unchanged (fingerprints match),
  they move to the new hash; a copy stays on the old hash while another file still has those bytes.
  New audio under the same path is a different file to them: the decisions stay on the old hash.

### Alias
`TrackAlias`. A song as a *listening* service names it — one per unique title + artist + album (the
same name from two services is one alias). Scrobble services only know names, not files, so an alias is
how a play finds its track.
- An alias is **matched** to at most one track, and records how and how sure.
- States: unmatched → matched; or **rejected** (the owner said "this is not in my library", never
  matched again).

### Scrobble
`TrackAliasScrobble`. One play event of an alias, at a moment, from one service.
- **One scrobble per moment** (to the second): a single listener plays one thing at a time, so a second
  listen at a stored moment is the same listen, whatever its service, and is not stored again.

### Where plays come from
(owner, 2026-11-29)
- **History is closed exports**: the ListenBrainz export (Last.fm history included) and the Apple
  Media Services export. Apple Music is no longer used; its export is final. Apple and ListenBrainz
  plays barely overlap, so both stay and add up.
- **ListenBrainz is the one live source of new plays.** Spotify scrobbles into it, and so does
  Navidrome. A pull fetches the listens after the latest stored ListenBrainz scrobble (and a few days
  before it, since a listen can reach ListenBrainz after newer ones did), stores the new ones, and
  matches and copies only them.
- **A listen Navidrome made is a Navidrome scrobble** (its `submission_client` is `navidrome`), even
  though it arrived through ListenBrainz.

### Importing a folder
(owner, 2026-11-28)
- **Every folder is just a folder of music**, imported by one rule: an iTunes / Apple Music library,
  a burned DVD, a download — the same. There is no special first import.
- **Each copy is compared with the library, with one of three outcomes:**
  - **surely the same** — identical bytes; or the audio fingerprint matches, durations differ by
    ≤ 2 s, and no evidence says otherwise (different recording ids, a different explicit flag). The
    copy is skipped, or replaces a worse one. Only a surely-same copy may replace a file.
  - **surely different** — nothing matches: imported as a new track.
  - **unsure** — only the tags match, or the audio matches but the length does not (a cut, radio or
    extended version), or only a recording id matches with no audio to confirm it. A copy with
    different tags becomes its own track; a copy with the same tags becomes a second file of the same
    track, flagged unsure, never main until the owner decides. The pair goes to the owner's review
    list; his "same" / "different" settles it. Nothing is skipped on a guess.
- Matching tags alone never make a copy "the same".
- **Import only records the files; `land` binds them** to tracks, with every other piece of evidence
  (an export's paths among them) in view. A copy skipped at import still dates its recording.
- **A path in a service export (Apple's XML) matching a file is evidence of identity**, like tags or a
  fingerprint — it links the export's entry (plays, rating, date added) to its file. It is not a rule
  of folder import.
- **A track's date added is the earliest evidence of it:** a source's date added, a file's dates
  (modified or created, whichever is earlier), its first play. A group takes its members' earliest.
  Any of these dated in the future or before 1990 is ignored (a Mac-epoch 1904 date in an export, a
  1970 scrobble). New evidence only moves a date earlier, never later: a copy skipped at import is
  evidence too, and it is stored nowhere else.

## The library

### Track
`Track`. One song as airdrome knows it, named by its **natural key**: title, artist, album, album
artist and **version**.
- The natural key names at most one track, and a track is **never re-keyed or merged**: decisions
  name tracks by this key, so it must stay stable.
- **Version** is empty by default. Files with the same tags are one track until the owner names a
  version: when he says "different" about two such files, he gives one a label ("clean", "acoustic"),
  and that file becomes its own track. One fact: same tags are one track until you name the version
  (owner, 2026-11-28). The label is an owner decision, kept by the file's content hash.
- A track may have files, aliases, plays and playlist entries.

### Recording
No class — a property of tracks. The same performance released several times (album, single,
compilation) is one recording under several tracks. `dedup` groups two tracks as one recording on any
of this evidence (design and calibration: docs/design/identity-ladder.md):
- **a shared recording id** (MusicBrainz, from the tags or AcoustID);
- **a close audio fingerprint**, the lengths within 2 s;
- **the same title, artist and length** (length rounded to 5 s);
- **the same title, artist and year**;
- **the same title, album artist and length**;
- **the same title, artist and album**, whatever the album artist (owner, 2026-11-29). This is how a
  source that does not know the album artist, length or year (a Spotify saved track; an Apple row
  without album artist) reaches the file of its song: its track keeps its own key and becomes a twin
  in the file's group, so the order of imports and `land`s does not matter;
- **the same title and artist as exactly one group with a file**, for a group with no file whose tracks
  know no length, whatever the albums (owner, 2026-11-29): a saved track on a compilation reaches the
  album's file. Two or more such file groups (an acoustic, live or remix version with its own file) leave
  it alone; so does a known length, which already failed to match the file's;
- **the owner's "same"**.

Tags are compared normalized (case and accents ignored). A track whose compared fields are all blank
is not grouped by them. **A field nobody knows matches nothing** (owner, 2026-11-29): a track with no
length is never grouped by title, artist (or album artist) and length, one with no year (or year 0) by
title, artist and year, one with no album by title, artist and album. Exact duplicates still match on
all fields at once, blanks included.
- A group has at most one recording id; nothing links across two ids — except the owner's "same".
- **Matching tags group tracks; they never make two files the same.** Two *files* are surely the same
  only by identical bytes or a fingerprint (*Importing a folder*); tags alone leave them unsure. The
  tag evidence above only puts two *tracks* in one group, where each keeps its own files.

### Group, canon and twins
`TrackGroup` (read model), `Track.canon_id`. Tracks of one recording form a **group**. One of them is
the **canon** — the version the library shows; the others are its **twins**.
- One hop only: a canon is never itself a twin.
- **A year of 0 is no year** (#39): a tag without a date says nothing about the release. `dedup -c year`
  (oldest release first) sorts it with the tracks that have no year, after every dated one, and a year
  read as 0 from a file or a source is stored as no year.
- The **core** of a group is the canon plus the twins airdrome joined on its own; twins joined only by
  the owner's "same" are **folded** (`canon_folded`).

### Main file
`TrackFile.is_main`. The one file per group the player gets.
- Exactly one main file per group that has any file.
- It comes from the core (best copy there); a folded-in file becomes main only if the core has none.
- An **unsure** file (see *Importing a folder*) is main only when the group has no other file.
- **The owner's choice outranks all of it** (#58, *Main file choice*): a file the owner chose plays,
  while it is in the group, whatever its rank, its unsure flag or whether it is in the core. It is how
  a lower-ranked file (the long album version) plays over a better-ranked one (a shorter edit).
- **The main file lives under `Library/`** (#55). The player mounts only `Library/`; `Copies/` holds the
  group's other files, which it never sees. A main found in `Copies/` (after a rebuild carried old
  paths over, or after `dedup` moved the main flag onto a placed copy) is moved by `organize` to a
  free `Library/` path; when another file of its group holds the group's `Library/` path, the two
  swap: the main takes that path (with its own extension), the other file goes to `Copies/`. A copy
  never keeps the main out of `Library/`.
- **Only the main lives under `Library/`** (owner, 2026-12-01, #58): the player shows one file per
  recording. A copy in `Library/` beside its main (two tracks placed apart, then joined by `dedup`; or
  a main the owner moved by choice) is moved by `organize` to a free `Copies/` path. The player sees a
  remove there, and the copy's plays and rating count on the main. An album or compilation that loses
  a track this way is made whole later as a playlist (#56).
- **"Best" is ordered: explicit before clean, then quality** (owner, 2026-11-28). A censored (bleeped)
  copy never beats the original, whatever its bitrate; it stays as a copy. Quality: lossless beats any
  lossy; among lossy, bitrate.
- **Three advisory tiers: explicit, then unmarked, then clean** (owner, 2026-11-28). A file with no
  explicit/clean marking ranks between the two: keeping the original outranks quality, and a quality
  loss this causes is fixed later by the better-copy search. One order ranks files everywhere a best
  copy is picked (the main, an import "upgrade").
- **The advisory tier ranks files within the core only** (owner, 2026-11-28). When the owner joins two
  tracks by "same", the owner picks which is the canon, and the canon's file plays;
  airdrome adds no rule across the core boundary.
- **An import is an upgrade only at the same advisory.** A copy whose explicit/clean marking differs
  from the group's best file is not surely the same recording, so it never counts as an upgrade of it.
- **Explicit vs clean is told by** the tags (an explicit/clean flag, different recording ids, "(Clean)"
  in the title) and by comparing audio: fingerprints that match almost everywhere but differ in a few
  short spots are a censored pair, which is *unsure* — it goes to the owner, never merged silently.
  (The audio comparison is not built: it is a ROADMAP item, to be measured on a real pair first.)

### Gaps
(owner, 2026-12-01, #56) What is missing from the library, read against MusicBrainz, at two levels.
No class: computed on every call from the files' MusicBrainz ids and MusicBrainz's own data.
- **A recording is had when some group has a file of it**: a file with that recording id, on any
  release, in any group. A tracklist entry whose recording the library has on another release is
  **not** a gap. Matching titles never count as had: only the recording id does.
- **A merged recording id is the same recording.** MusicBrainz merges duplicate recordings, and the
  old id then leads to the new one; a file tagged before the merge carries the old id while the
  tracklist carries the new. So for an entry nothing has, the files of the same title are looked up
  (their id followed to where MusicBrainz leads it); one whose id leads to the entry's has it. The
  title only picks whom to ask — the identity is still the recording id.
- **Release gaps.** For a release the library holds (a file tagged from it), or one the owner names, every
  tracklist entry is *here* (a file tagged from this release), *by group* (had, from another release) or
  *missing*. A release with nothing missing is **complete**, or **complete by group** when some entries
  are had only elsewhere — the expected partial (a re-issue whose album part is owned as the original
  album, a compilation of owned songs); both are quiet unless asked for.
- **A release with gaps where only one track is owned is quiet unless asked for** (owner, 2026-12-01,
  #63). It is almost always a song that came in from a playlist, not an album the owner collects: in
  the first live run 599 of 836 releases with gaps were such. The listing says how many it left out,
  so none disappears silently. It applies to the owned releases, of one artist too (that list is the
  same kind, only narrower); a release named outright is always listed whole, and one the owner gave a
  verdict to (the release, its release group or a missing track of it) is not hidden — the verdict is
  their own call on it.
- **Artist gaps.** The artist's release groups with no file at all. The **discography** is the release
  groups of primary type Album or EP with no secondary type, or with Remix only (*Reanimation*, Album +
  Remix, counts). Every other kind (Single, Live, Compilation, Soundtrack, Demo, Mixtape, DJ-mix,
  Interview, Spokenword, Audiobook, Other, Broadcast) is shown only when asked for by type.
- **A release group credited to several artists is in each one's discography** (*Collision Course*, by
  Jay-Z and Linkin Park, is Linkin Park's).
- **A skipped release group hides its singles**: a single whose recordings are all on one skipped
  release group is not shown either.
- **MusicBrainz is asked only from the command line**, at most once a second, and each answer is kept
  on disk, so a rerun asks nothing again (an artist's list of release groups is re-asked after a week,
  since new releases appear). The AI tools read only what is kept and say which releases they could not
  read yet.

### Release as a playlist
(owner, 2026-12-01, #56) A file sits on one album in the player, so a release whose tracks live on other
releases (a game or film soundtrack, a compilation) is made whole as a **playlist**, by the owner's pick:
- In tracklist order, each entry is its recording's group (the canon), so the player plays the group's
  main file — whatever release holds it, and possibly another version of the recording that the owner
  chose to play (#58: *Double Edge* on the *Need for Speed Most Wanted* soundtrack is a shorter edit of
  the album track, and the album version plays). Missing entries are left out and reported.
- The playlist is named by the release's title (or a name the owner gives) and is built once (#95): it is
  the owner's from then on. Until then a rerun set it to the release's current entries, which also undid
  every edit the owner had made; for tracks acquired since, delete it and build it again.
- Not for a best-of (not wanted at all) or a mixed re-issue (its release gaps say it is complete by
  group).

### Tagging workspace
(owner, 2026-12-15, #66) Tagging one artist at a time with airdrome doing the legwork: it proposes the
edition and track of each of the artist's files, fixes wrong cuts, hands the files to Picard already
placed, and puts the owner's saves back over the sources. No class: the workspace is a folder per
artist, `LIBRARY_DIR/.airdrome/tagging/<artist>/`, with `work/` (the copies Picard edits), `replaced/`
(originals set aside) and `manifest.json`, **its only state** — each copy's source path, the source's
checksum when it was copied, and the copy as staged. Nothing is in the database, so a rebuilt database
loses nothing.
- **The artist's files** are the files whose artist or album artist names the artist (whole words), or
  whose album artist ids carry the artist's id, wherever they sit on disk. A file whose source is gone
  is not tagged here.
- **A plan proposes an edition and a track for each file.** The editions are every release of the
  artist's release groups (album, EP and single by default, plus the groups the files are already
  tagged from); bootlegs and pseudo-releases are never proposed. The edition that explains most files —
  same title (or recording id) and a length within 3 s — is taken, then the next for the files left,
  and so on. So a bonus track takes the whole album to the expanded edition that has it, and the
  artist's tracks in other folders land on the same edition. Two files of one song both go onto its
  track (*Main file* picks which plays); the tool merges and deletes nothing.
- **An edition the owner already tagged is kept unless another clearly fits better** (owner, 2026-12-16,
  #69). Who tagged a file, and how carefully, is not recorded; the fit says it. The files tagged from one
  edition are compared, all together, with every official edition of its release group: how many files
  each explains by length (within 3 s), and the mean length gap of those. Three outcomes:
  - **kept** — no other edition explains more of the files, and none fits clearly closer (the tagged one
    more than 1 s off on average and another at least 0.5 s closer). Shown as tagged, not staged.
  - **to review** — another edition does. The plan shows both side by side; nothing is staged until the
    owner names one of the two.
  - **kept, with files that fit nowhere** — the tagged edition does not explain some files and no other
    edition explains more. The tags stay and those files are listed.

  A track MusicBrainz lists without a length is no evidence against the tagged edition. An edition id
  MusicBrainz merged into another is that other edition. An edition not fetched yet, or gone from
  MusicBrainz, is **not compared**: its files are listed and left alone.
- **Only files with no edition in their tags are proposed one.** Such a file goes with its folder: the
  edition its neighbours are tagged from wins among equals.
- **The original wins a tie** (owner): among editions that explain as many files and fit within 1 s,
  the official one on the files' medium (a CD for a rip, digital media for an AAC purchase) with the
  earliest date. Editions that lost only on that are shown; a tie that survives it is **ambiguous**,
  and the owner picks.
- **An edition listed without track lengths** (#112) explains only the files no known length explains, by
  recording id, or by title when the folder names at least two of its tracks. MusicBrainz has no length for
  many Russian releases: 87 files, five of them whole albums, looked as if the album did not exist. Track
  order was tried as evidence and dropped: two of the five folders are not in track order.
- **A wrong cut** is a run of neighbouring files of one folder, on consecutive tracks, whose length
  differences against the edition add back up to zero (within 1 s): the audio is all there, cut at the
  wrong places. Staging **re-cuts** it losslessly — joined and split again at the edition's lengths by
  stream copy, every new file checked against its length and keeping the tags of the file it replaces.
  A kept album is re-cut only when its own edition shows the wrong cut and at least one file of the run is
  more than 3 s off: an album that fits as it is needs nothing.
  MP3 only, where the method was calibrated; a wrong cut in another container is staged uncut and
  reported. The number of files stays the same; joining
  N files into M stays the owner's hand work.
- **Staging only reads the sources.** The planned files are copied (verified) into `work/`, re-cut where
  needed, given the two hint ids and loaded into the running Picard, which places each file onto its
  track by those ids. A file already staged and not yet adopted is not staged again.
- **Adopt** takes each copy the owner saved in Picard (its bytes changed, it carries a recording and a
  release id) back over its source — only when the source still has the bytes it had when it was
  copied, so a source changed meanwhile is never overwritten. The original is copied into `replaced/`
  and verified before the source changes. A copy is found by its path in `work/`, or by its audio when
  Picard renamed it — never when its audio fits two copies (two duplicates of one track). Then the
  files are re-read (*File*: re-tag pick-up), and the owner's decisions follow each file to its new
  bytes, a re-cut one too: the workspace knows its lineage, so here the decisions move even though the
  audio changed.
- **Clean is the only delete**, and only with proof: a replaced original is deleted when its source
  holds the adopted bytes, airdrome's row of it has their checksum, and its library copy has them too.
  Until then it stays in `replaced/`. The last copy of an audio file is never lost.
- **MusicBrainz is asked only from the command line** (`tag fetch`), as for *Gaps*; the plan and the
  AI tools read the kept answers and name what is not fetched yet.

### Quality target
A library setting: the wanted format and floor, e.g. "MP3 from 256 kbps" or "FLAC" (planned).
- **The target is a floor, not a ceiling.** A file below it is wanted for an upgrade; a file above it
  stays — the library never replaces a better file with a worse one. Making smaller copies (for a
  phone, for space) is an export, not a change to the library.
- **Upgrades are found by a search** (planned, ROADMAP). Which network, Soulseek or torrents or both, is
  not decided: it is to be measured first (#77). A download is just another folder: it goes through the
  same import rule (surely same / unsure) and the same explicit-first order.

### Play
`TrackPlay`. A play of a track at a moment — scrobbles of matched aliases, copied onto their track.
- One play per track per moment.
- In the player, plays and ratings of all members of a group add up on the group's main file.
- **A play Navidrome made is pushed back only if Navidrome lost it.** Navidrome records its own play
  (a `scrobbles` row) and sends the same listen to ListenBrainz at the same second; so a Navidrome play
  is already in the player when the user has a Navidrome scrobble at that second on any file Navidrome
  still finds, and is added to the main file only when there is none (a fresh Navidrome database). Every other play is
  added to the main file unless that file already has it at that second.

### Playlist
`Playlist`, `PlaylistTrack`. Airdrome's copy of one playlist of the player, by the player's id.
- **Why a copy and not a hub** (owner, 2026-12-20; built in #96). Until then airdrome held *the* version of
  every playlist and merged it with the player three ways, against a base per playlist (`PlaylistLink`). The
  owner edits playlists in one place, the player, by hand or through the AI tools; with one editor there is
  nothing to merge. What it was and what went with it: [playlist-reconcile.md](playlist-reconcile.md).
- **What the copy is for.** It is a backup of the player's playlists in the database that is backed up, and
  it answers "which playlists hold this track" without asking the player.
- **A player playlist is its id, not its name** (owner, 2026-12-20; built in #93). From 2026-11-28 to then a
  playlist was its name everywhere: two "Untitled" in Navidrome were folded and one deleted, and a rename
  was a new playlist, the old name re-created. Both went against "airdrome does on its own only what can be
  undone" and "an owner's edit never comes back by itself".
- **Deleting a playlist in Navidrome deletes it in airdrome** (owner, 2026-11-28): every playlist edit
  happens in one place. A mirror's playlist deleted there ends the mirror too (*Building playlists from a
  source*).
- **Except when most of them are gone at once** (#96). A new player database lists none of them, and a refresh
  that believed it would empty the only backup; a mirror run would end every mirror. "Most", not "all": a
  playlist or two is soon made in the new database, by a mirror's first run too. An owner who really deleted
  them says so with `sync navidrome --replace`.
- **A song airdrome does not index is not in the copy**: the copy names tracks. The player keeps it, and the AI
  tools work on the player's own list, so nothing is lost by it.
- **The wanted lists count source playlists** (#96). A track with no file has no song in the player, so its
  copy never lists one; which playlists want a missing song is what the streaming services say.

### Sources and the player
- **Every streaming service is a source, read-only** (owner, 2026-11-28). Spotify, Apple Music and any
  other are the same kind: airdrome reads them, through a live API or an export file (that is only how one is
  connected today), and never writes to them automatically. Putting a playlist into a streaming service is a
  one-off manual command, not a sync.
- **Playlists are edited in the player** and read from there. Only a build and an AI edit write it, both
  through its Subsonic API while it runs. The way through Navidrome's own database, which needed the player
  stopped, went with the merge (#96).

### Building playlists from a source
The owner picks which source playlists go into the player (own or someone else's, liked songs included);
a playlist not picked is ignored. One action, the **build**, puts a source's list into the player in one
whole-list write. Import once, a mirror and a release playlist are that action (owner, 2026-12-20; built in
#95); they differ in when it runs and whose playlist it leaves.

- **Why not a merge.** Until #95 a source was first applied to airdrome's copy, by name, and the sync then
  carried it over. A mirror was pushed past the merge by an exception (`forced`), and *new only* needed a
  memory of every id a source had ever listed (the seen set) so that nothing the owner removed came back.
  A build that ends when it is done has nothing to remember.
- **Why "new only" went.** It was one playlist with two editors, and every rule about it answered "whose
  change wins". What it was for is served by the two that stay: a copy that is the owner's, or a mirror
  beside it to take new tracks from.
- **A name is never taken over.** Import once and a release build are refused when the player has the name.
  That also makes a retry after a lost answer safe: the playlist the player did make is found by its name,
  and the owner decides, instead of a second one appearing.
- **A mirror is known by the player's id alone.** #93 left a hole: a followed playlist renamed and then
  deleted in the player, while another playlist of the owner's had the source's name, made the next sync
  overwrite that one. A mirror stores the id its first run got. A rename changes nothing, and a deletion ends
  the mirror (an owner's edit never comes back by itself). Only the player saying "no such playlist" is a
  deletion; an error or a player that is down is not.
- **The 🛬 in the name** says which playlists are airdrome's to overwrite, and leaves the source's own name
  free for a playlist of the owner's.
- **A build waits for `land`.** Built over a partly landed source, a playlist would lack those tracks, and a
  mirror would drop them from the player until the next `land`.
- **A track the player has no song for is left out, not waited for.** A liked song with no file is the normal
  case (*Wanted verdict*), so waiting would mean never. A mirror takes it on the first run after its file is
  there; a playlist built once does not.
- **Airdrome's copy is exactly what the player got**, so the next sync finds nothing to change.
- **Edits in a mirror live until its next run**: `sync navidrome` alone does not run the mirrors.
- **A service may hold several playlists of one name** (both Apple exports, or two playlists named alike). A
  build reads **only the newest copy** (owner, 2026-11-29, #43), so a track the newest export dropped is
  gone even while an older copy still lists it.
- **One mirror per name.** The same name mirrored from two services would want one playlist name twice.
- **The schedule lives in the AI server**, the one process of airdrome's that is always running, and shares
  its write lock, so a run never overlaps an AI edit. Rejected: a systemd timer, which would put a part of
  the program into every install by hand. Off by default: it writes into the player unasked.
- **A mirror row is locked for its run**: the server and a `sync` are two processes, and two first runs at
  once would each make a playlist.

A track leaving a playlist leaves only the playlist, never the library: its file, plays and wanted
verdict stay.

## The owner's decisions

### Pair decision
`PairDecision`. "These two tracks are the same recording" or "they are different".
- The newest decision on a pair wins; "different" is transitive, "same" joins groups.
- Names tracks by natural key, not by row id, so it outlives a rebuilt database.
- With "same" the owner names the canon (stored as a canon choice with the pair). When the two
  differ in explicit marking and he names none, the explicit one is suggested back to him, never picked
  silently.

### Canon choice
`CanonChoice`. "This track is the canon of its group." Newest wins.

### Wanted verdict
`WantedVerdict`. On a track with no file, or an unmatched alias: "I want it" (`wanted`) or "never ask
again" (`skip`). `skip` beats `wanted`.
- **On a gap** (#56) it names a MusicBrainz id: a missing **recording** (a tracklist entry the library
  has no file of), a **release** or a **release group**. A skipped release or release group leaves the
  gaps, with its entries; a skipped recording leaves every release's gaps. A recording the library has
  is no gap, so a recording verdict never meets a track verdict on the same song.

### File pair decision
`FilePairDecision`. "These two files are the same recording" — the owner's answer to an unsure pair
that he keeps as one track. It clears the unsure flag, so the better file may become main. Named by the
two files' content hashes; newest wins. "Different" about two files of one track is a version label.

### Alias reject
"This name is not a song of my library." The alias is never matched again.

### Version label
`VersionLabel`. "This file is a different version: <label>" — see *Track*. Named by the file's content
hash. The file moves to the track with its tags and that version (made if missing), and the two tracks
are kept apart by a "different" pair decision. Removing the label moves the file back.

### Main file choice
`MainFileChoice`. "This file plays in its group" (owner, 2026-12-01, #58) — see *Main file*. Named by
the file's content hash, so it follows the file's bytes: through a rebuilt database and a re-tag, as a
version label does.
- **One choice per group.** Choosing a file drops the choices on the other files of its group;
  clearing drops every choice in the group, and the best copy plays again.
- **A choice counts only inside the group the file is in.** A chosen file gone from the library is
  ignored; a chosen file that leaves its group (a version label, a "different") plays in its new group,
  and the old one falls back to its best copy. When two groups that each had a choice are joined, the
  newest choice wins.
- **It settles the group's review pair.** A review row with the chosen file on either side leaves the
  review list: the owner said which file plays, which answers "should this copy replace that one".
  Choosing stores no "same" about the two files (an edit is not the same recording), so an unsure copy
  beside the choice keeps its flag; it only never plays.

### Mirror
`PlaylistMirror`. "Keep this source playlist in my player" — see *Building playlists from a source*. Named by
service and playlist name, one per pair. The player's id of its playlist sits beside it; it is no decision,
but nothing else finds the playlist again.

### Removal and the quarantine (#126, 2026-12-22)
`Removal`. "Take this out of my library."
- **Where the files wait: `LIBRARY_DIR/.airdrome/quarantine/`.** The same filesystem as the library, so a move is
  one rename that either happened or did not; a copy between disks can stop half way. The player scans
  `Library/` only and `search_music` skips dot directories, so nobody finds the files there. The path inside is
  the old library path, so the target is known without a record of the move: that is what lets a cut pass be
  finished, and an undo restore the exact path (the player then finds its playlists' entries again).
- **A source folder's file is left alone, and import knows it.** The sources are the owner's own tree: the
  library is a copy of it. Moving or marking files there would change what the owner tags and backs up. Instead the file's
  row stays bound to its removed track, purged or not. The next import meets the same path, the same bytes, the
  same audio or the same tags, matches the removed group and reports `removed`. Turned down: a list of removed
  hashes (a re-tagged or re-encoded copy walks past it) and deleting the row (the next import calls it `new`).
- **A tags-only match is skipped too,** where a live group would take it as `unsure`: the owner said no to the
  song, and an import that quietly brings one back is worse than one that names it in its report. `trash undo` is the way in.
- **`TrackFile.removed` is computed, the `Removal` rows are the decision.** One row per track of the group, so a
  later "different" leaves no member on offer.
- **The order of a pass:** record and commit, clear the inbox, move the files. Clearing first would lose the mark
  in a crash; moving first could leave an entry the player hides because its file is gone, which returns with
  an undo and removes the song again.
- **Clearing is by position, after a fresh read, at once.** The held whole-list write every other edit uses would
  drop a song the owner added since the read. What is left: the owner reordering the inbox in the same
  instant between that read and the write.
- **Other playlists keep their entry.** After its scan the player hides it, and shows it again after an undo — unless
  that playlist was edited in between: an edit sends the whole list as the player shows it, without the hidden song.
- **Purge is a command and never an AI tool,** and needs a yes: with `organize --move` the quarantined file is the only copy.
- **An undo with neither copy nor source drops the file's row,** or `organize` would stop on it. A source disk that is
  not mounted looks the same; not guarded, since a deleted album folder does too, and an import of that disk
  makes the row again. It matters only after a purge: an undo from the quarantine needs no source.
- **A file with no recording id says nothing to the gaps:** a release may still list its song as missing, as for
  any untagged file.

### Decisions file
`LIBRARY_DIR/.airdrome/decisions.json` (formerly `duplicates.json`, still read). The copy of every
owner decision outside the database: pairs, file pairs, canon choices, wanted verdicts, alias rejects,
alias binds, version labels, main file choices, playlist follows — and what each source playlist ever listed (its seen set): not a
decision, but it cannot be rebuilt either, and without it a recreate would bring back every track the
owner removed. Written after every commit, read back into an empty database (the follows and the seen
sets each into their own empty table, the other decisions together).
- **Every owner decision names what it is about, never a database row**: a track by its natural key,
  an alias by its title, artist and album, a file by its content hash, a playlist by its name, a
  recording, release or release group by its MusicBrainz id.
  So the file can be read back into an empty database at any time, before or after import.
- A decision that only the database holds is lost on the next recreate.
- A track verdict names the group's canon at the moment it was given; it still applies when that track
  later becomes a twin, since a group's verdict folds over all its members.
- A key with an empty version is written without it (four names, as before versions existed), so a
  library that labels nothing keeps the same file.

### Explicit and clean editions (#110, 2026-12-22)

- **A contradicting track is no candidate at all,** not a lower rank. The ticket asked for "not proposed while
  an agreeing one explains the files as well"; as a rank it would still give marked files to a clean edition
  that explains one file more. A marked file with only the other version on MusicBrainz is left unmatched:
  writing that recording's id into it is the harm.
- **The mark is free text.** A recording's disambiguation, else its release's; "radio edit" is a shorter cut,
  not a censored one; text naming both says nothing. It is read from the answers already kept.
- **Only the folder's own tags settle an unmarked file:** they are the owner's pick. What another folder has
  says nothing about which version this one is.
- Measured on the live library, offline, all artists (1013 of 1157 names planned; 143 MusicBrainz cannot
  resolve, 1 not fetched): 33 Pop Smoke files moved from "deluxe, clean" to "deluxe, explicit", one file
  tagged from a clean edition became a misfit, and 46 editions (158 files) became explicit-or-clean for the
  owner to pick. Coldplay's plan did not change.
