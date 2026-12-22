# Domain model

Airdrome is the one source of truth about one owner's music library, and the tools that keep it: it
builds the library out of their streaming exports, play history and audio files, and the players consume
it. (metheoryt, 2026-12-20)

How to read it: each rule ends with the test that holds it, or `Held by: nothing`. A login and a date
mark what a person decided; `not built: #N` means the code does not do it yet. **An unmarked line was
inferred by an agent: check it before you rely on it.** Tests are `tests/<file>::<name>`. This file is the
law for behaviour: a change that adds a term or changes a rule edits it first. The reasons, examples and
figures behind the rules are in [docs/design/model-notes.md](design/model-notes.md), which is not the law.

## Owner
The one person whose library it is. Every **decision** below is theirs, made by hand; airdrome's own
conclusions never overrule one.
Not: "user" (Navidrome's word for an account), "admin". Code: `airdrome.enums.DecisionOrigin`.

- Airdrome is to be published: anyone may run their own instance, with their own players, sources and
  folders; one owner per instance, never several users in one. (metheoryt, 2026-12-20) Held by: nothing.
- The owner works on the library mostly through the AI tools (MCP), the library player only for light
  marks; a voice request through a speaker goes to the same tools. (metheoryt, 2026-12-20) Held by: nothing.
- Airdrome does on its own only what can be undone; removing music is never automatic. (metheoryt, 2026-12-20)
  Held by: nothing.
- An owner decision names what it is about, never a database row: a track by its natural key, an alias by
  its title, artist and album, a file by its content hash, a playlist by its service and name, a gap by its
  MusicBrainz id. `test_decisions_rebuild.py::test_every_decision_survives_a_rebuild`,
  `test_decisions_rebuild.py::test_an_alias_bind_survives_a_rebuild`
- Airdrome's data is of three kinds: **evidence** (what came from outside, never edited), the owner's
  **decisions**, and the **projection** (groups, bindings, canons, mains, plays), which is computed from
  the other two. Only evidence and decisions are migrated and backed up; the projection is rebuilt. The
  files' places on disk are kept like evidence, since moving a file is a side effect.
  (metheoryt, 2026-12-20) Held by: nothing.
- The database is no longer disposable: it changes by migrations and is backed up, with a tested
  restore; the backup replaced the **decisions file** (see *Decisions file*). (metheoryt, 2026-12-20)
  The restore of a real backup was checked on 2026-12-22 (snapshot `fda7ff4c`: every decision and every
  table's rows came back). Held by: nothing (a live run, README *Backup and restore*).
- The schema changes only by a new migration on top of the last; a migration once shipped is never
  edited, and the migrations build exactly the models' schema.
  `test_migrations.py::test_upgrade_head_builds_the_models_schema`,
  `test_migrations.py::test_shipped_revisions_are_never_edited`
- The backup holds a whole-database dump taken just before it; a dump counts as a backup only once it
  restores with every row. `test_backup.py::test_a_dump_restores_with_every_row`

## Source
Where a piece of evidence came from: one export or service, `apple_xml`, `apple_ms`, `spotify`, `lastfm`,
`listenbrainz` or `navidrome`. The two Apple exports are one **service**, `apple`; the export is the
identity and the service is derived from it.
Not: "platform" (the column name on scrobbles and plays), "provider", a bare "source" for a streaming
service whose playlists airdrome reads (that is a **streaming service**, see *Library player*). Code:
`airdrome.enums.Source`, `Source.service`, `airdrome.ingest.registry.detect`.

- "Source" means only where evidence came from: Navidrome and ListenBrainz are sources of scrobbles, and
  neither is a streaming service. (metheoryt, 2026-12-18) Held by: nothing.
- An import resolves every path to exactly one source before it writes anything.
  `test_ingest_detect.py::test_detects_exactly_one`, `test_ingest_detect.py::test_unrecognized_returns_empty`
  (in part: not that nothing is written).
- A Spotify streaming history is no source: only the account-data export is read.
  `test_ingest_detect.py::test_streaming_history_alone_is_no_source`,
  `test_spotify_library.py::test_as_spotify_on_a_streaming_history_fails_detection`

## Source track
A track as one source's library export lists it (Apple XML, Apple Media Services, Spotify), keyed by that
source's own id; raw evidence, never edited.
Not: "apple track". Code: `airdrome.cloud.sources.SourceTrack`.

- An iTunes XML track is keyed by its Persistent ID, since its `Track ID` is renumbered between exports; a
  track with no persistent id is skipped. `test_apple_reimport.py::test_xml_reimport_keys_tracks_by_persistent_id`,
  `test_apple_reimport.py::test_xml_track_without_persistent_id_is_skipped`. Rows stored under the old key
  were re-keyed by a migration, two rows of one song merged. (#105)
  `test_migrations.py::test_an_xml_import_after_the_rekey_adds_no_track`,
  `test_migrations.py::test_xml_tracks_an_import_doubled_are_merged`
- An iTunes XML re-import rewrites the stored row from the export unless the stored row came from a newer
  export. `test_apple_reimport.py::test_xml_newer_export_refreshes_the_track_row`,
  `test_apple_reimport.py::test_xml_older_export_leaves_the_track_row_alone`

## Source playlist
A playlist as one export lists it, with its ordered **members** (source tracks). Read-only: airdrome
never writes back to a streaming service.
Code: `airdrome.cloud.sources.SourcePlaylist`, `SourcePlaylistTrack`,
`airdrome.playlists.source_remote.SourcePlaylistRemote`.

Fact: Apple gives playlists in two formats: an XML library file, exportable only from Apple Music on macOS,
and the data-request package Apple sends as a download link; copies may carry no date (measured 2026-12-20,
the owner's account).
Fact: Spotify gives playlists in its data-request package, and its Web API reads the owner's own playlists
and their items; a personal-tier app needs Premium and allows up to five users (measured 2026-12-20, Spotify
developer docs and blog).

- Every export's copy of a playlist is kept whole: another export adds a **copy**, newer or older, and never
  overwrites a stored one's members. (metheoryt, 2026-12-20)
  `test_playlist_copies.py::test_both_copies_are_kept_whole_in_either_order`,
  `test_apple_reimport.py::test_xml_reimport_adds_a_copy`,
  `test_apple_reimport.py::test_ms_reimport_adds_a_copy`,
  `test_spotify_library.py::test_a_newer_export_adds_a_copy`
- An export with the date, name, description and members of a stored copy is that copy, so a re-import adds
  nothing. (#94) `test_playlist_copies.py::test_importing_the_same_exports_again_adds_nothing`
- A playlist's **current** copy is its latest dated one, an undated copy only when none is dated; between
  equal dates, or with no date at all (Spotify's Liked Songs), the last imported. Only the current copy is
  read, so an older copy never brings back a removed track or an old name. (#94)
  `test_playlist_copies.py::test_an_undated_playlist_goes_by_its_last_import`,
  `test_playlist_copies.py::test_an_equal_date_goes_by_the_last_import`,
  `test_playlist_copies.py::test_an_undated_copy_is_not_current_beside_a_dated_one`,
  `test_playlist_copies.py::test_an_older_copy_changes_no_mirror`,
  `test_playlist_copies.py::test_a_renamed_playlist_goes_by_its_new_name_only`
- Same-name playlists of one service are one playlist; the Apple service spans both Apple exports.
  `test_source_remote.py::test_same_name_rows_are_one_playlist`,
  `test_source_remote.py::test_newest_is_the_latest_row_across_providers`
- A build reads the **newest** copy of a name alone: the one with the latest export date across the service's
  exports; an undated copy is never the newest beside a dated one. (metheoryt, 2026-11-29)
  `test_source_remote.py::test_newest_is_the_latest_row_across_providers`,
  `test_source_remote.py::test_an_undated_row_is_never_the_newest_beside_a_dated_one`

## File
An audio file on disk, with the tags, MusicBrainz ids, codec, advisory, checksum and fingerprint read from
it. It has a **source path** (where it was found) and, once organized, a **library path** under
`LIBRARY_DIR`. A file is **bound** to at most one track, and records how and how sure.
Not: "track file" in prose, "copy" for the file itself (a copy is one of a group's non-main files).
Code: `airdrome.models.TrackFile`, `airdrome.library.ladder.resolve_file`, `airdrome.library.enrich.reenrich`.

States: unbound → bound. Independently: sure | **unsure** (bound beside files of its track it is not
surely the same as); in the library | **removed** (see *Removal*).

- Import records files and binds none; `land` binds them, with every other piece of evidence in view.
  `test_import_classify.py::test_untagged_new_files_are_reported_unbound`,
  `test_import_classify.py::test_apple_export_and_folder_into_empty_db_bind_by_path`
- Two files are **surely the same** only by identical bytes, or by a fingerprint match with lengths within
  2 s and no counter-evidence (two recording ids, a different advisory). (metheoryt, 2026-11-28)
  `test_import_classify.py::test_identical_bytes_are_have_and_write_nothing`,
  `test_import_classify.py::test_reencoded_copy_is_have`,
  `test_import_classify.py::test_same_audio_marked_clean_is_unsure_not_upgrade`
- Matching tags alone never make two files the same: a file bound by tags or by a recording id beside
  files it is not surely the same as is unsure. (metheoryt, 2026-11-28)
  `test_ladder.py::test_recording_id_alone_groups_but_flags_unsure`,
  `test_ladder.py::test_tags_bind_onto_a_filed_track_is_unsure_unless_the_owner_said_same`,
  `test_import_classify.py::test_same_tag_arrangement_is_unsure_on_the_same_track`
- A track's first file is never unsure. `test_ladder.py::test_first_file_of_a_track_is_never_unsure`
- An Apple export path that matches a file binds it, ahead of the file's tags.
  `test_pathindex.py::test_path_beats_matching_tags`
- Nothing binds a file across two recording ids.
  `test_ladder.py::test_twin_id_never_binds_to_canon_of_other_recording`,
  `test_ladder.py::test_fp_match_of_other_recording_skipped`
- A fingerprint match binds only when the lengths differ by at most 2 s.
  `test_ladder.py::test_fp_within_two_seconds_links`, `test_ladder.py::test_fp_duration_gap_not_linked`
- Every file gets its own library path; when two would collide, the placed one keeps it, else the lower
  track id, and the other takes the next free number.
  `test_organize.py::test_colliding_tracks_get_distinct_paths_lower_id_plain`,
  `test_organize.py::test_a_placed_track_keeps_its_path_against_a_lower_id_newcomer`
- The owner tags the source file, never the library copy, and airdrome writes no tags into either, except
  in the tagging workspace. (metheoryt, 2026-11-30; amended metheoryt, 2026-12-15)
  `test_picard_roundtrip.py::test_library_copy_edit_is_not_picked_up` (in part: only that a copy's edit is
  ignored)
- A re-tagged source is picked up by `maint enrich`: tags, ids and fingerprint are re-read, the library
  copy is refreshed, and the binding, main flag and unsure flag stay.
  `test_picard_roundtrip.py::test_retagged_source_is_picked_up`, `test_reenrich.py::test_keeps_binding`
- The owner's decisions on a file follow it to its new bytes when the audio is unchanged; they stay on the
  old hash while another file still has those bytes, and new audio does not take them.
  `test_picard_roundtrip.py::test_retagged_source_is_picked_up`,
  `test_picard_roundtrip.py::test_decision_stays_on_old_bytes_another_file_holds`,
  `test_picard_roundtrip.py::test_new_audio_keeps_decisions_on_old_bytes`

## Folder import
One rule for every folder of music, whatever it is (an iTunes folder, a disc, a download), with no special
first import: each copy is compared with the library and its earlier copies in the batch, and comes out
**new**, **have**, **upgrade**, **unsure** or **removed** (see *Removal*). (metheoryt, 2026-11-28)
Code: `airdrome.library.scan.classify`, `airdrome.library.sameness.surely_same`.

- Repeats inside a batch collapse to the best copy. `test_import_classify.py::test_repeats_collapse`,
  `test_import_classify.py::test_same_audio_different_bytes_collapses_to_best`
- A copy surely the same as a library file is **have** and is not stored; it is an **upgrade** only when it
  ranks higher than the group's best file at the same advisory.
  `test_import_classify.py::test_better_copy_is_upgrade_and_swaps`,
  `test_file_rank.py::test_outcome_upgrade_only_at_the_same_advisory`,
  `test_file_rank.py::test_outcome_clean_copy_never_upgrades_an_explicit_group`
- Nothing is skipped on a guess: a copy matched only by tags, by a recording id or by audio of another
  length is stored as unsure. `test_import_classify.py::test_truncated_better_copy_is_unsure_and_never_main`,
  `test_import_classify.py::test_one_batch_same_tags_twice_is_unsure`
- The first import into an empty library follows the same rule as every later one.
  `test_import_classify.py::test_empty_library_two_imports_follow_the_same_rule`

## Alias
A song as a listening service names it: one per title, artist and album, whatever the service. Scrobble
services know names, not files, so an alias is how a play finds its track. **Matched** to at most one
track, recording how and how sure.
Not: "scrobble track". Code: `airdrome.models.TrackAlias`, `airdrome.scrobbles.match_aliases.do_match_aliases`.

States: unmatched → matched; unmatched | matched → **bound** (the owner's alias bind) | **rejected** (the
owner's alias reject); bound and rejected withdraw each other.

- An alias matches by the id its player submitted, then exact tags, then fuzzy tags; the id the service
  mapped only breaks ties and never binds. `test_match_aliases.py::test_submitted_id_binds`,
  `test_match_aliases.py::test_mapped_id_alone_does_not_bind`, `test_match_aliases.py::test_mapped_id_breaks_tie`
- An exact match prefers the track with no version label.
  `test_match_aliases.py::test_exact_match_prefers_the_unversioned_track`
- A rejected alias is never matched again and loses its plays, through `land` and a live pull.
  `test_library_edits.py::test_reject_removes_plays_and_survives_land`,
  `test_match_aliases.py::test_rejected_alias_is_not_rematched`,
  `test_listenbrainz_live.py::test_pull_never_binds_a_rejected_alias`

## Scrobble
One listen of an alias at a moment, from one source.
Not: "listen" (ListenBrainz's word for the same thing, kept for its API), "play" (a play is on a track).
Code: `airdrome.models.TrackAliasScrobble`, `airdrome.scrobbles.parser.ScrobbleParser`.

- One scrobble per moment, to the second, whatever its source or name: a listener plays one thing at a
  time. `test_listenbrainz_live.py::test_one_moment_under_two_names_is_one_scrobble`
- The closed exports (ListenBrainz with the Last.fm history, Apple Media Services) are the history;
  ListenBrainz is the one live source of new scrobbles. (metheoryt, 2026-11-29) Held by: nothing.
- A live pull fetches from a few days before the latest stored live scrobble, stores only new ones and
  matches only the aliases it touched.
  `test_listenbrainz_live.py::test_pull_is_incremental_and_a_rerun_stores_nothing`,
  `test_listenbrainz_live.py::test_a_late_listen_inside_the_refetch_window_is_caught`,
  `test_listenbrainz_live.py::test_pull_matches_only_the_aliases_it_touched`
- A listen Navidrome submitted is a `navidrome` scrobble, though it arrived through ListenBrainz.
  `test_listenbrainz_live.py::test_a_navidrome_listen_is_a_navidrome_scrobble`

## Track
One song as airdrome knows it, named by its **natural key**: title, artist, album, album artist and
**version** (empty unless the owner labeled a file). Has files, aliases, plays and playlist entries.
Not: "song" in code, "canonical track" (every track is one; the canon is a role in a group).
Code: `airdrome.models.Track`, `airdrome.library.unify.do_unify`.

- A track lives on its **home release**: the earliest album its recording appears on, else the earliest
  release of any kind (a single, an EP, a soundtrack, a compilation). (metheoryt, 2026-12-20) Held by: nothing; not built: #80.
- A natural key names at most one track. `test_decision_store.py::test_track_key_is_unique_with_nulls`
- A track is never re-keyed or merged, since decisions name it by its key.
  `test_ladder.py::test_tags_landing_in_foreign_group_is_not_rekeyed` (in part: one path only)
- Files with the same tags are one track until the owner names a version. (metheoryt, 2026-11-28)
  `test_import_classify.py::test_version_label_splits_a_track_and_survives_a_rebuild`
- A track's **date added** is its earliest evidence: a source's date added, its files' dates, its first
  play, ignoring any date before 1990 or in the future; new evidence only moves it earlier.
  `test_date_added.py::test_older_file_beats_source_date`, `test_date_added.py::test_first_play_beats_source_date`,
  `test_date_added.py::test_out_of_window_evidence_is_ignored`,
  `test_date_added.py::test_later_evidence_never_raises_the_date`
- A copy skipped at import still dates its track.
  `test_import_classify.py::test_older_have_copy_lowers_the_canon_date`
- A year of 0 is no year. `test_ladder.py::test_track_stores_year_0_as_none`,
  `test_dedup_auto.py::test_a_year_of_zero_is_unknown`

## Group
The tracks airdrome holds to be one **recording** (one performance, released on several albums, singles
or compilations). One track is the **canon**, the version the library shows; the others are its **twins**.
The **core** is the canon plus the twins airdrome joined on its own; twins joined only by the owner's
"same" are **folded**.
Not: "dedup group" (the old stored table), "duplicate", "main version", "original" (it also reads as the
uncensored cut). Code: `airdrome.models.TrackGroup`, `Track.canon_id`, `Track.canon_folded`,
`airdrome.normalize.dedup.auto.plan_dedup`.

- The track the owner picks to lead a group is called its canon, in the code and the AI tools too, never
  the original. (metheoryt, 2026-12-18) `test_mcp_server.py::test_mark_same_track_stores_the_named_canon`
- A recording is what MusicBrainz calls one: a remaster is the same recording, an edit usually is not.
  (metheoryt, 2026-12-20) Held by: nothing.
- Where a track's files carry a recording id, only the id groups it; matching tags group only tracks
  with no id. A wrong id is caught in the tagging workspace or by the wrong-tags mark. (metheoryt, 2026-12-20)
  Held by: nothing; not built: #80.
- A canon is never itself a twin: one hop from any track reaches its canon.
  `test_dedup_persistence.py::test_flatten_collapses_chain`, `test_ladder.py::test_mbid_existing_canon_never_chained`
- `dedup` groups two tracks on a shared recording id, a close fingerprint with lengths within 2 s, the same
  title and artist with the same length (to 5 s) or year, the same title and album artist with the same
  length, or the same title, artist and album. `test_dedup_recording.py::test_same_mbid_two_albums_one_group`,
  `test_dedup_recording.py::test_fingerprint_within_two_seconds_links_with_score`,
  `test_dedup_auto.py::test_compute_groups_duration_bucketed_to_5s`,
  `test_dedup_album_set.py::test_saved_track_and_file_track_are_one_group_in_either_land_order`
- A field nobody knows matches nothing: a blank length, year or album never groups by it, while the
  all-fields set still matches exact duplicates blanks included. (metheoryt, 2026-11-29)
  `test_dedup_auto.py::test_a_blank_gate_groups_nothing`, `test_dedup_album_set.py::test_a_blank_album_groups_nothing`,
  `test_dedup_auto.py::test_all_fields_set_still_matches_blanks`
- A group with no file and no known length joins the one group with a file of the same title and artist;
  two such file groups leave it alone. (metheoryt, 2026-11-29)
  `test_dedup_one_file.py::test_row_joins_the_only_file_group_on_another_album`,
  `test_dedup_one_file.py::test_two_file_groups_leave_the_row_alone`
- A group has at most one recording id: nothing groups across two, except the owner's "same".
  `test_dedup_recording.py::test_fingerprint_never_joins_two_recording_ids`,
  `test_dedup_auto.py::test_manual_same_links_across_recording_ids`
- Matching tags group tracks; they never make two of their files the same.
  `test_ladder.py::test_recording_id_alone_groups_but_flags_unsure` (in part: the recording-id rung)
- The canon is the owner's newest canon choice in the group, else the canon order, which a compilation the
  owner has two or more tracks of leads. Superseded by the home release: its track leads. (metheoryt, 2026-12-20)
  Not built: #80. `test_dedup_auto.py::test_canon_choice_wins_over_canon_order`,
  `test_dedup_recording.py::test_compilation_canon_when_two_or_more`
- `dedup` is idempotent, and a point edit leaves the library as the following `dedup` would.
  `test_dedup_integration.py::test_auto_idempotent_on_repeat`, `test_library_edits.py::test_edit_equals_full_dedup`

## Main file
The one file per group the player gets. The others are the group's **copies**.
Not: "canon file", "best file" (the best is a rank; the main is the pick). Code: `TrackFile.is_main`,
`TrackGroup.pick_main`, `TrackGroup.main_candidates`, `airdrome.models.file_rank`,
`airdrome.library.organize.FileOrganizer`.

- Exactly one main file per group that has any file.
  `test_recompute_mains.py::test_recompute_collapses_two_mains_after_merge`,
  `test_library_edits.py::test_different_keeps_one_main_in_both_halves`
- The owner's main file choice plays, whatever its rank, unsure flag or core. (metheoryt, 2026-12-01)
  `test_main_choice.py::test_the_chosen_file_plays_and_clearing_gives_the_rank_back`,
  `test_main_choice.py::test_a_chosen_unsure_or_folded_file_still_plays`
- Otherwise the main is the best file of the core, a folded-in file only when the core has none.
  (metheoryt, 2026-11-28) `test_recompute_mains.py::test_main_stays_with_core_when_folded_file_is_better`,
  `test_recompute_mains.py::test_main_falls_back_when_core_has_no_file`
- An unsure file is main only when nothing else is left.
  `test_import_classify.py::test_truncated_better_copy_is_unsure_and_never_main`
- Best is explicit, then unmarked, then clean, then lossless over lossy, then bitrate; a censored (clean)
  copy never beats the explicit one. (metheoryt, 2026-11-28)
  `test_file_rank.py::test_three_tiers_explicit_unmarked_clean`, `test_file_rank.py::test_lossless_beats_any_lossy`,
  `test_file_rank.py::test_explicit_aac_beats_clean_higher_bitrate_mp3`
- The main file lives under `Library/` and only the main does: `organize` moves a main out of `Copies/`
  and a copy out of `Library/`. (metheoryt, 2026-12-01)
  `test_organize.py::test_a_main_alone_in_copies_moves_into_library`,
  `test_organize.py::test_a_main_in_copies_swaps_with_the_copy_holding_library`,
  `test_main_choice.py::test_organize_moves_a_copy_out_of_library`
- An upgrade swap never overwrites a file, and a failed swap puts the old main back.
  `test_organize.py::test_failed_swap_puts_the_old_main_back`,
  `test_organize.py::test_failed_swap_never_overwrites_an_upgrade_that_already_landed`

## Quality target
A library setting: the wanted format and floor, such as "MP3 from 256 kbps" or "FLAC".
Code: none yet.

- The target is a floor, not a ceiling: a file below it is wanted for an upgrade, a file above it stays,
  and the library never replaces a better file with a worse one. (metheoryt, 2026-12-18) Held by: nothing;
  not built: #76.

## Play
A play of a track at a moment: a matched alias's scrobble, copied onto its track.
Not: "scrobble" (on an alias), "listen". Code: `airdrome.models.TrackPlay`, `airdrome.scrobbles.copy_plays`.

- One play per track per moment. Held by: nothing.
- In the player, plays are summed and loved is taken over the whole group, on its main file; ratings are
  marks, not pushed (see *Mark*; not built: #78).
  `test_navidrome_sync.py::test_sync_aggregates_plays_across_dedup_group`,
  `test_navidrome_sync.py::test_sync_rating_and_loved_taken_from_whole_group`
- A play Navidrome made is pushed back only when Navidrome has no scrobble of that user at that second on
  any file it still finds; every other play is added to the main file unless that file has it at that
  second. `test_listenbrainz_live.py::test_navidrome_play_on_another_file_is_not_added_to_the_main`,
  `test_listenbrainz_live.py::test_navidrome_play_is_pushed_when_navidrome_lost_it`,
  `test_listenbrainz_live.py::test_other_plays_keep_the_per_file_rule`

## Playlist
A playlist of the library player, as airdrome holds it: a **copy**, known by the player's own id. Its name is
only what the owner calls it, and several may share one; where names are compared, case and surrounding spaces
do not count. (metheoryt, 2026-12-20)
Not: "hub", "canonical playlist", "link", "remote" (gone with the two-way sync, #96).
Code: `airdrome.models.Playlist`, `PlaylistTrack`, `airdrome.playlists.copy`.

- The copy holds what the player holds, in its order and as often: each entry is its song's group, the canon.
  A song airdrome does not index is not in the copy. `test_player_copy.py::test_the_copy_is_the_players_list`,
  `test_player_copy.py::test_a_song_airdrome_does_not_index_is_left_out`
- Two playlists of one name in the player both stay, each with its own copy and tracks; airdrome never
  folds or deletes one. (metheoryt, 2026-12-20; replaces the fold of 2026-11-28)
  `test_playlist_names.py::test_two_playlists_of_one_name_both_stay`
- A rename in the player is a rename: the copy takes the new name and keeps its tracks, also when another
  playlist has that name, and the old name does not come back. (metheoryt, 2026-12-20)
  `test_playlist_names.py::test_rename_in_navidrome_is_a_rename`,
  `test_playlist_names.py::test_rename_into_a_taken_name_keeps_both`
- Deleting a playlist in Navidrome deletes it in airdrome. (metheoryt, 2026-11-28)
  `test_playlist_names.py::test_playlist_deleted_in_navidrome_is_deleted_in_airdrome`
- A player that suddenly lacks most of the copied playlists (more than one) has lost them: the copy is kept, no
  mirror ends, and the sync says so, until the owner asks to replace the copy. (#96)
  `test_player_copy.py::test_a_player_that_lost_its_playlists_keeps_the_copy`,
  `test_source_playlists.py::test_a_player_that_lost_its_playlists_ends_no_mirror`
- A track leaving a playlist leaves only the playlist: its files, plays and verdicts stay. Held by: nothing.

## Playlist namespace
The playlists of one player or streaming service, as airdrome holds them; each has its own. Inside a
namespace a playlist is known by that service's own id; its name is what the owner calls it. There is no
shared hub. (metheoryt, 2026-12-20)
Code: `airdrome.playlists.copy`, `airdrome.playlists.edits`, `airdrome.playlists.build`.

Qualities: reliability (an owner's edit is never lost and never comes back by itself) > reuse (another
player, another owner) > ease of use > speed; what suits only this owner goes behind a setting, an option or
an abstraction. (metheoryt, 2026-12-20)

- The library player's namespace is a copy of its playlists (see *Playlist*), refreshed from the player on
  every sync and only ever read from it, so the player always wins: a rename there is a rename, and a merge
  done by hand (move the tracks, delete one) is a change and a deletion. (metheoryt, 2026-12-20)
  `test_player_copy.py::test_a_refresh_never_writes_the_player`,
  `test_player_copy.py::test_a_second_refresh_changes_nothing`,
  `test_playlist_names.py::test_deleting_one_of_two_playlists_of_one_name_leaves_the_other`
- A refresh reads the whole player before it changes the copy, so a player that fails on the way leaves the
  copy as it was. (#96) `test_player_copy.py::test_a_player_failing_half_way_changes_nothing`
- An edit through the AI tools writes straight into the player, through the player's standard (Subsonic)
  API, then the copy refreshes; a player that cannot be reached fails the edit with a clear error, and
  nothing is queued. (metheoryt, 2026-12-20) The player is written last; a player that fails leaves airdrome
  unchanged, and the error says whether the player may hold the edit (a write sent, its answer lost).
  Code: `airdrome.playlists.edits`.
  `test_playlist_edits.py::test_every_edit_survives_the_next_sync`,
  `test_playlist_edits.py::test_an_edit_of_a_playlist_with_no_copy_yet_makes_one`,
  `test_playlist_edits.py::test_the_player_is_written_last`,
  `test_mcp_server.py::test_an_unreachable_player_is_a_clear_tool_error`,
  `test_mcp_server.py::test_a_player_refusing_an_edit_saves_nothing_in_airdrome`,
  `test_mcp_server.py::test_a_write_whose_answer_is_lost_may_have_landed`
- An AI edit works on the player's own song ids: an entry airdrome does not index keeps its place, and a
  removal names the song it expects at each position.
  `test_playlist_edits.py::test_an_entry_airdrome_does_not_index_keeps_its_place`,
  `test_playlist_edits.py::test_a_remove_names_the_song_it_expects_at_each_index`
- An AI edit the next run would undo is refused before any write: track edits on a mirror, and any edit of a
  read-only playlist; a reorder must hold exactly the entries the playlist has. So is a new name the player
  already has: a retry after a lost answer must not make a second playlist. (#92, #93, #95)
  `test_playlist_edits.py::test_edits_a_run_would_undo_are_refused`,
  `test_playlist_edits.py::test_each_of_two_playlists_of_one_name_is_edited_on_its_own`,
  `test_playlist_edits.py::test_a_reorder_that_drops_an_entry_is_refused`
- Between namespaces only the owner's rules move tracks: **import once** (the chosen playlists, on the owner's
  command) and **mirror** (see *Mirror*). Everything else is moved by hand through the AI tools.
  (metheoryt, 2026-12-20) `test_source_playlists.py::test_a_playlist_not_picked_is_ignored`
- Import once, a mirror and a release playlist are one action, the **build**: a player playlist made from its
  source in one whole-list write. They differ only in when it runs (once, on a schedule, or on the owner's
  command, from the command line or through the AI tools) and whose playlist it leaves: once leaves an
  ordinary playlist of the owner's and its rule ends, a mirror rewrites its own. There is no "new only".
  (metheoryt, 2026-12-20) Code: `airdrome.playlists.build`.
  `test_source_playlists.py::test_import_once_leaves_an_ordinary_playlist`,
  `test_source_playlists.py::test_a_build_is_one_whole_list_write`
- A build into a name the player already has is refused with a clear error, before any write, to be revisited
  after use. (metheoryt, 2026-12-20)
  `test_source_playlists.py::test_import_into_a_taken_name_is_refused`,
  `test_gaps.py::test_release_playlist_is_built_once`
- A build waits while a member of its source playlist has no track in the library yet.
  `test_source_playlists.py::test_a_mirror_waits_while_a_source_track_is_not_landed`,
  `test_source_playlists.py::test_import_once_waits_too_and_writes_nothing`
- A track the player has no song for (no file yet, or not scanned) is left out of the build and reported; a
  mirror takes it on a later run, a playlist built once does not. When the player has none of
  the tracks, nothing is written: no new playlist, and a mirror keeps its list. (#95)
  `test_source_playlists.py::test_a_track_with_no_song_is_left_out_and_a_mirror_takes_it_later`,
  `test_source_playlists.py::test_a_new_playlist_with_no_song_is_not_made`,
  `test_source_playlists.py::test_a_player_with_no_songs_empties_no_mirror`
- Airdrome's copy of a built playlist is exactly what the player got, so the next sync changes nothing.
  (#95) `test_source_playlists.py::test_the_sync_after_a_build_changes_nothing`
- In the player, 🛬 starts the name of a playlist airdrome keeps (a mirror: edits there are overwritten)
  and 🛫 the name of an inbox ("Trash", "Other version") that airdrome reads, acts on and empties; every
  other playlist is the owner's. (metheoryt, 2026-12-20) 🛬 is built (#95), 🛫 for "Trash" only (#126), "Other
  version" is not: #78. `test_source_playlists.py::test_a_mirror_makes_its_own_playlist_beside_the_owners`,
  `test_trash.py::test_a_marked_track_leaves_the_library_and_the_inbox`
- A release or compilation playlist is built once and is then an ordinary playlist of the owner's.
  (metheoryt, 2026-12-20) `test_gaps.py::test_release_playlist_is_built_once`

## Library player
The player that plays the library's own files: Navidrome today, any other later. A **streaming service**
plays its own catalog and is only read. (metheoryt, 2026-12-20)
Not: "offline player", "active player", "Navidrome" for the role. Code: `airdrome.navidrome` (the one
library player so far); its playlists through its Subsonic API, `airdrome.subsonic.adapter.SubsonicAdapter`.

Fact: Navidrome's own database is writable only while Navidrome is stopped; its Subsonic API works while it
runs (measured 2026-12-20, airdrome/navidrome/models.py).
Fact: Subsonic's playlist calls create a playlist or replace its whole list by id, add tracks by id, remove
tracks by position and rename; there is no reorder call (measured 2026-12-20, subsonic.org API docs,
OpenSubsonic docs).
Fact: Navidrome 0.65 keeps a song's id when the file at the same path is re-tagged, and playlists, plays and
marks name a song by that id; its persistent id and its album's id change with the tags (measured 2026-12-22,
a scratch 0.65.0 container and a copy of the live database). A moved file is found again by the persistent
id, made from the tags: the MusicBrainz track id, else album, disc, number and title (2026-12-20, Navidrome
persistent-ids docs).
Fact: two Navidrome playlists can share one name (two "Untitled") (measured 2026-11-28,
tests/test_playlist_names.py).
Fact: Navidrome's API reports a song's real path (its library folder joined with the file's path) only
while "Report Real Path" is on for the calling client's player, else a path made from tags; a smart or
file-synced playlist is `readonly` and refuses track edits; `getPlaylists` lists other users' public
playlists too (measured 2026-12-22, Navidrome v0.65.0 source, server/subsonic/helpers.go, playlists.go).
Fact: Navidrome 0.65's `createPlaylist` with a playlist id and no song leaves the list as it is, and drops an
unknown song id without an error; `updatePlaylist` empties a list by removing every position (measured
2026-12-22 on a throwaway 0.65.0 container).
Fact: Navidrome 0.65's `updatePlaylist` removes exactly the positions given, repeats of a song apart. Once a
scan finds a file gone, `getPlaylist` leaves its entry out; the file back at its path, the next scan brings the
entry back under the same song id (measured 2026-12-22 on a throwaway 0.65.0 container).

- The library player never changes the library's files: what the owner wants done there comes back as a
  **mark**. (metheoryt, 2026-12-20) Held by: nothing.
- Loved and marks come back from the library player into airdrome; plays come through the play sources.
  (metheoryt, 2026-12-20) Held by: nothing; not built: #78.
- The AI tools can tell what the library player is playing now. (metheoryt, 2026-12-20) Held by: nothing; not built: #78.
- Plays keep coming through ListenBrainz, which joins Last.fm's and Spotify's; another play source may be
  added later. (metheoryt, 2026-12-20) Held by: nothing.
- Playlists are read and written only through the player's Subsonic API, while it runs; its database is
  written only by the push of plays and ratings, while it is stopped. (#96; the owner's 2026-12-20 decision that
  an edit goes through the API, now for every playlist) `test_navi_guard.py::test_push_refuses_while_navidrome_runs`,
  `test_navi_guard.py::test_a_playlist_command_never_asks_for_a_stopped_player`
- A playlist's edits are held and sent as one whole list, deletions last; a dry run makes no write call.
  Clearing marks from an inbox is the exception (see *Mark*). (metheoryt, 2026-12-22)
  `test_subsonic.py::test_track_edits_and_deletions_wait_for_commit`,
  `test_subsonic.py::test_a_dry_run_makes_no_write_call`,
  `test_subsonic.py::test_removing_every_track_empties_the_playlist_in_the_player`
- A run whose player paths cannot be matched to the library's files stops before any write.
  `test_subsonic.py::test_a_run_without_real_paths_stops_before_any_write`

## Mark
The owner's command given in a player: **remove**, **other version** or **keep**. Its carrier is a
setting: by default the playlists "Trash" and "Other version", which work in any player; opt in, a
**star scheme**: 1 star remove, 2 other version, 4 **wrong tags**, 5 keep, and 3, set by airdrome on an
acquired track still waiting for the owner. (metheoryt, 2026-12-20)
Not: "rating" (stars carry marks, not a score).

- Airdrome clears a mark once it has acted on it, so stars show only what still waits.
  (metheoryt, 2026-12-20) Built for "🛫 Trash" (#126), stars not: #78.
  `test_trash.py::test_a_marked_track_leaves_the_library_and_the_inbox`
- Stars only show airdrome's own records: 1, 2, 4 and 5 are commands, and any other value is set back
  from airdrome on sync (a hand-set 3 is cleared; a cleared 3 on an acquired track comes back until keep
  or remove). (metheoryt, 2026-12-20) Held by: nothing; not built: #78.
- Wrong tags puts the track in the tagging workspace's queue. (metheoryt, 2026-12-20) Held by: nothing; not built: #78.
- Ratings imported from a service are not pushed to the player. (metheoryt, 2026-12-20) Held by: nothing; not built: #78.
- **Remove** makes a *Removal*. (metheoryt, 2026-12-20) Built for the "🛫 Trash" playlist (#126); by a star: #78.
  `test_trash.py::test_a_marked_track_leaves_the_library_and_the_inbox`
- A mark is on record before it is cleared, and only the entries read are cleared, by position: a song the owner
  adds meanwhile stays, and so does one airdrome does not know. (#126)
  `test_trash.py::test_cut_after_the_record_the_next_pass_finishes`,
  `test_trash.py::test_an_entry_added_meanwhile_stays`,
  `test_trash.py::test_a_song_airdrome_does_not_know_stays_and_is_named`
- Airdrome makes the inbox only on the owner's own `trash run`; a sync acts on it only once it exists, and the AI
  can give no playlist its name (it can add a song to it, as the owner can). (#126)
  `test_trash.py::test_only_the_owners_command_makes_the_inbox`,
  `test_playlist_edits.py::test_edits_a_run_would_undo_are_refused`
- **Other version** puts the track in the owner's review queue (#13), which shows its group's other tracks
  to pick from. (metheoryt, 2026-12-20) Held by: nothing; not built: #78.

## Removal
The owner's "take this out of my library", on a track's whole group: the group is **removed**, its files leave
the library, and its tracks stay with their plays. (metheoryt, 2026-12-20)
Not: "delete" (see *Quarantine*), "skip" (a wanted verdict: it moves no file). Code: `airdrome.models.Removal`
(one row per track of the group, by the track's key), `airdrome.models.TrackFile.removed` (computed from it),
`airdrome.library.removal`, `airdrome.playlists.inbox.run_trash`.

States: in the library → removed (its files in the quarantine) → removed and purged; **undo** leads back from
either.

- All files of the group go, whichever song was marked. `test_trash.py::test_the_whole_group_goes`
- A removed file is no main file and no candidate: nothing places, plays, tags or lists it.
  `test_trash.py::test_the_pipeline_leaves_a_removed_track_out`, `test_trash.py::test_a_mirror_leaves_it_out`
- The wanted lists and the gaps never offer a removed track. (metheoryt, 2026-12-20)
  `test_trash.py::test_wanted_lists_never_offer_it`, `test_trash.py::test_gaps_never_offer_it`
- An import brings no copy of a removed track back, better or not, from its source folder or another one: the
  file's row stays, so every copy the ladder matches to it is known. A file already placed in the library as
  another track, which `dedup` only later joins to the removed group, stays: the owner marked the other one.
  `test_trash.py::test_an_import_never_brings_it_back`,
  `test_trash.py::test_a_copy_imported_before_the_mark_and_landed_after_stays_out`,
  `test_trash.py::test_a_track_placed_before_dedup_joins_it_to_a_removed_one_stays`
- A source folder is never touched by a removal. (metheoryt, 2026-12-22: the sync deletes nothing)
  `test_trash.py::test_purge_deletes_only_from_the_quarantine_after_a_yes`
- Undo puts each file back at the path it had, which no other file is given meanwhile. After a purge, a file whose
  source is still there is placed again by `organize`; a track with no file left may be wanted again.
  `test_trash.py::test_undo_puts_every_file_back_where_it_was`,
  `test_trash.py::test_the_old_path_is_kept_free_for_an_undo`, `test_trash.py::test_undo_after_a_purge`
- A removal is by the track's key and outlives a rebuild of everything computed.
  `test_trash.py::test_a_removal_outlives_a_rebuild_of_everything_computed`

## Quarantine
Where the library files of removed groups wait: `LIBRARY_DIR/.airdrome/quarantine/`, each under its old library
path. On the library's own disk, so a move is a rename; outside `Library/`, so the player never scans it. (#126)
Not: "trash" for the folder (Trash is the inbox playlist). Code: `airdrome.library.removal.settle`, `purge`.

- Nothing but the owner's own `trash purge` deletes a file from it: no sync, no schedule, no AI tool.
  (metheoryt, 2026-12-22) `test_trash.py::test_purge_deletes_only_from_the_quarantine_after_a_yes`
- A move never overwrites a file, and a library that is not there (an unmounted disk) is never read as files
  gone. `test_trash.py::test_an_occupied_place_is_never_overwritten`,
  `test_trash.py::test_an_unmounted_library_loses_no_path`
- A pass cut short at any point is finished by the next one.
  `test_trash.py::test_cut_after_the_inbox_the_next_pass_moves_the_file`,
  `test_trash.py::test_a_move_not_saved_is_found_at_the_other_end`
- One process at a time moves library files: a removal step and `organize` wait for each other, and read the rows
  only after the wait. `test_trash.py::test_organize_and_a_removal_wait_for_each_other`,
  `test_trash.py::test_undo_reads_where_a_file_is_only_once_nothing_else_moves_it`

## Acquisition
Fetching music the library lacks, from a network. Only on the owner's **wanted** (see *Wanted verdict*),
except an upgrade of a file below the quality target, which is automatic since it can be undone.
(metheoryt, 2026-12-20)
Code: none yet.

- Targets: a track; an album, as its earliest official edition; a named edition; an artist within a
  **scope** (studio albums unless the owner widens it to EPs, singles, live or other releases); an
  **artist sample** (the first few tracks of each release missing). (metheoryt, 2026-12-20) Held by: nothing; not built: #78.
- Only what is missing is fetched; a removed track never is. (metheoryt, 2026-12-20) Held by: nothing; not built: #78.
- Every acquired file records how it came: the mark or wanted that asked for it, the network and the
  time. (metheoryt, 2026-12-20) Held by: nothing; not built: #78.

## Mirror
The owner's rule that one source playlist, named by service and playlist name, has a playlist in the library
player that is always exactly its newest copy, order included. Airdrome makes that playlist, 🛬 and the
source's name, and knows it from then on by the player's id. (metheoryt, 2026-12-20)
Not: "follow", "followed playlist", "subscription"; "mirror" for the retired decisions file is code only.
Code: `airdrome.models.PlaylistMirror`, `airdrome.playlists.mirrors`.

- Only a build and the player make playlists; `land` makes none. `test_apple_ingest.py::test_land_makes_no_playlist`
- A run rewrites the mirror's playlist whole: the owner's edits there are overwritten, also a song airdrome
  does not index. (metheoryt, 2026-12-20)
  `test_source_playlists.py::test_a_run_overwrites_the_owners_edits`,
  `test_source_playlists.py::test_apple_mirror_drops_a_track_the_newest_export_dropped`
- A mirror never touches a playlist it did not make: its first run makes a new one, even beside one of the
  source's name. `test_source_playlists.py::test_a_mirror_makes_its_own_playlist_beside_the_owners`
- Renamed in the player, a mirror's playlist keeps the owner's name and is still rewritten.
  `test_source_playlists.py::test_a_renamed_mirror_is_still_rewritten`
- Deleted in the player, or through the AI tools, the playlist does not come back: the mirror ends, and no
  playlist that has its name is taken instead. A player that cannot be reached, or that lost
  most of its playlists at once (see *Playlist*), ends nothing. (#95, #96)
  `test_source_playlists.py::test_a_mirror_deleted_in_the_player_ends_and_takes_no_other_playlist`,
  `test_source_playlists.py::test_mirrors_deleted_one_by_one_each_end_with_no_sync_between`,
  `test_source_playlists.py::test_an_unreachable_player_ends_no_mirror`
- One mirror per name: a name mirrored from one service is mirrored from no other.
  `test_source_playlists.py::test_one_mirror_per_name`
- Mirrors run in `sync` (a service's, or all), on the owner's command, and on a schedule while the AI server
  runs; the period is a setting, off by default. (#95)
  `test_mirror_schedule.py`
- One mirror that cannot be built (it waits, its name is taken, its source is not in the export) is reported and
  the others still run. `test_source_playlists.py::test_one_stuck_mirror_does_not_stop_the_others`
- Ending a mirror leaves its playlist, now the owner's.
  `test_source_playlists.py::test_unmirror_keeps_the_playlist`

## Gap
What the library lacks, read against MusicBrainz from the files' MusicBrainz ids: missing tracks of a
**release** (one edition) and missing **release groups** of an artist. Computed on every call, never
stored. (metheoryt, 2026-12-01)
Code: `airdrome.wanted.gaps.release_gaps`, `airdrome.wanted.gaps.artist_gaps`,
`airdrome.cloud.musicbrainz.api.MusicBrainz`.

- A recording is had when a bound file carries its id, or an id MusicBrainz merged into it; a title alone
  never has it. `test_gaps.py::test_a_merged_recording_id_is_the_same_recording`,
  `test_gaps.py::test_a_title_alone_never_has_a_recording`
- Each tracklist entry of a release is here, had by group (from another release), removed or missing; a complete
  release, complete by group or not, is quiet unless asked. `test_gaps.py::test_release_entries_here_by_group_and_missing`,
  `test_gaps.py::test_complete_by_group_is_quiet_unless_asked`
- An owned release with gaps where only one track is owned is hidden and counted, unless named or given a
  verdict. (metheoryt, 2026-12-01) `test_gaps.py::test_a_release_with_one_track_owned_is_hidden_and_counted`,
  `test_gaps.py::test_a_release_the_owner_gave_a_verdict_is_not_hidden`
- The discography is albums and EPs with no secondary type or Remix only; other types only on request.
  `test_gaps.py::test_discography_is_albums_and_eps_remix_included`, `test_gaps.py::test_other_types_on_request`
- A skipped release group hides its singles. `test_gaps.py::test_skipped_release_group_hides_its_singles`
- MusicBrainz is asked only from the command line, a second apart, and its answers are kept; the AI tools
  read only what is kept. `test_musicbrainz.py::test_requests_start_a_second_apart`,
  `test_gaps.py::test_mcp_reads_only_the_cache`

## Release playlist
A playlist made from one release's tracklist on the owner's pick, each entry its group's canon, so the
player plays the group's main file. (metheoryt, 2026-12-01)
Code: `airdrome.playlists.release.build_release_playlist`.

- Missing entries are left out and reported.
  `test_gaps.py::test_release_playlist_plays_each_group_and_reports_the_missing`
- It is built once: a name the player has is refused, so a track acquired later comes in by hand, or by
  deleting the playlist and building it again. (metheoryt, 2026-12-20)
  `test_gaps.py::test_release_playlist_is_built_once`
- A compilation is never where a track lives: it is built once as a playlist of the home releases'
  tracks; no compilation metadata is kept (the year may go in the name). (metheoryt, 2026-12-20) Held by: nothing;
  not built: #80.

## Tagging workspace
One folder per artist under `LIBRARY_DIR/.airdrome/tagging/`, where airdrome proposes an **edition** (a
release) and track for each of the artist's files, re-cuts wrong cuts, stages copies for Picard and
**adopts** the owner's saves back over the sources. Its manifest is its only state; nothing is in the
database. (metheoryt, 2026-12-15)
Code: `airdrome.tagging.plan.make_plan`, `airdrome.tagging.workspace.Workspace`, `airdrome.tagging.recut`.

- A plan proposes, among the artist's official editions, the one that explains most files by title and a
  length within 3 s, then the next for the files left.
  `test_tagging.py::test_the_edition_whose_lengths_fit_wins_over_an_earlier_one`,
  `test_tagging.py::test_a_bonus_track_takes_the_whole_album_to_the_expanded_edition`
- A track MusicBrainz lists without a length explains a file by the file's recording id, or by its title when the
  folder's files name at least two tracks of that edition. Such an edition is tried only on the files no known
  length explains, and each file on it is shown with its length unknown.
  `test_tagging.py::test_a_folder_goes_to_an_edition_without_lengths_by_its_titles`,
  `test_tagging.py::test_only_the_titles_on_an_edition_without_lengths_are_taken`,
  `test_tagging.py::test_an_edition_whose_known_lengths_fit_wins_over_one_without`,
  `test_tagging.py::test_a_recording_id_explains_a_lone_file_without_a_length`,
  `test_tagging.py::test_cli_marks_unknown_lengths_and_says_why_a_file_has_no_edition`
- A lone file whose title alone is on such an edition is not proposed.
  `test_tagging.py::test_a_lone_title_without_a_length_is_not_proposed`
- A file no edition explains says why, by its album tag: no such album at this artist; found, lengths unknown;
  found, not fetched (with the kind to fetch); found, no track fits; or no album tag to look up.
  `test_tagging.py::test_why_a_file_has_no_edition`
- Only files with no edition in their tags are proposed one; an untagged file joins its folder's edition.
  `test_tagging.py::test_an_untagged_file_joins_the_edition_its_folder_is_tagged_from`
- An edition the owner already tagged is kept unless another explains more files or fits clearly closer;
  then both go to review. (metheoryt, 2026-12-16)
  `test_tagging.py::test_a_tagged_edition_is_kept_though_the_matcher_would_take_another`,
  `test_tagging.py::test_another_edition_must_fit_clearly_closer`,
  `test_tagging.py::test_an_edition_that_explains_more_files_goes_to_review_with_both_fits`
- The first release wins a tie: the official edition on the files' medium with the earliest date; a tie
  that survives is ambiguous. (metheoryt, 2026-12-15)
  `test_tagging.py::test_the_files_medium_breaks_a_tie_and_a_full_tie_is_ambiguous`
- A track is **explicit** or **clean** by its recording's disambiguation, else its release's. An explicit
  file is never put on a clean track, nor a clean one on an explicit track, whatever its recording id or
  length: with no other edition it is left unmatched, and on a tagged edition it is a misfit or sends the
  edition to review. `test_tagging.py::test_a_marked_file_never_goes_onto_the_opposite_mark`,
  `test_tagging.py::test_a_tagged_clean_edition_of_an_explicit_file_goes_to_review`,
  `test_musicbrainz.py::test_disambiguation_advisory`
- Among editions that explain as many files as well, a marked file takes the track with its own mark over
  an unmarked one. `test_tagging.py::test_a_marked_file_prefers_the_track_marked_as_it_is`
- A file with no mark that fits a clean and a not-clean edition equally is ambiguous: both are shown, and
  nothing is staged until the owner names one. (metheoryt, 2026-12-22)
  `test_tagging.py::test_an_unmarked_file_with_an_explicit_and_a_clean_edition_is_ambiguous`,
  `test_tagging.py::test_another_folders_edition_does_not_settle_an_unmarked_file`,
  `test_tagging.py::test_the_other_side_of_a_tie_takes_only_the_picks_own_files`,
  `test_tagging.py::test_a_folder_tagged_in_part_is_not_called_ambiguous` (the folder's own tags settle it),
  `test_tagging.py::test_stage_takes_an_explicit_or_clean_tie_only_by_name`
- A wrong cut (neighbouring files whose length differences sum back to zero) is re-cut losslessly, MP3
  only. `test_tagging.py::test_neighbours_whose_differences_sum_to_zero_are_a_re_cut`,
  `test_tagging.py::test_a_re_cut_is_mp3_only`
- Staging only reads the sources. `test_tagging.py::test_dry_runs_write_nothing` (in part: dry runs only)
- Adopt overwrites a source only while it still has the bytes it had when staged, after setting the
  replaced file aside verified. `test_tagging.py::test_adopt_leaves_a_source_changed_since_staging`,
  `test_tagging.py::test_stage_adopt_clean`
- Clean deletes a replaced file only with proof the adopted bytes are in the source, the database and the
  library copy. `test_tagging.py::test_clean_keeps_an_original_airdrome_has_not_re_read`

## Pair decision
The owner's "these two tracks are one recording" (**same**) or "they are two" (**different**), with the
time it was decided.
Code: `airdrome.models.PairDecision`, `airdrome.library.edits.mark_same`, `mark_different`,
`airdrome.normalize.dedup.decisions.resolve`.

States: live | **superseded** (a newer decision overrides it) | **dead** (it names no live track: ignored,
kept, counted).

- The newest decision on a pair wins; "different" is transitive unless a newer "same" joined the two.
  `test_dedup_decisions.py::test_newest_same_supersedes_older_different`,
  `test_dedup_grouping.py::test_cannot_link_is_transitive_across_groups`
- Resolution does not depend on row order; at equal times "same" goes before "different".
  `test_dedup_decisions.py::test_repro_both_read_orders_agree`,
  `test_dedup_decisions.py::test_equal_time_same_beats_different_in_every_input_order`
- A dead decision is ignored, kept and counted. `test_dedup_auto.py::test_dead_decision_ignored_counted_and_kept`
- An edit is the newest decision, even against a future-dated stored one.
  `test_library_edits.py::test_edit_beats_a_stored_future_dated_pair`
- With "same" the owner may name which track is the canon; when the two differ in advisory and none is
  named, the explicit one is suggested, never picked. `test_mcp_server.py::test_mark_same_track_stores_the_named_canon`,
  `test_mcp_server.py::test_mark_same_track_suggests_the_explicit_track_as_canon`

## Canon choice
The owner's "this track is the canon of its group".
Code: `airdrome.models.CanonChoice`, `airdrome.library.edits.choose_canon`.

- The newest canon choice in a group wins. `test_library_edits.py::test_choose_canon_newest_wins`,
  `test_dedup_auto.py::test_newest_canon_choice_wins_in_merged_group`
- A choice leaves the library as the following `dedup` would.
  `test_library_edits.py::test_choose_canon_equals_full_dedup`

## File pair decision
The owner's "these two files are the same recording", by their content hashes; it clears the unsure flag.
"Different" about two files of one track is a version label.
Code: `airdrome.models.FilePairDecision`, `airdrome.library.edits.mark_same_files`.

- It clears the unsure flag of a reviewed pair, and the better file may then be main.
  `test_mcp_server.py::test_unsure_file_is_reviewed_and_settled_by_mark_same_files`
- It is refused for two files of different groups.
  `test_mcp_server.py::test_mark_same_files_refuses_files_of_two_groups`

## Version label
The owner's "this file is another version: <label>", by its content hash. The file moves to the track
with its tags and that version, kept apart from the old one by a "different".
Code: `airdrome.models.VersionLabel`, `airdrome.library.edits.set_version_label`.

- A label splits the file onto its own track, and the split survives a rebuilt database.
  `test_import_classify.py::test_version_label_splits_a_track_and_survives_a_rebuild`
- Removing the label moves the file back. `test_import_classify.py::test_removing_the_label_moves_the_file_back`

## Main file choice
The owner's "this file plays in its group", by its content hash. (metheoryt, 2026-12-01)
Code: `airdrome.models.MainFileChoice`, `airdrome.library.edits.choose_main_file`, `clear_main_choice`.

- One choice per group: choosing drops the group's other choices; when two chosen groups join, the newest
  wins. `test_main_choice.py::test_choosing_drops_the_other_choices_of_the_group`,
  `test_main_choice.py::test_when_two_chosen_groups_are_joined_the_newest_choice_wins`
- A choice counts only in the group its file is in.
  `test_main_choice.py::test_a_choice_on_a_file_that_left_the_group_is_ignored_there`
- A choice settles its group's review pairs and stores no "same" about the files.
  `test_main_choice.py::test_choosing_the_main_settles_the_review_row`

## Wanted verdict
The owner's "I want it" (**wanted**) or "never ask again" (**skip**) on a track, an alias, or a gap's
recording, release or release group.
Not: "verdict" for anything else, such as the tagging plan's outcome for an edition. Code:
`airdrome.models.WantedVerdict`, `airdrome.wanted.verdicts.set_track_verdict`,
`airdrome.wanted.verdicts.set_gap_verdict`.

- Wanted asks for acquisition; it may name an artist too, with a scope. (metheoryt, 2026-12-20) Held by: nothing;
  not built: #78.
- "Verdict" names only the owner's wanted / skip call, in the code too. (metheoryt, 2026-12-18)
  Held by: nothing.
- A track verdict may be given on any track, with a file or without. (metheoryt, 2026-12-18) Held by: nothing.
- The wanted lists show only groups with no file. `test_wanted_lists.py::test_library_excludes_groups_with_file_on_twin`
- How many playlists want a track with no file is read from the current copies of the source playlists, each name
  once: the player's playlists cannot hold it. (#96) `test_wanted_lists.py::test_playlists_are_counted_from_the_sources`
- Skip beats wanted. `test_wanted_verdicts.py::test_skip_wins`
- A track verdict is stored on its group's canon and still counts after that track becomes a twin.
  `test_wanted_verdicts.py::test_verdict_on_twin_stored_on_canon`,
  `test_wanted_verdicts.py::test_verdict_on_a_former_canon_still_counts`
- A skipped release or release group leaves the gaps with its entries; a skipped recording leaves every
  release's gaps. `test_gaps.py::test_skipped_recording_and_release_leave_the_view`

## Alias reject
The owner's "this name is not a song of my library", by the alias's title, artist and album. A bind by
the owner withdraws it.
Code: `airdrome.models.AliasReject`, `airdrome.library.edits.reject_aliases`, `bind_aliases`.

- One reject per alias key. `test_wanted_schema.py::test_one_reject_per_alias_key`
- The owner's bind of a rejected alias withdraws the reject. `test_library_edits.py::test_bind_withdraws_a_reject`

## Alias bind
The owner's "this alias is this track", by the alias's title, artist and album and the natural key of
the track's canon at the time. A reject by the owner withdraws it. Kept like every owner decision (see
*Owner*, metheoryt, 2026-12-15; #88); the rules below were inferred by an agent.
Code: `airdrome.models.AliasBind`, `airdrome.library.edits.bind_aliases`, `reject_aliases`,
`airdrome.scrobbles.match_aliases.do_match_aliases`.

States: live | **dead** (it names no live track: matching ignores it, it is kept).

- One bind per alias key; a newer bind replaces it. `test_library_edits.py::test_rebind_replaces_the_bind`
- Matching applies a live bind before any rung of the ladder, binding to its track's canon, in `land`
  and a live pull alike; a dead bind leaves the alias to the ladder.
  `test_match_aliases.py::test_bind_applies_ahead_of_the_ladder`,
  `test_match_aliases.py::test_dead_bind_leaves_the_alias_to_the_ladder`
- A bind survives a rebuild of the projection. `test_decisions_rebuild.py::test_an_alias_bind_survives_a_rebuild`
- The owner's reject of a bound alias withdraws the bind; an alias key holds a bind or a reject, never
  both (an import keeps the newer; on a tie the reject). `test_library_edits.py::test_reject_withdraws_a_bind`,
  `test_decision_store.py::test_import_keeps_the_newer_of_a_bind_and_a_reject`

## Decisions file
**Retired** (metheoryt, 2026-12-20; #84, after the tested restore of 2026-12-22): airdrome no longer
writes it and never restores from it on its own. A file left in a library stays as it was, an archive.

`LIBRARY_DIR/.airdrome/decisions.json`: every owner decision, as one JSON document (one written before #95
also holds seen sets, now ignored);
the database's copy outside it, written until 2026-12-22.
Not: "duplicates.json" (its old name, still read), "mirror" in prose for readers outside the code.
Code: `airdrome.normalize.dedup.decisions.load_document`, `airdrome.normalize.dedup.store.import_document`.

- No decision write touches the file. `test_dedup_mirror.py::test_no_write_touches_the_file`
- Nothing restores from it on its own: tables emptied stay empty until the owner imports a file
  (`dedup-import`, before `land` so rejects and binds hold). `test_dedup_mirror.py::test_land_and_dedup_restore_nothing`,
  `test_mcp_server.py::test_a_wiped_decision_table_stays_empty_under_the_server`,
  `test_decisions_rebuild.py::test_a_decisions_file_imported_before_land_holds`
- Every decision survives a rebuild of the projection.
  `test_decisions_rebuild.py::test_every_decision_survives_a_rebuild`
- An import of a decisions file keeps its times, and the newer row wins row by row.
  `test_dedup_mirror.py::test_import_v2_keeps_file_timestamps_and_newest_wins`
