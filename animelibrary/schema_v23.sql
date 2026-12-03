DROP VIEW organization_franchise_map;
CREATE VIEW organization_franchise_map AS
SELECT m.source_id, m.canonical_id,
       coalesce(direct.franchise_id, CASE WHEN EXISTS (
           SELECT 1 FROM organization_franchise_links root WHERE root.franchise_id=m.source_id
       ) THEN m.source_id END, linked.franchise_id, m.canonical_id) AS franchise_id
FROM organization_anime_map m
LEFT JOIN organization_franchise_links direct ON direct.member_id=m.source_id AND direct.kind='anime'
LEFT JOIN organization_franchise_links linked ON linked.member_id=m.canonical_id AND linked.kind='anime';
