CREATE TABLE analysis_label_runs (
    id INTEGER PRIMARY KEY,
    image_id INTEGER NOT NULL REFERENCES images(id) ON DELETE CASCADE,
    digest BLOB NOT NULL CHECK(length(digest)=32),
    source TEXT NOT NULL,
    model_key TEXT NOT NULL,
    device TEXT NOT NULL,
    labels TEXT NOT NULL,
    scores TEXT,
    generated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX analysis_label_runs_current ON analysis_label_runs(image_id, digest, source, model_key);

CREATE TABLE active_image_specialist (
    image_id INTEGER PRIMARY KEY REFERENCES images(id) ON DELETE CASCADE,
    digest BLOB NOT NULL,
    source TEXT NOT NULL CHECK(source IN ('pixai-v1.0','wd-swinv2-v3'))
);

CREATE TABLE image_type_history AS SELECT * FROM image_type_predictions WHERE 0;
CREATE TRIGGER archive_changed_image_type_prediction
BEFORE UPDATE ON image_type_predictions WHEN OLD.status!='error'
BEGIN
    INSERT INTO image_type_history SELECT * FROM image_type_predictions WHERE image_id=OLD.image_id;
END;
CREATE TRIGGER archive_removed_image_type_prediction
BEFORE DELETE ON image_type_predictions WHEN OLD.status!='error'
BEGIN
    INSERT INTO image_type_history SELECT * FROM image_type_predictions WHERE image_id=OLD.image_id;
END;
CREATE TRIGGER clear_changed_general_labels
AFTER UPDATE OF sha256 ON images WHEN OLD.sha256 IS NOT NEW.sha256
BEGIN
    DELETE FROM image_tags WHERE image_id=NEW.id AND source='siglip2-general';
    DELETE FROM active_image_specialist WHERE image_id=NEW.id;
END;

DROP VIEW visible_tags;
CREATE VIEW visible_tags AS
SELECT it.* FROM image_tags it
WHERE NOT EXISTS (SELECT 1 FROM hidden_tags h WHERE h.image_id=it.image_id AND h.tag_id=it.tag_id)
AND (it.source!='siglip2-general' OR EXISTS (
    SELECT 1 FROM images i WHERE i.id=it.image_id AND i.image_type='real_life'
))
AND (
    it.source NOT IN ('pixai-v1.0','wd-swinv2-v3')
    OR EXISTS (SELECT 1 FROM extended_tag_kinds k WHERE k.tag_id=it.tag_id AND k.kind='rating')
    OR (
        NOT EXISTS (SELECT 1 FROM images i WHERE i.id=it.image_id AND i.image_type='real_life')
        AND NOT EXISTS (SELECT 1 FROM active_image_specialist a WHERE a.image_id=it.image_id AND a.source!=it.source)
    )
);
