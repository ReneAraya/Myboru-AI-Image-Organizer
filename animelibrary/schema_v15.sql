ALTER TABLE face_people ADD COLUMN auto_enabled INTEGER NOT NULL DEFAULT 1 CHECK(auto_enabled IN (0,1));
ALTER TABLE face_instances ADD COLUMN pixels REAL CHECK(pixels>=0);
ALTER TABLE face_runs ADD COLUMN detection_ms REAL;
ALTER TABLE face_runs ADD COLUMN extraction_ms REAL;
ALTER TABLE face_runs ADD COLUMN comparison_ms REAL;
ALTER TABLE face_runs ADD COLUMN elapsed_ms REAL;

CREATE TABLE face_matches (
    face_id INTEGER PRIMARY KEY REFERENCES face_instances(id) ON DELETE CASCADE,
    person_id INTEGER NOT NULL REFERENCES face_people(id) ON DELETE CASCADE,
    state TEXT NOT NULL CHECK(state IN ('auto','review','rejected')),
    original_state TEXT NOT NULL CHECK(original_state IN ('auto','review')),
    similarity REAL NOT NULL CHECK(similarity BETWEEN -1 AND 1),
    supporting REAL CHECK(supporting BETWEEN -1 AND 1),
    rival REAL CHECK(rival BETWEEN -1 AND 1),
    policy TEXT NOT NULL
);
CREATE INDEX face_matches_person ON face_matches(person_id,state,face_id);

CREATE TABLE face_buckets (
    face_id INTEGER NOT NULL REFERENCES face_instances(id) ON DELETE CASCADE,
    model TEXT NOT NULL,
    model_version TEXT NOT NULL,
    band INTEGER NOT NULL,
    bucket INTEGER NOT NULL,
    PRIMARY KEY(face_id,band)
) WITHOUT ROWID;
CREATE TABLE face_indexed_models (
    model TEXT NOT NULL,
    model_version TEXT NOT NULL,
    PRIMARY KEY(model,model_version)
) WITHOUT ROWID;
CREATE INDEX face_runs_model ON face_runs(model,model_version,id);
CREATE INDEX face_groups_model ON face_groups(model,model_version,id);
CREATE INDEX face_buckets_lookup ON face_buckets(model,model_version,band,bucket,face_id);

CREATE TABLE face_undo (
    id INTEGER PRIMARY KEY,
    title TEXT NOT NULL,
    changes TEXT NOT NULL,
    restored_at TEXT,
    changed_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE face_erasure_log (
    id INTEGER PRIMARY KEY,
    faces_removed INTEGER NOT NULL,
    erased_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE VIEW face_visible_people AS
SELECT f.id AS face_id,f.image_id,f.person_id,0 AS automatic FROM current_faces f
WHERE f.person_id IS NOT NULL
UNION ALL
SELECT f.id,f.image_id,m.person_id,1 FROM face_matches m
JOIN current_faces f ON f.id=m.face_id
WHERE m.state='auto' AND f.person_id IS NULL;
