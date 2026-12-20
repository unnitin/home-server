-- Phase 6: saved photo rules and the nightly engine (docs/mcp-refactor/08).
-- A rule is saved only through an approved plan (curation_rule_save), and
-- every version is kept: the newest for an album is the active one. They live
-- here rather than in config/curation.yaml: the mini's runtime Python has no
-- YAML parser, and the rules hold people's and album names (never committed).

CREATE TABLE curation_rules (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    immich_user TEXT NOT NULL,
    album_id    TEXT NOT NULL,
    album_name  TEXT NOT NULL,
    rule        TEXT,                  -- JSON (review.Rule); NULL: the rule was removed
    auto_apply  INTEGER NOT NULL DEFAULT 0,
    active      INTEGER NOT NULL DEFAULT 1,
    saved_by    TEXT NOT NULL,
    saved_at    TEXT NOT NULL
);
CREATE INDEX curation_rules_active ON curation_rules (immich_user, album_id, active);

-- One row per album per run of `homelab curate run`
CREATE TABLE curation_runs (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    immich_user TEXT NOT NULL,
    album_id    TEXT NOT NULL,
    at          TEXT NOT NULL,
    added       INTEGER NOT NULL DEFAULT 0,   -- straight into the album (auto_apply)
    proposed    INTEGER NOT NULL DEFAULT 0,   -- into its review album
    note        TEXT
);
