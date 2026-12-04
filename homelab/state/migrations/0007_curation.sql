-- Phase 6: photo curation (docs/mcp-refactor/08). Review albums, what you
-- kept or removed from them, and every change curation made, for undo.
-- Ids only: Immich keeps the photos, their places and people. Per Immich user
-- (immich_user), since curation is per user.

CREATE TABLE curation_reviews (
    id              TEXT PRIMARY KEY,   -- r-YYYYMMDD-HHMMSS-xxxx
    immich_user     TEXT NOT NULL,
    album_id        TEXT NOT NULL,      -- the real album
    album_name      TEXT NOT NULL,
    review_album_id TEXT NOT NULL,      -- "Review: <album>", private
    rule            TEXT NOT NULL,      -- JSON: the rule that found the candidates
    state           TEXT NOT NULL,      -- open, applied
    created_at      TEXT NOT NULL,
    applied_at      TEXT,
    change_id       TEXT                -- the change set review_apply made
);
CREATE INDEX curation_reviews_album ON curation_reviews (album_id, state);

CREATE TABLE curation_candidates (
    review_id TEXT NOT NULL REFERENCES curation_reviews (id),
    asset_id  TEXT NOT NULL,
    reason    TEXT NOT NULL,            -- why the rule picked it
    PRIMARY KEY (review_id, asset_id)
);

-- A photo you removed from a review album: never proposed for that album again
CREATE TABLE curation_feedback (
    immich_user TEXT NOT NULL,
    album_id    TEXT NOT NULL,
    asset_id    TEXT NOT NULL,
    verdict     TEXT NOT NULL,          -- no
    review_id   TEXT,
    at          TEXT NOT NULL,
    PRIMARY KEY (immich_user, album_id, asset_id)
);

-- What curation added where: undo takes exactly these back out again
CREATE TABLE curation_changes (
    id          TEXT PRIMARY KEY,       -- c-YYYYMMDD-HHMMSS-xxxx
    immich_user TEXT NOT NULL,
    kind        TEXT NOT NULL,          -- album_add
    album_id    TEXT NOT NULL,
    album_name  TEXT NOT NULL,
    assets      TEXT NOT NULL,          -- JSON list of the ids added
    by          TEXT NOT NULL,
    at          TEXT NOT NULL,
    undone_at   TEXT,
    undone_by   TEXT
);
