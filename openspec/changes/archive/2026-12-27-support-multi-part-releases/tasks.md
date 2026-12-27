# Tasks

## 1. Store the part

- [x] 1.1 In `api/services/db/database.py`, add the nullable `part` column in `init_db()` when absent, inside the existing transaction. Verify with a test that builds a database with the old `record` schema, a linked record, stylus hours and a playback session, runs `init_db()` twice, and finds all data intact with `part` NULL.
- [x] 1.2 Include `part` in the `upsert_records` insert and conflict update, and in the `get_all_records` select. Read it with `r.get("part")` so existing callers that omit it still work. Verify `tests/test_session_history.py` passes, with its positional `INSERT INTO record` fixture changed to named columns.

## 2. Sync and serve parts

- [x] 2.1 In `api/services/sync/data_extractor.py`, resolve `<release_id>-<part>.json` when the part is not None and include `part` in the extracted record. Verify with a test that a missing part file is reported even when `<release_id>.json` exists.
- [x] 2.2 In `list_records` in `api/main.py`, add the `-<part>` suffix to `cover_image` when the part is not None. Verify with a `/sync` then `/records` test in `tests/test_linking_api.py` covering parts 0 and 1 of one release plus an entry without a part: distinct titles and sides, correct cover paths, unchanged `release_id`, and every cover path present among the copied images.
- [x] 2.3 Extend that test by linking a part record, removing its part from the collection and syncing again. Verify the unsuffixed cover path is returned and the record stays linked.

## 3. Integration check

- [x] 3.1 Run `python -m unittest discover -s tests -p 'test_*.py'` and verify all tests pass.
- [x] 3.2 Run `extract_data` read-only against the local `../my-musical-journey` checkout and verify items 55, 56 and 57 have parts 0, 1 and 2 with their own titles and tracks, and that no album file is reported missing.
