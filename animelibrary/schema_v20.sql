CREATE TABLE organization_franchise_changes (
    id INTEGER PRIMARY KEY,
    changes TEXT NOT NULL CHECK(json_valid(changes)),
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    undone_at TEXT
);
