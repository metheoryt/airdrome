# Playlist reconcile — Airdrome as hub

**Status:** ✅ built 2026-06-08 as `airdrome sync <remote>` / `sync all`. "How it works today"
lives in [CLAUDE.md](../../CLAUDE.md) *Playlist reconcile*; this file is the long-form rationale
and the alternatives we rejected.

> **Revised 2026-12-22 (airdrome-95): a source feeds the player, not the hub.** Import once, a mirror and a
> release playlist are one build that writes the whole list into the player and sets the hub copy and its
> base to the same list; *new only*, the seen set and the forced pair below are gone (docs/model.md
> *Mirror*, the reasons in [model-notes.md](model-notes.md) *Building playlists from a source*).

> **Revised 2026-11-28 (airdrome-20): sources are no longer 3-way remotes.** What follows still
> holds for the player (Navidrome). A source now feeds the hub only through the owner's pick
> (then docs/model.md *Followed playlist*): `playlists import` once, or `follow` in one of
> two modes — *new only* (append what the source playlist never listed before, remembered as a
> per-playlist **seen set** of the source's own track ids, mirrored to `decisions.json`) or *mirror*
> (the hub is exactly the source's list, and the Navidrome pair is forced instead of merged).
> `land` makes no playlist. Why the change: the per-source base below kills resurrection only while
> the base survives — a DB recreate drops `PlaylistLink`, the next `land` re-seeded every playlist
> from the snapshot, and every source playlist came in whether the owner wanted it or not. The seen
> set is a base that survives a recreate, and the pick makes "which playlists" an owner decision.
> The "Git framing" and "resurrection" sections describe the old source path and are kept as history.

## Mission — what is the source of truth?

The trigger for this design was "what is the SoT for playlists?" Neither a source nor a backend
can be it:

- **A source can't be SoT** — you can't write back to an Apple/Spotify export (no API). It can only
  *propose*.
- **A backend can't be SoT** — if Navidrome is SoT, a *second* backend (future Plex) has no authority.

Only **Airdrome-as-hub** lets every peer be a symmetric *remote*, and makes a new destination "just
another remote."

## Git framing (the spine)

- **Airdrome = the repo / working tree** (truth).
- **Sources (Apple, Spotify) = read-only remotes** — Airdrome `fetch`es changes from them; never
  writes back. They only propose.
- **Backends (Navidrome, future Plex) = read-write remotes** — fetch (pull) and push.
- **reconcile = merge**; **conflicts = merge conflicts**, resolved per track by the last remote
  that edited it — the one place the framing stops at `git`'s, which would ask a human.

## The one mechanism — reconcile-with-base, per remote

Before this, there were two disconnected boundaries:

- **Boundary A — source → canonical** (`unify_source_playlists`): a blind **append-only union**,
  no base.
- **Boundary B — canonical ↔ backend** (`playlists/sync.py`): a proper multiset 3-way merge with a
  base (`PlaylistLink.synced_track_ids`).

Unify both under one operation, per `(playlist, remote)`:

```
base   = canonical membership at last reconcile with THIS remote
theirs = remote's current membership, mapped to canonical Track ids
ours   = current canonical
→ multiset 3-way merge (existing _three_way_merge); update base afterward
```

A source export is a *complete* statement of the playlist at export time, so `theirs` is fully known
and `base→theirs` is exactly "what the source changed since last import."

## This kills the re-import resurrection bug

Concrete failure before the fix: push v1 → delete track X in Navidrome → pull (X removed from
canonical) → import a newer source snapshot that still lists X → boundary A's blind union re-adds X
→ next push sends X back to Navidrome. **The downstream deletion was silently undone.**

Giving the *source* a base makes `base→theirs` show "source didn't change X" while `base→ours` shows
"we deleted X" → merge keeps it deleted. **The bug dies from the model, not a patch.**

## Conflict resolution — automatic, per track (revised 2026-09-08)

- Default = auto multiset 3-way, silent for clean merges, with a per-playlist change summary.
- A **hard conflict** = the same playlist got *contradictory* edits from >1 remote since each last
  reconciled (e.g. Apple still lists X, Navidrome deleted X, each vs its own base). This is the
  **order-dependent** case: a track one remote added and another removed. Pure adds from different
  remotes union and never conflict, so conflicts are rare.
- **`sync` never prompts.** A conflicted playlist is settled by `resolve_latest`: fold every remote
  in reconcile order as usual, then override the flagged tracks — and only those — with the
  multiplicity wanted by the **last remote that actually edited each one**. Every non-conflicting
  edit from every remote survives.
- **A remote that did not touch the track abstains.** `verdicts()` skips any remote whose `theirs`
  count for the track equals its own base; otherwise a remote that merely reconciled last would
  overrule the only peer with an opinion.
- Since `sync all` runs sources first then backends, "last editor" means a Navidrome edit beats a
  source export on the same track. Deterministic, and no timestamps are needed to say so.
- Every auto-resolution is printed (playlist, track, winning remote) so the decision is visible.

### Why the interactive resolver was dropped (2026-09-08)

The original design gave hard conflicts a human seat: a per-playlist TUI offering take-a-remote /
keep-ours / auto / abort. It was removed because the two halves of the mechanism are separable and
only one of them is load-bearing. The **per-remote base** is what kills the resurrection bug, and
it is one column. The **resolver** was the elaborate part — and by this design's own reasoning
conflicts are rare, so it was an expensive seat that almost never gets sat in, on a single-user
tool where the fix for a wrong call is to edit the playlist in a peer and re-sync.

What replaced it is narrower than `Strategy.TAKE` ever was: TAKE overwrote the whole playlist with
one remote's membership, so a single conflicted track would have discarded every other remote's
edits in the same run. Per-track verdicts do not.

*Rejected at the same time:* dropping the base and going back to an add-only union, or to a
last-snapshot-wins overwrite. Both re-open the resurrection bug documented above; the base is not
the complexity worth cutting.

## Decisions locked (2026-06-08)

1. ~~Source `source_id` is **stable across snapshots** → the per-remote base keys off the remote's own
   identity; no name-based fallback heuristics.~~ **Superseded 2026-11-28 (airdrome-19):** a playlist is
   its name (`docs/model.md` *Playlist*). The hub key is `name_key` (`strip().casefold()`); a source
   remote shows one virtual playlist per name key, and a writable remote is linked by name when it has
   no link yet. Name is not a fallback heuristic any more — it is the identity. **Superseded again
   2026-12-20 (#93):** in the player the identity is its own id; a name links only when it is unambiguous.
2. **Drop ordering as a semantic, but no gratuitous reshuffle.** The merge is a minimal diff against
   the canonical's current order: removes delete those `PlaylistTrack` rows in place, adds append at
   the end, everything else stays put. Deterministic + idempotent — a no-change reconcile touches
   nothing.
3. **Reconcile is its own command/step, NOT folded into `land`.** `land` stays mechanical (build
   canonical from sources, no playlist reconciliation). Importing a snapshot must never silently
   mutate curated playlists — you opt into reconcile.
4. **apple_xml vs apple_ms are separate remotes** — each gets its own base; the same playlist can
   appear in both Apple exports. One canonical (one name) carries a link per provider, merged
   independently; two same-name playlists inside one provider are one virtual playlist of that remote
   (2026-11-28). *Rejected:* deduping to one "apple" remote.

## Rejected alternatives

- **Source or backend as SoT** — rejected (see Mission): neither can hold authority over a second peer.
- **Replace the 3-way merge with explicit push/pull** (an earlier ROADMAP idea) — rejected. The
  conclusion was the opposite: the merge is the right primitive; the fix was to apply it at *both*
  boundaries and add a human seat. push/pull survive as *directional shortcuts* over the one engine
  (push = favor ours→backend; pull = favor backend→ours), not a separate code path. (The human seat
  itself was later removed — see *Why the interactive resolver was dropped*. The merge stayed.)
- **Per-track resolver *UI*** — rejected as too fine a decision surface for a human to sit in front
  of. Note this rejected the *interface*, not the granularity: automatic resolution is per track
  (`resolve_latest`), which is exactly why it can afford to be finer than a UI could.

## Deviation from the original plan (as built)

`land` does **not** create source `PlaylistLink`s. The source base is seeded by the first `sync`
(empty base → union), which fixes the resurrection bug just as well and is simpler. That first `sync` finds the
source playlist by the canonical's `name_key` (`orchestrator._gather`; by `platform`/`source_id`
until 2026-11-28, and until 2026-10-20 only through the missing link, so source sync silently did
nothing). Since every same-name source row is one virtual playlist of its remote, no source playlist
is left without a canonical to reconcile into (the reason the `playlist_merge` tombstone debt existed
is gone with `land -m`). So `unify_source_playlists` only writes membership when it *creates* a
canonical playlist; existing playlists are owned by `sync`.

The writable remote (Navidrome) gets a pre-pass before the per-playlist loop (2026-11-28): a linked
playlist deleted there deletes the hub playlist (the owner edits playlists in one place), and a rename
renames it in place. Until #93 the pre-pass also folded two same-name playlists into one and read a
rename as a new playlist.

## 🅿️ Parked — extend the hub/remotes/base model to tracks

Track metadata, ratings, loved, and play history reconciled per-remote against a base. Genuinely the
same engine; richer conflict surface than playlists (which *field* wins, not just membership in/out).
Play counts already flow one-way via `navi push` stats; the general version makes that bidirectional
and base-aware. Its own discussion before building.
