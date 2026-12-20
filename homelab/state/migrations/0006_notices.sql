-- Phase 5: the daily update offer (homelab/update_offers.py). What it has
-- already texted you that isn't a plan, so a notice goes once: a new Immich
-- major version, which is never offered as an update.

CREATE TABLE notices (
    key     TEXT PRIMARY KEY,  -- e.g. immich-major-3
    sent_at TEXT NOT NULL,     -- UTC, ISO 8601
    detail  TEXT               -- what was said, without the recipient
);
