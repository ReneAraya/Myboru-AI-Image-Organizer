CREATE TABLE organization_franchise_links (
    member_id INTEGER NOT NULL REFERENCES tags(id) ON DELETE CASCADE,
    franchise_id INTEGER NOT NULL REFERENCES tags(id) ON DELETE CASCADE,
    kind TEXT NOT NULL CHECK(kind IN ('anime','character')),
    CHECK(member_id != franchise_id),
    PRIMARY KEY(member_id, franchise_id)
) WITHOUT ROWID;
CREATE UNIQUE INDEX franchise_of_work ON organization_franchise_links(member_id) WHERE kind='anime';
CREATE INDEX franchise_members ON organization_franchise_links(franchise_id);
CREATE INDEX franchise_organized_items ON file_operation_items(image_id,digest,destination,operation_id)
    WHERE state='complete' AND destination IS NOT NULL;

CREATE VIEW organization_franchise_map AS
SELECT m.source_id, m.canonical_id, coalesce(direct.franchise_id, linked.franchise_id, m.canonical_id) AS franchise_id
FROM organization_anime_map m
LEFT JOIN organization_franchise_links direct ON direct.member_id=m.source_id AND direct.kind='anime'
LEFT JOIN organization_franchise_links linked ON linked.member_id=m.canonical_id AND linked.kind='anime';

CREATE TEMP TABLE initial_franchises(kind, member, franchise);
INSERT INTO initial_franchises VALUES
    ('anime','naruto_(series)','naruto'),
    ('anime','naruto_(classic)','naruto'),
    ('anime','naruto_shippuden','naruto'),
    ('anime','naruto_shippuuden','naruto'),
    ('anime','boruto','naruto'),
    ('anime','boruto_(series)','naruto'),
    ('anime','boruto:_naruto_next_generations','naruto'),
    ('anime','boruto:_two_blue_vortex','naruto'),
    ('anime','dragon_ball_(classic)','dragon_ball'),
    ('anime','dragon_ball_z','dragon_ball'),
    ('anime','dragon_ball_super','dragon_ball'),
    ('character','uzumaki_naruto','naruto'),
    ('character','naruto_uzumaki','naruto'),
    ('character','uzumaki_boruto','naruto'),
    ('character','uchiha_sasuke','naruto'),
    ('character','haruno_sakura','naruto'),
    ('character','son_goku','dragon_ball'),
    ('character','vegeta','dragon_ball'),
    ('character','monkey_d._luffy','one_piece');
INSERT OR IGNORE INTO tags(kind,name)
SELECT kind,normalized_tag(member) FROM initial_franchises
UNION SELECT 'anime',normalized_tag(franchise) FROM initial_franchises;
INSERT OR IGNORE INTO tag_names(name_key,tag_id)
SELECT t.name,t.id FROM tags t WHERE EXISTS (
    SELECT 1 FROM initial_franchises f WHERE (f.kind=t.kind AND normalized_tag(f.member)=t.name)
    OR (t.kind='anime' AND normalized_tag(f.franchise)=t.name)
);
INSERT OR IGNORE INTO organization_franchise_links
SELECT m.id,f.id,s.kind FROM initial_franchises s
JOIN tags m ON m.kind=s.kind AND m.name=normalized_tag(s.member)
JOIN tags f ON f.kind='anime' AND f.name=normalized_tag(s.franchise);
DROP TABLE initial_franchises;
