CREATE TABLE organization_reanalysis (
    id INTEGER PRIMARY KEY,
    status TEXT NOT NULL DEFAULT 'pending' CHECK(status IN ('pending','complete','cancelled')),
    review_seconds REAL NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    undone_at TEXT
);
CREATE TABLE organization_reanalysis_items (
    run_id INTEGER NOT NULL REFERENCES organization_reanalysis(id) ON DELETE CASCADE,
    image_id INTEGER NOT NULL REFERENCES images(id) ON DELETE CASCADE,
    digest BLOB NOT NULL,
    initial_state INTEGER NOT NULL,
    review_done INTEGER NOT NULL DEFAULT 0,
    skipped INTEGER NOT NULL DEFAULT 0,
    before_review TEXT CHECK(json_valid(before_review)),
    after_review TEXT CHECK(json_valid(after_review)),
    PRIMARY KEY(run_id,image_id)
) WITHOUT ROWID;
CREATE INDEX organization_reanalysis_pending ON organization_reanalysis_items(run_id,review_done,image_id);
