-- Phase 5: approval by text message (docs/mcp-refactor/05, "Approvals for T2").
-- When a plan is made and a recipient is set (`homelab notify setup`), the
-- server texts a 6-digit code for that plan over iMessage. The code, typed into
-- the harness or carried by the text's link to /approve/<id>, approves or
-- rejects the plan. Only a hash of it is kept, and 5 wrong codes reject the plan.

ALTER TABLE plans ADD COLUMN code_hash TEXT;                       -- sha256 of id:code; NULL when no text went
ALTER TABLE plans ADD COLUMN code_tries INTEGER NOT NULL DEFAULT 0; -- wrong codes so far
ALTER TABLE plans ADD COLUMN notified TEXT;                        -- imessage, or why no text went
