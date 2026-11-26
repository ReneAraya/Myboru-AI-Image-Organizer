ALTER TABLE images ADD COLUMN location_detached INTEGER NOT NULL DEFAULT 0 CHECK(location_detached IN (0,1));

DROP TRIGGER assign_changed_image_location;
DROP VIEW image_location_membership;

CREATE VIEW image_location_membership AS
SELECT i.id, (
    SELECT l.id FROM locations l
    WHERE i.location_detached=0 AND i.path_key>=l.lower_key AND i.path_key<l.upper_key
    ORDER BY (l.role='pending'), length(l.lower_key) DESC, (l.role='retired'), l.id DESC LIMIT 1
) AS location_id
FROM images i;

CREATE TRIGGER assign_changed_image_location AFTER UPDATE OF path_key,location_detached ON images
WHEN OLD.path_key IS NOT NEW.path_key OR OLD.location_detached IS NOT NEW.location_detached
BEGIN
    UPDATE images SET location_id=(SELECT location_id FROM image_location_membership WHERE id=NEW.id)
    WHERE id=NEW.id;
END;

UPDATE images SET location_id=(SELECT location_id FROM image_location_membership WHERE id=images.id)
WHERE id IN (
    SELECT i.id FROM locations l JOIN images i ON i.path_key>=l.lower_key AND i.path_key<l.upper_key
    WHERE l.role='retired'
);
