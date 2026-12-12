-- Phase 6: movie matches across Plex and Jellyfin (docs/mcp-refactor/08).
--
-- Facts come from providers: media_fix_match applies only a TMDB id that a
-- server's own match search returned for that item within the last hour. The
-- search results are kept here exactly as the server sent them, and the fix
-- sends that same result back.

CREATE TABLE media_candidates (
    item   TEXT NOT NULL,        -- the media_items handle: p<ratingKey> or j<jellyfin id>
    server TEXT NOT NULL,        -- plex | jellyfin
    tmdb   TEXT NOT NULL,
    result TEXT NOT NULL,        -- JSON: the server's search result, as returned
    at     TEXT NOT NULL,
    PRIMARY KEY (item, server, tmdb)
);

-- What the movie tools changed, so a change can be read back and undone:
-- a match (each server's id before and after), labels or collections added.
CREATE TABLE media_changes (
    id        TEXT PRIMARY KEY,  -- m-YYYYMMDD-HHMMSS-xxxx
    kind      TEXT NOT NULL,     -- match | label | collection
    detail    TEXT NOT NULL,     -- JSON
    by        TEXT NOT NULL,
    at        TEXT NOT NULL,
    undone_at TEXT
);
