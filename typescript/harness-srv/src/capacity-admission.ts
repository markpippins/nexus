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

// Lazy db load keeps this module importable by DB-free tsx test scripts (the
// freebuff-admission pattern: pure module, no top-level connection clients).
const defaultQuery: QueryFn = async (text, values) => {
  const { pool } = await import("./db");
  return pool.query(text, values as any[]);
};

export const CAPACITY_ADMISSION_SQL =
  "SELECT allowed, denied_dimension, denied_key, limit_value, active_count, reason, event_id " +
  "FROM resolution.work_request_admission_check(" +
  "$1::text, $2::uuid, $3::text, $4::text, $5::text, $6::text, $7::text, $8::text, $9::text, $10::uuid)";

export const RESERVE_CAPACITY_SQL = `
  WITH decision AS MATERIALIZED (${CAPACITY_ADMISSION_SQL}),
  reservation AS (
    INSERT INTO nebula.harness_jobs
      (job_id, role, model, harness_id, prompt_file, state, started_at, updated_at)
    SELECT $11, $1, $3, $12, $13, 'accepted', now(), now()
    FROM decision WHERE allowed
    RETURNING job_id
  )
  SELECT d.* FROM decision d
   WHERE NOT d.allowed OR EXISTS (SELECT 1 FROM reservation)
`;

export interface CapacityAdmissionParams {
  role: string;
  // Unclaimed launches reserve a durable slot in the decision transaction.
  reservation?: { jobId: string; harnessId: string; promptFile: string };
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
  query: QueryFn = defaultQuery
): Promise<CapacityAdmissionResult> {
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
    const reservation = params.reservation;
    const result = reservation
      ? await query(RESERVE_CAPACITY_SQL, [
          ...values, reservation.jobId, reservation.harnessId, reservation.promptFile,
        ])
      : await query(CAPACITY_ADMISSION_SQL, values);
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
  } catch {
    // No launch or retry charge when the capacity authority is unavailable.
    return {
      ok: false, status: 503, code: "capacity_denied", outcome: "CAPACITY_DENIED",
      reason: "admission_unavailable", dimension: null, dimension_key: null,
      limit: null, active: null, event_id: null,
    };
  }
}
