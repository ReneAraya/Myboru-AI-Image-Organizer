CREATE TABLE organization_settings (
    singleton INTEGER PRIMARY KEY CHECK(singleton = 1),
    destination TEXT NOT NULL DEFAULT '',
    confidence REAL NOT NULL DEFAULT 0.80 CHECK(confidence BETWEEN 0 AND 1),
    candidate REAL NOT NULL DEFAULT 0.45 CHECK(candidate BETWEEN 0 AND confidence),
    voice_key TEXT NOT NULL DEFAULT 'F9'
);
INSERT INTO organization_settings(singleton) VALUES (1);

CREATE TABLE anime_folders (
    tag_id INTEGER PRIMARY KEY REFERENCES tags(id) ON DELETE CASCADE,
    folder TEXT NOT NULL,
    folder_key TEXT NOT NULL UNIQUE
);
CREATE TABLE anime_aliases (
    name_key TEXT PRIMARY KEY,
    tag_id INTEGER NOT NULL REFERENCES tags(id) ON DELETE CASCADE
) WITHOUT ROWID;

CREATE VIEW organization_anime_map AS
SELECT t.id AS source_id, COALESCE(a.tag_id, (
    SELECT CASE WHEN COUNT(*) = 1 THEN MIN(n.tag_id) END
    FROM tag_names n JOIN tags other ON other.id = n.tag_id
    WHERE n.name_key = t.name AND other.kind = 'anime' AND other.id != t.id
      AND NOT EXISTS (
          SELECT 1 FROM tag_names back WHERE back.name_key = other.name AND back.tag_id = t.id
      )
), t.id) AS canonical_id
FROM tags t LEFT JOIN anime_aliases a ON a.name_key = t.name WHERE t.kind = 'anime';

CREATE TABLE organization_assignments (
    image_id INTEGER PRIMARY KEY REFERENCES images(id) ON DELETE CASCADE,
    digest BLOB NOT NULL,
    tag_id INTEGER NOT NULL REFERENCES tags(id)
);
CREATE TABLE organization_review (
    image_id INTEGER PRIMARY KEY REFERENCES images(id) ON DELETE CASCADE,
    digest BLOB NOT NULL,
    state INTEGER NOT NULL CHECK(state IN (0, 1, 2)),
    tag_id INTEGER REFERENCES tags(id) ON DELETE SET NULL,
    candidates TEXT NOT NULL,
    crossover INTEGER NOT NULL CHECK(crossover IN (0, 1)),
    approved INTEGER NOT NULL DEFAULT 0 CHECK(approved IN (0, 1)),
    excluded INTEGER NOT NULL DEFAULT 0 CHECK(excluded IN (0, 1))
);
CREATE INDEX organization_review_state ON organization_review(state, image_id);
CREATE INDEX organization_review_series ON organization_review(tag_id, image_id);
CREATE INDEX organization_review_approved ON organization_review(image_id)
    WHERE approved = 1 AND excluded = 0;

ALTER TABLE file_operations ADD COLUMN verified_copy_required INTEGER NOT NULL DEFAULT 0;

CREATE TABLE organization_jobs (
    operation_id INTEGER PRIMARY KEY REFERENCES file_operations(id),
    root TEXT NOT NULL
);
CREATE INDEX file_operation_items_pending_image ON file_operation_items(image_id) WHERE state='planned';

CREATE TABLE file_move_copies (
    operation_id INTEGER NOT NULL,
    image_id INTEGER NOT NULL,
    destination_identity TEXT NOT NULL,
    PRIMARY KEY(operation_id, image_id),
    FOREIGN KEY(operation_id, image_id) REFERENCES file_operation_items(operation_id, image_id)
);
