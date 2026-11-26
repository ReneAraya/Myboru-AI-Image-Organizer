CREATE TABLE tag_names (
    name_key TEXT NOT NULL,
    tag_id INTEGER NOT NULL REFERENCES tags(id) ON DELETE CASCADE,
    PRIMARY KEY(name_key, tag_id)
) WITHOUT ROWID;
INSERT INTO tag_names(name_key, tag_id) SELECT normalized_tag(name), id FROM tags;
CREATE INDEX tag_names_by_tag ON tag_names(tag_id, name_key);
CREATE INDEX image_tags_by_tag ON image_tags(tag_id, image_id, source);

CREATE TABLE hidden_tags (
    image_id INTEGER NOT NULL REFERENCES images(id) ON DELETE CASCADE,
    tag_id INTEGER NOT NULL REFERENCES tags(id) ON DELETE CASCADE,
    PRIMARY KEY(image_id, tag_id)
) WITHOUT ROWID;

CREATE VIEW visible_tags AS
SELECT it.* FROM image_tags it
WHERE NOT EXISTS (SELECT 1 FROM hidden_tags h
                  WHERE h.image_id = it.image_id AND h.tag_id = it.tag_id);

CREATE TABLE tag_inference (
    image_id INTEGER PRIMARY KEY REFERENCES images(id) ON DELETE CASCADE,
    digest BLOB NOT NULL,
    model_key TEXT NOT NULL,
    state TEXT NOT NULL CHECK(state IN ('done', 'error')),
    uncertain INTEGER NOT NULL CHECK(uncertain IN (0, 1)),
    message TEXT
);
CREATE TABLE tag_reviews (
    image_id INTEGER PRIMARY KEY REFERENCES images(id) ON DELETE CASCADE,
    digest BLOB NOT NULL,
    reviewed INTEGER NOT NULL CHECK(reviewed IN (0, 1))
);
CREATE TABLE tag_sessions (
    id INTEGER PRIMARY KEY,
    status TEXT NOT NULL CHECK(status IN ('running','paused','cancelled','interrupted','complete')),
    model_key TEXT NOT NULL,
    max_id INTEGER NOT NULL,
    last_id INTEGER NOT NULL DEFAULT 0,
    total INTEGER NOT NULL,
    processed INTEGER NOT NULL DEFAULT 0,
    errors INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE tag_errors (
    session_id INTEGER NOT NULL REFERENCES tag_sessions(id),
    image_id INTEGER NOT NULL REFERENCES images(id),
    message TEXT NOT NULL,
    PRIMARY KEY(session_id, image_id)
);

CREATE TRIGGER clear_changed_image_labels
AFTER UPDATE OF sha256 ON images
WHEN OLD.sha256 IS NOT NEW.sha256
BEGIN
    DELETE FROM image_tags WHERE image_id = NEW.id AND source = 'wd-swinv2-v3';
    DELETE FROM tag_inference WHERE image_id = NEW.id;
    DELETE FROM tag_reviews WHERE image_id = NEW.id;
END;

CREATE INDEX library_name ON images(name COLLATE NOCASE, id)
    WHERE present = 1 AND sha256 IS NOT NULL;
CREATE INDEX library_date ON images(COALESCE(modified_ns, 0), id)
    WHERE present = 1 AND sha256 IS NOT NULL;
CREATE INDEX library_resolution ON images(COALESCE(width * height, 0), id)
    WHERE present = 1 AND sha256 IS NOT NULL;
CREATE INDEX library_size ON images(COALESCE(size, 0), id)
    WHERE present = 1 AND sha256 IS NOT NULL;
