ALTER TABLE locations ADD COLUMN destination_type TEXT NOT NULL DEFAULT 'digital_art'
    CHECK(destination_type IN ('digital_art','real_life'));

DROP INDEX single_destination;
CREATE UNIQUE INDEX destination_by_type ON locations(destination_type) WHERE role='destination';

CREATE TABLE face_association_only (
    face_id INTEGER PRIMARY KEY REFERENCES face_instances(id) ON DELETE CASCADE,
    origin_group INTEGER REFERENCES face_groups(id)
);

CREATE TABLE manual_type_changes (
    id INTEGER PRIMARY KEY,
    image_id INTEGER NOT NULL REFERENCES images(id) ON DELETE CASCADE,
    digest BLOB NOT NULL CHECK(length(digest)=32),
    before_type TEXT NOT NULL,
    before_source TEXT,
    after_type TEXT NOT NULL,
    recorded_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    undone_at TEXT,
    superseded_at TEXT
);

CREATE INDEX manual_type_changes_latest ON manual_type_changes(id)
    WHERE undone_at IS NULL AND superseded_at IS NULL;
