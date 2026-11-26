CREATE TABLE locations (
    id INTEGER PRIMARY KEY,
    role TEXT NOT NULL CHECK(role IN ('source','destination','pending','retired')),
    path TEXT NOT NULL,
    path_key TEXT NOT NULL,
    lower_key TEXT NOT NULL,
    upper_key TEXT NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('available','disconnected','error')),
    detail TEXT NOT NULL DEFAULT '',
    device TEXT,
    inode TEXT,
    create_on_move INTEGER NOT NULL DEFAULT 0 CHECK(create_on_move IN (0,1))
);
CREATE UNIQUE INDEX active_location_paths ON locations(path_key) WHERE role!='retired';
CREATE UNIQUE INDEX single_destination ON locations(role) WHERE role='destination';

CREATE TABLE location_configuration (
    id INTEGER PRIMARY KEY CHECK(id=1),
    imported INTEGER NOT NULL DEFAULT 0 CHECK(imported IN (0,1))
);
INSERT INTO location_configuration(id) VALUES (1);

CREATE TABLE location_changes (
    id INTEGER PRIMARY KEY,
    location_id INTEGER NOT NULL REFERENCES locations(id),
    old_path TEXT NOT NULL,
    new_path TEXT,
    action TEXT NOT NULL,
    operation_cutoff INTEGER NOT NULL,
    recorded_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

ALTER TABLE images ADD COLUMN location_id INTEGER REFERENCES locations(id) ON DELETE SET NULL;
CREATE INDEX images_by_location ON images(location_id)
    WHERE present=1 AND sha256 IS NOT NULL;
CREATE INDEX image_location_members ON images(location_id,id);

CREATE VIEW image_location_membership AS
SELECT i.id, (
    SELECT l.id FROM locations l
    WHERE l.role!='retired' AND i.path_key>=l.lower_key AND i.path_key<l.upper_key
    ORDER BY CASE l.role WHEN 'destination' THEN 0 WHEN 'source' THEN 1 ELSE 2 END,
             length(l.lower_key) DESC,l.id LIMIT 1
) AS location_id
FROM images i;

CREATE TRIGGER assign_new_image_location AFTER INSERT ON images
BEGIN
    UPDATE images SET location_id=(SELECT location_id FROM image_location_membership WHERE id=NEW.id)
    WHERE id=NEW.id;
END;

CREATE TRIGGER assign_changed_image_location AFTER UPDATE OF path_key ON images
WHEN OLD.path_key IS NOT NEW.path_key
BEGIN
    UPDATE images SET location_id=(SELECT location_id FROM image_location_membership WHERE id=NEW.id)
    WHERE id=NEW.id;
END;

CREATE TABLE classification_actions (
    id INTEGER PRIMARY KEY,
    undone INTEGER NOT NULL DEFAULT 0 CHECK(undone IN (0,1))
);
CREATE TABLE classification_action_items (
    action_id INTEGER NOT NULL REFERENCES classification_actions(id),
    image_id INTEGER NOT NULL REFERENCES images(id) ON DELETE CASCADE,
    digest BLOB NOT NULL,
    assigned INTEGER NOT NULL REFERENCES tags(id),
    previous_tag INTEGER REFERENCES tags(id),
    manual_existed INTEGER NOT NULL,
    was_hidden INTEGER NOT NULL,
    review TEXT,
    PRIMARY KEY(action_id,image_id)
);

CREATE TABLE anime_groups (
    id INTEGER PRIMARY KEY,
    folder TEXT NOT NULL,
    folder_key TEXT NOT NULL UNIQUE
);
CREATE TABLE anime_group_members (
    tag_id INTEGER PRIMARY KEY REFERENCES tags(id) ON DELETE CASCADE,
    group_id INTEGER NOT NULL REFERENCES anime_groups(id) ON DELETE CASCADE
);
CREATE INDEX anime_members_by_group ON anime_group_members(group_id,tag_id);

CREATE VIEW effective_anime_folders AS
SELECT f.tag_id, coalesce(g.folder,f.folder) AS folder, f.folder AS individual
FROM anime_folders f
LEFT JOIN anime_group_members m ON m.tag_id=f.tag_id
LEFT JOIN anime_groups g ON g.id=m.group_id;
