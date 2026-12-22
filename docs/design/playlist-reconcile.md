# Playlist reconcile: the hub and its merge (retired)

**Status:** built 2026-06-08, retired 2026-12-22 (#82, step 6 is #96). What holds now is docs/model.md
*Playlist* and *Playlist namespace*, the reasons in [model-notes.md](model-notes.md) *Playlist*. This file says
what was there and why it went, so that it is not built again by accident. The full old text is in git, before
#96.

## What it was

Airdrome was the source of truth for playlists, a hub, and every service or player that had a copy was a
remote. Per (playlist, remote) a `PlaylistLink` kept the track list both sides had at the last sync, the base.
A sync compared the base, airdrome's list and the remote's list, and applied both sides' changes to both: a
three-way merge, like git's. A track one side added and another removed was a conflict, settled for the remote
that edited it last. Names, order, foreign songs and same-name playlists each needed rules of their own.

It answered a real bug: the first version only ever added, so a track the owner removed came back with the next
import.

## Why it went

- **There is one editor.** The merge pays off when a playlist is edited in several places. The owner edits in
  the player; the AI tools (#92) write into the player too; sources feed it by a build (#95). Nothing edited
  airdrome's side any more, so the merge had one input.
- **The bug it answered is gone by construction.** An export changes no playlist by itself: import once ends
  when it is done, and a mirror is the source's list by definition.
- **Its rules decided things for the owner**: folding two playlists of one name, reading a rename as a new
  playlist, picking a conflict's winner.

## What went with it

- Entries only the hub held: tracks with no file, which the player never had. The merge would have pushed
  them into the player the day a file arrived. Now only a mirror fills in like that; a playlist built once, or
  one of the owner's, gets a late track by hand or through the AI tools. The source playlists still list them.
- Playlists the player never had: made by the old `land` from every source playlist. They are source playlists,
  and `playlists import` builds one.
- The way through Navidrome's SQLite file, for playlists. `navi push` keeps it for plays and ratings, which the
  API cannot take with their dates.

## Turned down

- **Keep the merge for a second player.** A second player is a second namespace with its own playlists
  (docs/model.md *Playlist namespace*); what moves between namespaces is a rule the owner picks, not a merge.
- **Extend the hub and its base to track metadata, ratings and plays.** Parked here since 2026-06; dropped with
  the engine it would have reused.
- **An archive table for the hub-only entries.** They are a dump of a retired state, not something a command
  would read; the dump taken before the migration holds them.
