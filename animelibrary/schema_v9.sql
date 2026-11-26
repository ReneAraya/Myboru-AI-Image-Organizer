ALTER TABLE images ADD COLUMN image_type TEXT NOT NULL DEFAULT 'unclassified'
    CHECK(image_type IN ('digital_art','real_life','unclassified'));
ALTER TABLE images ADD COLUMN image_type_source TEXT
    CHECK(image_type_source IN ('manual','legacy_corroborated'));

-- Require an explicit anime assignment and matching, current PixAI evidence.
UPDATE images AS i SET image_type='digital_art', image_type_source='legacy_corroborated'
WHERE i.id IN (
    SELECT a.image_id FROM organization_assignments a
    JOIN images existing ON existing.id=a.image_id AND existing.sha256=a.digest
    JOIN pixai_inference p ON p.image_id=a.image_id AND p.digest=a.digest
        AND p.state='done' AND p.uncertain=0
    JOIN organization_anime_map assigned ON assigned.source_id=a.tag_id
    JOIN organization_settings cfg ON cfg.singleton=1
    WHERE EXISTS (
        SELECT 1 FROM visible_tags v
        WHERE v.image_id=a.image_id AND v.tag_id=a.tag_id AND v.source='manual'
    ) AND EXISTS (
        SELECT 1 FROM visible_tags v JOIN organization_anime_map m ON m.source_id=v.tag_id
        WHERE v.image_id=a.image_id AND v.source='pixai-v1.0'
            AND m.canonical_id=assigned.canonical_id AND v.confidence>=cfg.confidence
    ) AND NOT EXISTS (
        SELECT 1 FROM visible_tags v JOIN organization_anime_map m ON m.source_id=v.tag_id
        WHERE v.image_id=a.image_id AND v.source='pixai-v1.0'
            AND m.canonical_id!=assigned.canonical_id AND v.confidence>=cfg.candidate
    ) AND NOT EXISTS (
        SELECT 1 FROM visible_tags v JOIN tags t ON t.id=v.tag_id
        JOIN tag_names n ON n.tag_id=t.id
        WHERE v.image_id=a.image_id AND t.kind='visual' AND n.name_key='crossover'
            AND v.source IN ('manual','pixai-v1.0')
    )
);
CREATE INDEX images_profile_location ON images(image_type,location_id,id)
    WHERE present=1 AND sha256 IS NOT NULL;

CREATE TRIGGER clear_replaced_inferred_image_type
AFTER UPDATE OF sha256 ON images
WHEN OLD.sha256 IS NOT NEW.sha256 AND NEW.image_type_source='legacy_corroborated'
BEGIN
    UPDATE images SET image_type='unclassified', image_type_source=NULL WHERE id=NEW.id;
END;
