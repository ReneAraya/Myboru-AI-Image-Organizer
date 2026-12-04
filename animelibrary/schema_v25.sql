CREATE TABLE IF NOT EXISTS threshold_profiles (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    name_key TEXT NOT NULL UNIQUE,
    rules TEXT NOT NULL CHECK(json_valid(rules))
);
CREATE TABLE IF NOT EXISTS active_threshold_profile (
    singleton INTEGER PRIMARY KEY CHECK(singleton=1),
    profile_id INTEGER NOT NULL REFERENCES threshold_profiles(id)
);
