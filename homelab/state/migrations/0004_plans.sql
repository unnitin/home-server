-- Phase 5: changes that need a person's approval (docs/mcp-refactor/05,
-- "Approvals for T2"). A T2 tool call makes a plan; a person approves or
-- rejects it out of band (`homelab plan approve` on the mini); plan_execute
-- runs it only while it's approved, unexpired, and would still do exactly
-- what was approved.

CREATE TABLE plans (
  id TEXT PRIMARY KEY,                    -- p-20261129-101500-ab12
  tool TEXT NOT NULL,                     -- the T2 tool: service_stop, config_set …
  args TEXT NOT NULL,                     -- JSON: the call's arguments, as given
  bound TEXT NOT NULL,                    -- JSON: exactly what will run (resolved from args)
  bound_hash TEXT NOT NULL,               -- sha256 of tool + bound: execution re-derives and compares
  summary TEXT NOT NULL,
  steps TEXT NOT NULL,                    -- JSON list: what it will do, for the person approving
  effects TEXT,                           -- JSON list: what becomes unavailable or changes
  rollback TEXT,                          -- JSON list: how to undo it
  state TEXT NOT NULL CHECK (state IN
    ('pending', 'approved', 'rejected', 'expired', 'executing', 'executed', 'failed')),
  requested_by TEXT NOT NULL,             -- token name, or cli
  tailscale_user TEXT,                    -- for the record, not auth
  model TEXT,
  created_at TEXT NOT NULL,
  expires_at TEXT NOT NULL,               -- approve and execute before this
  decided_at TEXT,
  decided_by TEXT,                        -- cli on the mini (later: the push channel's identity)
  decision_note TEXT,
  executed_at TEXT,
  executed_by TEXT,
  job_id TEXT,                            -- when it ran as a job
  outcome TEXT,                           -- the execution's summary
  error TEXT
);
CREATE INDEX plans_state ON plans (state, created_at);
