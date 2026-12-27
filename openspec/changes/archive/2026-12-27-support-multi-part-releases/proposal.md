# Proposal

## Why

`my-musical-journey` now splits one Discogs release into several collection items with an optional numeric `part` (for example, Hybrid Theory [HT:20] is items 55, 56 and 57, all with release `16032457`). Their album data and covers are named `<release_id>-<part>`, but this application looks only for `<release_id>`. Album lookup therefore fails and aborts the whole sync, and covers would point to files that do not exist.

## What Changes

- Sync accepts an optional `part` on `collection.json` entries, including `0`.
- For entries with a part, sync reads `data/albums/<release_id>-<part>.json`. Other entries still use `data/albums/<release_id>.json`.
- The database stores each record's optional part. An existing database gains the new column automatically, keeping linked records, stylus hours and playback history.
- `GET /records` returns `images/albums/<release_id>-<part>.jpeg` as the cover of a record with a part.

## Capabilities

### New Capabilities

None.

### Modified Capabilities

- `sync-database`: the record table stores an optional part, existing databases are upgraded in place for it, and album files are resolved using the part.
- `api-server`: the cover path returned by `GET /records` includes the part when present.

## Impact

- Code: `api/services/sync/data_extractor.py`, `api/services/db/database.py`, `list_records` in `api/main.py`.
- Tests: `tests/test_linking_api.py`.
- No UI change: the UI already displays the `cover_image` it receives, and records are identified by their unique `id`.
- No image-copy change: sync already copies every `images/*.jpeg`.
- No new dependencies.
