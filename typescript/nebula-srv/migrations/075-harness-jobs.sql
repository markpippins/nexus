-- 075-harness-jobs.sql
--
-- Durable record of harness runs.
--
-- harness-srv kept its job registry in a process-local Map (`jobs` in
-- src/app.ts) capped at 300 entries. A campaign that wanted to cite the run
-- behind a verdict could only do so while the process lived: after a restart
-- the job id was gone, and there was no endpoint that listed jobs at all.
-- The 2026-12-14 stalled-plan campaign hit exactly that: three harness calls
-- produced verdicts whose job ids could not be recovered.
--
-- This table is the durable half. harness-srv writes one row when a job is
-- registered and updates it when the job reaches a terminal state, so the
-- (job_id, role, model) triple survives a restart and can be queried later.
--
-- Schema choice: `nebula`, not a new `harness` schema. The CI bootstrap
-- snapshot (sql/ci-bootstrap/refresh.sh) dumps a fixed schema list, and a new
-- schema would need that list, the snapshot prelude and a regeneration in the
-- same change (bin/tests/test_ci_snapshot_schema_coverage.py). `nebula` is
-- already in the list and is where the service's other records live.
--
-- The write is fail-soft in the service: a missing table or a database
-- outage must not stop a run. That makes deploy order safe — apply this
-- migration, then restart harness-srv.
--
-- `state` is text, not an enum: the service's states are a TypeScript union
-- (accepted | running | completed | failed | timed_out | cancelled) and a new
-- state must not need a migration.

BEGIN;

CREATE TABLE IF NOT EXISTS nebula.harness_jobs (
  job_id      text PRIMARY KEY,
  role        text NOT NULL,
  model       text,
  model_used  text,
  harness_id  text,
  state       text NOT NULL,
  exit_code   integer,
  duration_ms integer,
  prompt_file text,
  started_at  timestamptz NOT NULL,
  finished_at timestamptz,
  updated_at  timestamptz NOT NULL DEFAULT now()
);

-- Newest-first listing for GET /jobs, and the per-role view a campaign uses
-- to find "the architect run for plan X".
CREATE INDEX IF NOT EXISTS harness_jobs_started_at_idx
  ON nebula.harness_jobs (started_at DESC);

CREATE INDEX IF NOT EXISTS harness_jobs_role_started_idx
  ON nebula.harness_jobs (role, started_at DESC);

COMMIT;
