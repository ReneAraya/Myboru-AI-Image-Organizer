CREATE TABLE manual_type_batches (
    id INTEGER PRIMARY KEY,
    image_count INTEGER NOT NULL CHECK(image_count > 1)
);

ALTER TABLE manual_type_changes ADD COLUMN batch_id INTEGER REFERENCES manual_type_batches(id);
CREATE INDEX manual_type_changes_batch ON manual_type_changes(batch_id) WHERE batch_id IS NOT NULL;
