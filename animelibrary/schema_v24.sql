CREATE TABLE IF NOT EXISTS file_operation_preparations (
    operation_id INTEGER PRIMARY KEY REFERENCES file_operations(id) ON DELETE CASCADE
);
CREATE TABLE IF NOT EXISTS file_real_destinations (
    operation_id INTEGER PRIMARY KEY REFERENCES file_operations(id) ON DELETE CASCADE,
    location_id INTEGER NOT NULL
);
