/**
 * job-registry.ts — durable record of harness runs.
 *
 * The in-memory `jobs` Map in app.ts is the live view: status, partial output,
 * SSE replay. It is capped at 300 entries and dies with the process, so it
 * cannot answer "which run produced this verdict?" after a restart. This module
 * writes the same identity (job id, role, model) to `nebula.harness_jobs` and
 * reads it back for GET /jobs.
 *
 * Two rules shape the code:
 *
 * 1. A registry write must never fail a run. The harness exists to run agents;
 *    a database hiccup must not turn a working run into a failed one. The
 *    `safe*` wrappers log failures without changing the execution verdict.
 * 2. The SQL is exported and the query function is injectable, so the tests
 *    pin the exact statements and parameters without a database.
 */

import { pool } from "./db.js";

export interface JobRecord {
  job_id: string;
  role: string;
  model: string | null;
  model_used: string | null;
  harness_id: string | null;
  state: string;
  exit_code: number | null;
  duration_ms: number | null;
  prompt_file: string | null;
  started_at: string;
  finished_at: string | null;
}

export interface JobStartRecord {
  job_id: string;
  role: string;
  model: string | null;
  harness_id: string | null;
  prompt_file: string | null;
  started_at: string;
}

export interface JobFinishRecord {
  job_id: string;
  state: string;
  model_used: string | null;
  exit_code: number | null;
  duration_ms: number | null;
  finished_at: string;
}

/** Minimal query surface, so tests can pass a fake. */
export type QueryFn = (
  text: string,
  values?: unknown[]
) => Promise<{ rows: any[] }>;

const defaultQuery: QueryFn = (text, values) => pool.query(text, values as any[]);

export const DEFAULT_LIST_LIMIT = 50;
export const MAX_LIST_LIMIT = 200;

/**
 * Insert on start, and only on start.
 *
 * `WHERE NOT EXISTS` makes a retried registration idempotent: the same job id
 * never produces two rows, and a second call never resets a row that already
 * reached a terminal state back to "accepted". The primary key is the real
 * guarantee; this clause only keeps the retry quiet.
 *
 * Deliberately NOT `ON CONFLICT (job_id) DO UPDATE`: the arbiter form needs
 * Postgres to infer the unique index, and bin/tests/test_on_conflict_arbiter.py
 * audits every such clause against the CI bootstrap snapshot, which does not
 * carry this table until the migration is applied. A plain INSERT has no
 * arbiter to infer, so the guard has nothing to pin and nothing to retire.
 */
export const UPSERT_JOB_SQL = `
  INSERT INTO nebula.harness_jobs
    (job_id, role, model, harness_id, prompt_file, state, started_at, updated_at)
  SELECT $1, $2, $3, $4, $5, 'accepted', $6::timestamptz, now()
  WHERE NOT EXISTS (SELECT 1 FROM nebula.harness_jobs WHERE job_id = $1)
`;

/**
 * Terminal update. Only the finish fields move; identity columns stay as the
 * start wrote them. A missing row (start write lost to an outage) is not an
 * error here — the start is retried by the next run, and inventing a row with
 * no start time would be worse than a gap.
 */
export const FINISH_JOB_SQL = `
  UPDATE nebula.harness_jobs SET
    state       = $2,
    model_used  = $3,
    exit_code   = $4,
    duration_ms = $5,
    finished_at = $6::timestamptz,
    updated_at  = now()
  WHERE job_id = $1 AND state IN ('accepted', 'running')
`;

export const LIST_JOBS_SQL = `
  SELECT job_id, role, model, model_used, harness_id, state, exit_code,
         duration_ms, prompt_file, started_at, finished_at
  FROM nebula.harness_jobs
  WHERE ($1::text IS NULL OR role = $1)
  ORDER BY started_at DESC
  LIMIT $2
`;

/** Clamp a caller-supplied limit into [1, MAX_LIST_LIMIT]. */
export function clampLimit(value: unknown): number {
  const n = Number(value);
  if (!Number.isFinite(n) || n <= 0) return DEFAULT_LIST_LIMIT;
  return Math.min(Math.floor(n), MAX_LIST_LIMIT);
}

export async function recordJobStart(
  rec: JobStartRecord,
  query: QueryFn = defaultQuery
): Promise<void> {
  await query(UPSERT_JOB_SQL, [
    rec.job_id,
    rec.role,
    rec.model,
    rec.harness_id,
    rec.prompt_file,
    rec.started_at,
  ]);
}

export async function recordJobFinish(
  rec: JobFinishRecord,
  query: QueryFn = defaultQuery
): Promise<void> {
  await query(FINISH_JOB_SQL, [
    rec.job_id,
    rec.state,
    rec.model_used,
    rec.exit_code,
    rec.duration_ms,
    rec.finished_at,
  ]);
}

export async function listJobs(
  opts: { limit?: unknown; role?: string | null } = {},
  query: QueryFn = defaultQuery
): Promise<JobRecord[]> {
  const limit = clampLimit(opts.limit);
  const role = opts.role && opts.role.trim() ? opts.role.trim() : null;
  const result = await query(LIST_JOBS_SQL, [role, limit]);
  return (result.rows || []).map((row) => ({
    job_id: row.job_id,
    role: row.role,
    model: row.model ?? null,
    model_used: row.model_used ?? null,
    harness_id: row.harness_id ?? null,
    state: row.state,
    exit_code: row.exit_code ?? null,
    duration_ms: row.duration_ms ?? null,
    prompt_file: row.prompt_file ?? null,
    started_at: toIso(row.started_at),
    finished_at: row.finished_at ? toIso(row.finished_at) : null,
  }));
}

function toIso(value: unknown): string {
  if (value instanceof Date) return value.toISOString();
  return String(value);
}

/**
 * Ordered start write. Never throws: a registry failure is logged and
 * the run continues.
 */
export async function safeRecordJobStart(
  rec: JobStartRecord,
  query: QueryFn = defaultQuery
): Promise<void> {
  try {
    await recordJobStart(rec, query);
  } catch (err) {
    console.warn(
      `[job-registry] could not record start for job ${rec.job_id}: ${String(err)}`
    );
  }
}

/** Retry the same terminal fact. Never free capacity on an uncertain exit. */
export async function safeRecordJobFinish(
  rec: JobFinishRecord,
  query: QueryFn = defaultQuery,
  delays: readonly number[] = [100, 500, 2000]
): Promise<void> {
  for (let attempt = 0; ; attempt++) {
    try {
      await recordJobFinish(rec, query);
      return;
    } catch (err) {
      if (attempt >= delays.length) {
        console.warn(
          `[job-registry] capacity reconciliation required for job ${rec.job_id} ` +
          `(${rec.state} at ${rec.finished_at}): ${String(err)}`
        );
        return;
      }
      await new Promise(resolve => setTimeout(resolve, delays[attempt]));
    }
  }
}
