CREATE TABLE image_type_predictions (
    image_id INTEGER PRIMARY KEY REFERENCES images(id) ON DELETE CASCADE,
    digest BLOB NOT NULL CHECK(length(digest)=32),
    model TEXT NOT NULL,
    revision TEXT NOT NULL,
    method TEXT NOT NULL,
    image_type TEXT NOT NULL CHECK(image_type IN ('digital_art','real_life','unclassified')),
    category TEXT,
    scores TEXT,
    score REAL,
    margin REAL,
    device TEXT NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('classified','review','error')),
    message TEXT,
    analyzed_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TRIGGER clear_replaced_automatic_image_type
AFTER UPDATE OF sha256 ON images
WHEN OLD.sha256 IS NOT NEW.sha256
BEGIN
    UPDATE images SET image_type='unclassified'
    WHERE id=NEW.id AND image_type_source IS NULL;
    DELETE FROM image_type_predictions WHERE image_id=NEW.id;
END;
