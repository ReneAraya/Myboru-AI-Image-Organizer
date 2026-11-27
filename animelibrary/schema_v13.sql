CREATE TABLE tag_removals (
    id INTEGER PRIMARY KEY,
    removed_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    restored_at TEXT
);

CREATE TABLE tag_removal_items (
    removal_id INTEGER NOT NULL REFERENCES tag_removals(id) ON DELETE CASCADE,
    image_id INTEGER NOT NULL REFERENCES images(id) ON DELETE CASCADE,
    digest BLOB NOT NULL CHECK(length(digest)=32),
    tag_id INTEGER NOT NULL REFERENCES tags(id) ON DELETE CASCADE,
    source TEXT NOT NULL CHECK(source IN ('siglip2-general','pixai-v1.0','wd-swinv2-v3')),
    confidence REAL,
    model_version TEXT,
    generated_at TEXT,
    PRIMARY KEY(removal_id,image_id,tag_id,source)
) WITHOUT ROWID;
