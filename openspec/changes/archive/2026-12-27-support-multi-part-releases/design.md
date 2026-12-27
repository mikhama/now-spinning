# Design

## Context

See proposal.md for motivation. `extract_data` builds the album path from `release_id`, `upsert_records` stores the record, and `list_records` rebuilds the cover path from the stored `release_id`. The part must therefore survive from sync to API reads.

In `my-musical-journey`, both `data/albums/` and `images/` use `<release_id>-<part>` for items 55–57. No square brackets appear in real filenames.

The existing `sync-database` spec says schema changes require deleting the database. That database now also holds linked states, local stylus hours and playback history, none of which sync can restore.

## Goals / Non-Goals

**Goals:**
- Keep `release_id` a real Discogs release ID.
- Upgrade the kiosk database without losing local data.

**Non-Goals:**
- A general migration framework.
- Showing the part or grouping parts in the UI. Titles already distinguish them.
- Exposing `part` in the API; no client needs it.
- Removing database records that disappear from the collection; sync does not do this today.

## Decisions

**Store `part` as a nullable INTEGER column on `record`.** Storing `16032457-0` in `release_id` would avoid a schema change but make that field incorrect. Storing the full cover path would persist a value the API currently derives.

**Add the column in `init_db()`.** Inside its existing `BEGIN IMMEDIATE` transaction, check `PRAGMA table_info(record)` and run `ALTER TABLE record ADD COLUMN part INTEGER` when absent. The transaction prevents two concurrent requests from both adding it. New databases take the same path, so the column is defined once. Requiring manual deletion was rejected because it destroys local data.

**Test presence with `is not None`.** Part `0` is valid and falsy. A `null` part is treated as absent.

**Build the suffix where each path is built.** The extractor and API each need one short expression, so a shared helper is not justified.

**Do not fall back to `<release_id>` files.** Showing another part's tracks or cover would hide a collection error. A missing album file keeps today's explicit sync failure.

## Risks / Trade-offs

- [Code uses the new column before the upgrade] → Every API path that reads or writes records already calls `init_db()` first. The offline CLIs do not read `part`.
- [A collection entry's ID is later renumbered] → Records and NFC tags follow `id`, as they do today; this change does not alter that.

## Migration Plan

Deploy and restart the app, then run Sync once. The column is added automatically, and Sync imports the part records and covers. To roll back, restore the previous code: it names its columns explicitly and ignores `part`, but its sync will fail again while the collection contains parts.
