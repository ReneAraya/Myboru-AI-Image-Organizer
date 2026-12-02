ALTER TABLE organization_reanalysis ADD COLUMN pixai_session_id INTEGER REFERENCES tag_sessions(id) ON DELETE SET NULL;
ALTER TABLE organization_reanalysis ADD COLUMN pixai_requested INTEGER NOT NULL DEFAULT 0;
ALTER TABLE organization_reanalysis_items ADD COLUMN send_to_pixai INTEGER NOT NULL DEFAULT 0;
ALTER TABLE organization_reanalysis_items ADD COLUMN before_pixai TEXT CHECK(json_valid(before_pixai));
ALTER TABLE organization_reanalysis_items ADD COLUMN after_pixai TEXT CHECK(json_valid(after_pixai));
