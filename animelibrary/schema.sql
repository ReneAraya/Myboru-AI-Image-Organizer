CREATE TABLE IF NOT EXISTS scans (
    id INTEGER PRIMARY KEY,
    roots TEXT NOT NULL,
    status TEXT NOT NULL CHECK(status IN
        ('running','cancelled','interrupted','incomplete','complete','abandoned')),
    started_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    finished_at TEXT,
    found INTEGER NOT NULL DEFAULT 0,
    indexed INTEGER NOT NULL DEFAULT 0,
    duplicates INTEGER NOT NULL DEFAULT 0,
    errors INTEGER NOT NULL DEFAULT 0,
    queued INTEGER NOT NULL DEFAULT 0,
    visited INTEGER NOT NULL DEFAULT 0,
    failed INTEGER NOT NULL DEFAULT 0,
    missing INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS scan_directories (
    id INTEGER PRIMARY KEY,
    scan_id INTEGER NOT NULL REFERENCES scans(id),
    path_key TEXT NOT NULL,
    path TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending' CHECK(status IN ('pending','done','failed')),
    UNIQUE(scan_id, path_key)
);
CREATE INDEX IF NOT EXISTS scan_directory_queue ON scan_directories(scan_id, status, id);

CREATE TABLE IF NOT EXISTS images (
    id INTEGER PRIMARY KEY,
    path_key TEXT NOT NULL UNIQUE,
    path TEXT NOT NULL,
    name TEXT NOT NULL,
    directory TEXT NOT NULL,
    extension TEXT NOT NULL,
    size INTEGER,
    modified_ns INTEGER,
    created_ns INTEGER,
    changed_ns INTEGER,
    device TEXT,
    inode TEXT,
    format TEXT,
    width INTEGER,
    height INTEGER,
    sha256 BLOB CHECK(sha256 IS NULL OR length(sha256) = 32),
    header_error TEXT,
    seen_run INTEGER NOT NULL REFERENCES scans(id),
    present INTEGER NOT NULL DEFAULT 1 CHECK(present IN (0,1))
);
CREATE INDEX IF NOT EXISTS images_live_hash ON images(sha256, size)
    WHERE present = 1 AND sha256 IS NOT NULL;
CREATE INDEX IF NOT EXISTS images_seen_hash ON images(seen_run, sha256)
    WHERE sha256 IS NOT NULL;

CREATE TABLE IF NOT EXISTS scan_errors (
    id INTEGER PRIMARY KEY,
    scan_id INTEGER NOT NULL REFERENCES scans(id),
    path_key TEXT NOT NULL,
    path TEXT NOT NULL,
    kind TEXT NOT NULL,
    message TEXT NOT NULL,
    recorded_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE(scan_id, path_key, kind)
);
CREATE INDEX IF NOT EXISTS scan_errors_recent ON scan_errors(scan_id, id);

CREATE TABLE IF NOT EXISTS tags (
    id INTEGER PRIMARY KEY,
    kind TEXT NOT NULL CHECK(kind IN ('anime','character','visual')),
    name TEXT NOT NULL,
    UNIQUE(kind, name)
);
CREATE TABLE IF NOT EXISTS image_tags (
    image_id INTEGER NOT NULL REFERENCES images(id) ON DELETE CASCADE,
    tag_id INTEGER NOT NULL REFERENCES tags(id) ON DELETE CASCADE,
    source TEXT NOT NULL,
    confidence REAL CHECK(confidence IS NULL OR confidence BETWEEN 0 AND 1),
    PRIMARY KEY (image_id, tag_id, source)
);
