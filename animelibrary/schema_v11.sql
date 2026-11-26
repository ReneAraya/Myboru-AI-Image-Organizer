-- Recover moved anime only when the user's explicit assignment still matches the file.
UPDATE images AS i SET image_type='digital_art', image_type_source='legacy_corroborated'
WHERE EXISTS (
    SELECT 1 FROM (
        SELECT DISTINCT a.image_id, a.digest FROM organization_jobs j
        JOIN file_operations o ON o.id=j.operation_id AND o.kind='move'
        JOIN file_operation_items m ON m.operation_id=j.operation_id AND m.state='complete'
        JOIN organization_assignments a ON a.image_id=m.image_id AND a.digest=m.digest
        WHERE EXISTS (
            SELECT 1 FROM visible_tags v JOIN organization_anime_map anime ON anime.source_id=v.tag_id
            WHERE v.image_id=a.image_id AND v.tag_id=a.tag_id AND v.source='manual'
        )
    ) AS confirmed WHERE confirmed.image_id=i.id AND confirmed.digest=i.sha256
) AND i.present=1 AND i.image_type='unclassified' AND i.image_type_source IS NULL
AND i.location_id IN (SELECT id FROM locations WHERE role='destination')
AND NOT EXISTS (
    SELECT 1 FROM image_type_predictions p
    WHERE p.image_id=i.id AND p.digest=i.sha256 AND p.status!='error'
);
