ALTER TABLE route_candidates ADD COLUMN api_profile TEXT NOT NULL DEFAULT '';
ALTER TABLE route_candidates ADD COLUMN request_options_json TEXT NOT NULL DEFAULT '{}';
