# Spec Delta

## MODIFIED Requirements

### Requirement: GET records endpoint
The system SHALL provide a `GET /records` endpoint that reads records from the SQLite database (not mock data), including the `linked` field (boolean) and a derived `cover_image` path for each record. The path SHALL include the record's part when it has one, including part `0`.

#### Scenario: List all records with linked status
- **WHEN** a GET request is made to `/records`
- **THEN** the server SHALL respond with a JSON array of all record objects from the database, each including `linked: true` or `linked: false` and, for records without a part, `cover_image` derived as `images/albums/<release_id>.jpeg`

#### Scenario: Cover of a record with a part
- **WHEN** a GET request is made to `/records` and a stored record has release `16032457` and part `0`
- **THEN** its `cover_image` SHALL be `images/albums/16032457-0.jpeg`
- **AND** its `release_id` SHALL remain `16032457`
