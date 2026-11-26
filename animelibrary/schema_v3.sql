CREATE TABLE extended_tag_kinds (
    tag_id INTEGER PRIMARY KEY REFERENCES tags(id) ON DELETE CASCADE,
    kind TEXT NOT NULL CHECK(kind IN ('style','meta','rating')),
    name TEXT NOT NULL
);
CREATE VIEW tag_catalog AS
SELECT t.id, COALESCE(e.kind, t.kind) AS kind, COALESCE(e.name, t.name) AS name
FROM tags t LEFT JOIN extended_tag_kinds e ON e.tag_id = t.id;

CREATE TABLE pixai_inference (
    image_id INTEGER PRIMARY KEY REFERENCES images(id) ON DELETE CASCADE,
    digest BLOB NOT NULL,
    model_key TEXT NOT NULL,
    state TEXT NOT NULL CHECK(state IN ('done', 'error')),
    uncertain INTEGER NOT NULL CHECK(uncertain IN (0, 1)),
    message TEXT
);

ALTER TABLE tag_sessions ADD COLUMN model_source TEXT NOT NULL DEFAULT 'wd-swinv2-v3';
CREATE INDEX tag_sessions_by_model ON tag_sessions(model_source, id);

CREATE TABLE tag_provenance (
    image_id INTEGER NOT NULL,
    tag_id INTEGER NOT NULL,
    source TEXT NOT NULL,
    model_version TEXT NOT NULL,
    generated_at TEXT,
    PRIMARY KEY(image_id, tag_id, source),
    FOREIGN KEY(image_id, tag_id, source) REFERENCES image_tags(image_id, tag_id, source)
        ON DELETE CASCADE
);
INSERT INTO tag_provenance(image_id, tag_id, source, model_version)
SELECT image_id, tag_id, source, 'v3' FROM image_tags WHERE source = 'wd-swinv2-v3';

CREATE TRIGGER clear_changed_pixai_labels
AFTER UPDATE OF sha256 ON images
WHEN OLD.sha256 IS NOT NEW.sha256
BEGIN
    DELETE FROM image_tags WHERE image_id = NEW.id AND source = 'pixai-v1.0';
    DELETE FROM pixai_inference WHERE image_id = NEW.id;
END;

CREATE TABLE comparisons (
    id INTEGER PRIMARY KEY,
    started_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    state TEXT NOT NULL CHECK(state IN ('running','complete','cancelled','interrupted')),
    models TEXT NOT NULL
);

CREATE TABLE comparison_samples (
    run_id INTEGER NOT NULL REFERENCES comparisons(id) ON DELETE CASCADE,
    position INTEGER NOT NULL,
    path TEXT NOT NULL,
    digest BLOB,
    PRIMARY KEY(run_id, position)
);

CREATE TABLE comparison_results (
    run_id INTEGER NOT NULL,
    position INTEGER NOT NULL,
    source TEXT NOT NULL,
    model_version TEXT NOT NULL,
    model_key TEXT,
    device TEXT,
    elapsed_ms REAL,
    peak_vram_bytes INTEGER,
    predictions TEXT,
    error TEXT,
    PRIMARY KEY(run_id, position, source),
    FOREIGN KEY(run_id, position) REFERENCES comparison_samples(run_id, position) ON DELETE CASCADE
);

CREATE TABLE comparison_references (
    run_id INTEGER NOT NULL,
    position INTEGER NOT NULL,
    kind TEXT NOT NULL,
    tags TEXT NOT NULL,
    confirmed_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY(run_id, position, kind),
    FOREIGN KEY(run_id, position) REFERENCES comparison_samples(run_id, position) ON DELETE CASCADE
);
