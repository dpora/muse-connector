-- mp-bridge job queue (Cloudflare D1 / SQLite).
-- Run once: wrangler d1 execute mp-bridge --remote --file=schema.sql
-- or paste into the D1 console in the Cloudflare dashboard.

CREATE TABLE IF NOT EXISTS jobs (
  id          TEXT PRIMARY KEY,                 -- random UUID
  status      TEXT NOT NULL CHECK (status IN ('queued', 'running', 'done', 'failed', 'expired')),
  params      TEXT NOT NULL,                    -- validated job JSON
  created_at  INTEGER NOT NULL,                 -- unix seconds
  offered_at  INTEGER,                          -- last time the poll endpoint handed it out
  lease_until INTEGER,                          -- a claimed job is re-offered after this
  attempts    INTEGER NOT NULL DEFAULT 0,       -- claims so far
  result      TEXT,                             -- facebook-cli JSON when done
  error       TEXT,                             -- reason when failed or expired
  finished_at INTEGER
);

CREATE INDEX IF NOT EXISTS jobs_status_created ON jobs (status, created_at);
CREATE INDEX IF NOT EXISTS jobs_created ON jobs (created_at);
