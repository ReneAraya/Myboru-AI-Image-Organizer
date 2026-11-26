CREATE TABLE file_operations (
    id INTEGER PRIMARY KEY,
    kind TEXT NOT NULL CHECK(kind IN ('move','undo','recycle')),
    related_id INTEGER REFERENCES file_operations(id),
    state TEXT NOT NULL CHECK(state IN ('running','complete','cancelled','interrupted')),
    started_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    finished_at TEXT
);
CREATE TABLE file_operation_items (
    operation_id INTEGER NOT NULL REFERENCES file_operations(id),
    image_id INTEGER NOT NULL REFERENCES images(id),
    origin TEXT NOT NULL,
    destination TEXT,
    digest BLOB,
    identity TEXT,
    state TEXT NOT NULL CHECK(state IN ('planned','working','complete','skipped','failed','attention')),
    detail TEXT,
    PRIMARY KEY(operation_id, image_id)
);
CREATE INDEX file_operations_recent ON file_operations(kind, id DESC);
CREATE INDEX file_operation_items_state ON file_operation_items(operation_id, state);
