import { pool } from "./db.js";

/**
 * capacity-admission.ts — shared concurrency admission governor (V238).
 *
 * One shared SQL decision covers every harness path. harness-srv calls
 * resolution.work_request_admission_check(...) before a job launches; the
 * same authority is called by resolution.work_request_claim_next in the
 * WorkRequest lane. A capacity denial is a queue outcome, not a failed
 * attempt: the route returns 429 capacity_denied and the lane releases the
 * claim with the non-attempt reason capacity_denied.
 *
 * The query function is injectable so the SQL call and result mapping are
 * testable without a database.
 */

export type QueryFn = (
  text: string,
  values?: unknown[]
) => Promise<{ rows: any[] }>;

export const CAPACITY_ADMISSION_SQL =
  "SELECT allowed, denied_dimension, denied_key, limit_value, active_count, reason, event_id " +
  "FROM resolution.work_request_admission_check(" +
  "$1::text, $2::uuid, $3::text, $4::text, $5::text, $6::text, $7::text, $8::text, $9::text, $10::uuid)";

// A single statement keeps the governor lock until registration. Materialize
// binding only for allowed lane claims. A stale claim or a failed registry
// insert rolls the whole decision back, before any prompt or process exists.
export const RESERVE_CAPACITY_SQL = `
  WITH decision AS MATERIALIZED (${CAPACITY_ADMISSION_SQL}),
  binding AS MATERIALIZED (
    SELECT resolution.work_request_claim_bind_job($10, $11, $1)
    FROM decision WHERE allowed AND $10 IS NOT NULL
  ),
  reservation AS (
    INSERT INTO nebula.harness_jobs
      (job_id, role, model, harness_id, prompt_file, state, started_at, updated_at)
    SELECT $11, $1, $3, $12, $13, 'accepted', now(), now()
    FROM decision WHERE allowed AND ($10 IS NULL OR EXISTS (SELECT 1 FROM binding))
    RETURNING job_id
  )
  SELECT d.* FROM decision d
   WHERE NOT d.allowed OR EXISTS (SELECT 1 FROM reservation)
`;

export interface CapacityAdmissionParams {
  role: string;
  // Lane claims bind to this row. Direct launches reserve a new slot.
  reservation: { jobId: string; harnessId: string; promptFile: string };
  requestId?: string | null;
  providerModel?: string | null;
  campaign?: string | null;
  resource?: string | null;
  lineage?: string | null;
  priority?: string | null;
  writer?: string | null;
  timeWindow?: string | null;
  /** Subject claim to exclude from the active count (its own admission). */
  claimId?: string | null;
}

export type CapacityAdmissionResult =
  | { ok: true }
  | { ok: false; status: 409; code: "claim_validation_failed"; reason: string }
  | {
      ok: false;
      status: 429 | 503;
      code: "capacity_denied";
      outcome: "CAPACITY_DENIED";
      reason: string;
      dimension: string | null;
      dimension_key: string | null;
      limit: number | null;
      active: number | null;
      event_id: string | null;
    };

/** Run the shared SQL admission decision for one harness launch. */
export async function checkCapacityAdmission(
  params: CapacityAdmissionParams,
  query: QueryFn = (sql, args) => pool.query(sql, args)
): Promise<CapacityAdmissionResult> {
  if (params.claimId != null && !/^[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}$/i.test(params.claimId)) {
    return { ok: false, status: 409, code: "claim_validation_failed", reason: "claim_not_found" };
  }
  const values = [
    String(params.role ?? "").trim(),
    params.requestId ?? null,
    params.providerModel ?? null,
    params.campaign ?? null,
    params.resource ?? null,
    params.lineage ?? null,
    params.priority ?? null,
    params.writer ?? null,
    params.timeWindow ?? null,
    params.claimId ?? null,
  ];

  try {
    const { jobId, harnessId, promptFile } = params.reservation;
    const result = await query(RESERVE_CAPACITY_SQL, [...values, jobId, harnessId, promptFile]);
    const row = result?.rows?.[0];
    if (typeof row?.allowed !== "boolean") throw new Error("missing admission decision");
    if (row.allowed === true) {
      return { ok: true };
    }
    return {
      ok: false,
      status: 429,
      code: "capacity_denied",
      outcome: "CAPACITY_DENIED",
      reason: String(row.reason ?? "capacity_denied"),
      dimension: row.denied_dimension ?? null,
      dimension_key: row.denied_key ?? null,
      limit: row.limit_value ?? null,
      active: row.active_count ?? null,
      event_id: row.event_id ?? null,
    };
  } catch (error) {
    const conflict = /work_request_claim_bind_job: ([a-z_]+)/.exec(String(error));
    if (conflict && params.claimId) {
      return { ok: false, status: 409, code: "claim_validation_failed", reason: conflict[1] };
    }
    // No launch or retry charge when the capacity authority is unavailable.
    return {
      ok: false, status: 503, code: "capacity_denied", outcome: "CAPACITY_DENIED",
      reason: "admission_unavailable", dimension: null, dimension_key: null,
      limit: null, active: null, event_id: null,
    };
  }
}
