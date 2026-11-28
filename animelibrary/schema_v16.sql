CREATE TABLE face_manual_regions (
    id INTEGER PRIMARY KEY,
    image_id INTEGER NOT NULL REFERENCES images(id) ON DELETE CASCADE,
    digest BLOB NOT NULL CHECK(length(digest)=32),
    x0 REAL NOT NULL, y0 REAL NOT NULL, x1 REAL NOT NULL, y1 REAL NOT NULL,
    face_id INTEGER UNIQUE REFERENCES face_instances(id) ON DELETE CASCADE,
    person_id INTEGER REFERENCES face_people(id) ON DELETE CASCADE,
    active INTEGER NOT NULL DEFAULT 0 CHECK(active IN (0,1)),
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    CHECK(0<=x0 AND x0<x1 AND x1<=1 AND 0<=y0 AND y0<y1 AND y1<=1),
    CHECK((face_id IS NULL) != (person_id IS NULL))
);
CREATE INDEX manual_regions_by_image ON face_manual_regions(image_id,digest) WHERE active=1;
CREATE INDEX manual_regions_by_person ON face_manual_regions(person_id) WHERE active=1 AND person_id IS NOT NULL;

DROP VIEW current_faces;
CREATE VIEW current_faces AS
SELECT f.*,r.image_id,
       CASE WHEN a.id IS NULL THEN r.model ELSE substr(r.model,1,length(r.model)-length('/manual-region')) END AS model,
       r.model_version,r.analyzed_at
FROM face_instances f JOIN face_runs r ON r.id=f.run_id
JOIN images i ON i.id=r.image_id AND i.sha256=r.digest
JOIN locations l ON l.id=i.location_id
LEFT JOIN face_manual_regions a ON a.face_id=f.id
WHERE i.present=1 AND i.location_detached=0 AND l.status='available'
  AND l.role IN ('source','destination') AND coalesce(a.active,1)=1;

CREATE VIEW current_face_regions AS
SELECT a.* FROM face_manual_regions a
JOIN images i ON i.id=a.image_id AND i.sha256=a.digest
JOIN locations l ON l.id=i.location_id
WHERE a.active=1 AND i.present=1 AND i.location_detached=0 AND l.status='available'
  AND l.role IN ('source','destination');

CREATE VIEW image_visible_people AS
SELECT image_id,person_id FROM face_visible_people
UNION
SELECT image_id,person_id FROM current_face_regions WHERE person_id IS NOT NULL;
