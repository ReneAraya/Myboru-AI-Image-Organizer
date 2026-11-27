CREATE TABLE face_runs (
    id INTEGER PRIMARY KEY,
    image_id INTEGER NOT NULL REFERENCES images(id) ON DELETE CASCADE,
    digest BLOB NOT NULL CHECK(length(digest)=32),
    model TEXT NOT NULL,
    model_version TEXT NOT NULL,
    device TEXT NOT NULL,
    analyzed_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE(image_id, digest, model, model_version)
);

CREATE TABLE face_people (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL CHECK(length(trim(name))>0),
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE face_groups (
    id INTEGER PRIMARY KEY,
    model TEXT NOT NULL,
    model_version TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE face_instances (
    id INTEGER PRIMARY KEY,
    run_id INTEGER NOT NULL REFERENCES face_runs(id) ON DELETE CASCADE,
    ordinal INTEGER NOT NULL CHECK(ordinal>=0),
    x0 REAL NOT NULL, y0 REAL NOT NULL, x1 REAL NOT NULL, y1 REAL NOT NULL,
    confidence REAL NOT NULL CHECK(confidence BETWEEN 0 AND 1),
    embedding BLOB NOT NULL CHECK(length(embedding)>0 AND length(embedding)%4=0),
    group_id INTEGER REFERENCES face_groups(id),
    person_id INTEGER REFERENCES face_people(id),
    review TEXT NOT NULL DEFAULT 'pending' CHECK(review IN ('pending','proposed','confirmed')),
    CHECK(0<=x0 AND x0<x1 AND x1<=1 AND 0<=y0 AND y0<y1 AND y1<=1),
    CHECK((review='confirmed')=(person_id IS NOT NULL)),
    CHECK(review!='proposed' OR group_id IS NOT NULL),
    UNIQUE(run_id, ordinal)
);

CREATE INDEX face_instances_group ON face_instances(group_id);
CREATE INDEX face_instances_person ON face_instances(person_id);

CREATE TABLE face_group_evidence (
    face_id INTEGER NOT NULL REFERENCES face_instances(id) ON DELETE CASCADE,
    group_id INTEGER NOT NULL REFERENCES face_groups(id),
    weakest REAL NOT NULL CHECK(weakest BETWEEN -1 AND 1),
    strongest REAL NOT NULL CHECK(strongest BETWEEN weakest AND 1),
    PRIMARY KEY(face_id, group_id)
) WITHOUT ROWID;

CREATE TABLE face_history (
    id INTEGER PRIMARY KEY,
    face_id INTEGER REFERENCES face_instances(id) ON DELETE SET NULL,
    person_before INTEGER REFERENCES face_people(id),
    person_after INTEGER REFERENCES face_people(id),
    group_before INTEGER REFERENCES face_groups(id),
    group_after INTEGER REFERENCES face_groups(id),
    name_before TEXT,
    name_after TEXT,
    action TEXT NOT NULL CHECK(action IN ('create_person','rename_person','assign_person','move_face')),
    changed_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE VIEW current_faces AS
SELECT f.*, r.image_id, r.model, r.model_version, r.analyzed_at
FROM face_instances f JOIN face_runs r ON r.id=f.run_id
JOIN images i ON i.id=r.image_id AND i.sha256=r.digest
JOIN locations l ON l.id=i.location_id
WHERE i.present=1 AND i.location_detached=0 AND l.status='available'
  AND l.role IN ('source','destination');
