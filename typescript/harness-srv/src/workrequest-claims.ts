/**
 * workrequest-claims.ts — bind a WorkRequest claim to a harness job.
 *
 * The WorkRequest CLI lane claims a request in SQL, then calls /run-direct with
 * `work_request_claim_id`. This module is the dispatch-side validity check:
 * before the harness writes a prompt file, registers a job, or spawns a child,
 * it calls resolution.work_request_claim_bind_job(claim_id, job_id, role).
 * The SQL function rejects a missing, inactive, expired, role-mismatched, or
 * already-bound claim, so a stale or duplicate dispatch cannot run.
 *
 * The query function is injectable so the statements and error mapping are
 * testable without a database.
 */

import { pool } from "./db";

export type QueryFn = (
  text: string,
  values?: unknown[]
) => Promise<{ rows: any[] }>;

const defaultQuery: QueryFn = (text, values) =>
  pool.query(text, values as any[]);

export const BIND_CLAIM_SQL =
  "SELECT resolution.work_request_claim_bind_job($1::uuid, $2, $3)";

const UUID_RE =
  /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

/** Claim-binding failures that are a caller conflict, not a server fault. */
const CLAIM_CONFLICT_CODES = new Set([
  "claim_not_found",
  "claim_not_active",
  "claim_expired",
  "role_mismatch",
  "role_not_eligible",
  "claim_already_bound",
  "job_already_bound",
  "invalid_job_id",
]);

export interface BindClaimParams {
  claimId: string;
  jobId: string;
  role: string;
}

export interface BindClaimResult {
  ok: boolean;
  status: number;
  code?: string;
  error?: string;
}

/** Extract the typed suffix from `work_request_claim_bind_job: <code>`. */
export function claimErrorCode(message: string): string {
  const match = /work_request_claim_bind_job:\s*([a-z_]+)/i.exec(message);
  return match ? match[1].toLowerCase() : "claim_binding_failed";
}

export function classifyClaimError(message: string): {
  status: number;
  code: string;
} {
  const code = claimErrorCode(message);
  if (CLAIM_CONFLICT_CODES.has(code)) {
    return { status: 409, code };
  }
  return { status: 500, code: "claim_binding_failed" };
}

/**
 * Validate and bind a claim to a harness job.
 *
 * Returns `{ ok: true }` only after the SQL authority accepted the binding.
 * An invalid UUID is rejected locally as `claim_not_found` without a query.
 */
export async function bindWorkRequestClaim(
  params: BindClaimParams,
  query: QueryFn = defaultQuery
): Promise<BindClaimResult> {
  const claimId = String(params.claimId ?? "").trim();
  const jobId = String(params.jobId ?? "").trim();
  const role = String(params.role ?? "").trim();

  if (!UUID_RE.test(claimId)) {
    return {
      ok: false,
      status: 409,
      code: "claim_not_found",
      error: "work_request_claim_bind_job: claim_not_found",
    };
  }
  if (!jobId) {
    return {
      ok: false,
      status: 409,
      code: "invalid_job_id",
      error: "work_request_claim_bind_job: invalid_job_id",
    };
  }

  try {
    await query(BIND_CLAIM_SQL, [claimId, jobId, role]);
    return { ok: true, status: 200 };
  } catch (err: any) {
    const message = String(err?.message ?? err);
    const mapped = classifyClaimError(message);
    return { ok: false, ...mapped, error: message };
  }
}
