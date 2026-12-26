# Spec Delta

## MODIFIED Requirements

### Requirement: SQLite database has record table
The system SHALL maintain a `record` table with the following columns: `id` (TEXT, PRIMARY KEY), `release_id` (TEXT), `master_id` (TEXT), `title` (TEXT), `artist` (TEXT), `sides` (TEXT, JSON), `linked` (INTEGER, DEFAULT 0), `part` (INTEGER, nullable). `part` SHALL be NULL for a record whose collection entry has no part.

#### Scenario: Record table schema
- **WHEN** the database is initialized
- **THEN** the `record` table SHALL exist with columns: id (TEXT PK), release_id (TEXT), master_id (TEXT), title (TEXT), artist (TEXT), sides (TEXT storing JSON), linked (INTEGER DEFAULT 0), part (INTEGER, nullable)

#### Scenario: Parts of one release are separate records
- **WHEN** sync imports entries "55", "56" and "57" with the same `release_id` and parts `0`, `1` and `2`
- **THEN** three records SHALL be stored, each with its own part, title and sides

#### Scenario: Part changes on a later sync
- **WHEN** a stored record's collection entry gains, changes or loses its part
- **THEN** the next successful sync SHALL store the new value, using NULL when the part was removed
- **AND** the record's linked state SHALL be preserved

### Requirement: Manual DB deletion for schema changes
Schema changes are applied by manually deleting the `data/now-spinning.db` file, except that `init_db()` SHALL add the nullable `part` column to an existing `record` table that lacks it. The `init_db()` function SHALL use `CREATE TABLE IF NOT EXISTS` and SHALL NOT drop tables automatically.

#### Scenario: Database init preserves existing data
- **WHEN** `init_db()` is called and the record table already exists
- **THEN** the existing record table and its data SHALL be preserved

#### Scenario: Existing database gains the part column
- **WHEN** `init_db()` is called on a database whose `record` table has no `part` column
- **THEN** the column SHALL be added with NULL for existing records
- **AND** linked states, stylus hours and playback history SHALL be preserved

#### Scenario: Repeated initialization
- **WHEN** `init_db()` is called again after the column was added
- **THEN** it SHALL succeed without changing stored records

### Requirement: Data extractor resolves album files from release_id
The data extractor SHALL resolve album data files at `data/albums/<release_id>.json` within the repo directory when a collection entry has no `part`, and at `data/albums/<release_id>-<part>.json` when it has one. Part `0` SHALL be treated as a present part.

#### Scenario: Album file path
- **WHEN** a collection entry has `release_id: "30348842"`
- **THEN** the extractor SHALL look for `data/albums/30348842.json`

#### Scenario: Album file path with a part
- **WHEN** a collection entry has `release_id: "16032457"` and `part: 1`
- **THEN** the extractor SHALL look for `data/albums/16032457-1.json`

#### Scenario: Album file path with part zero
- **WHEN** a collection entry has `release_id: "16032457"` and `part: 0`
- **THEN** the extractor SHALL look for `data/albums/16032457-0.json`

#### Scenario: Part album file is missing
- **WHEN** an entry has a part and only `data/albums/<release_id>.json` exists
- **THEN** the extractor SHALL report the `<release_id>-<part>.json` file as missing rather than use the other file
