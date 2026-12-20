/**
 * workrequest-lane.ts — typed outcome and one linked follow-up for the
 * WorkRequest CLI lane (planner plan c85fe1ea, architect ruling 5c2f1432).
 *
 * The SQL authority owns every state transition:
 *   resolution.work_request_outcome_record_with_followup(...) — one atomic
 *     operation for the outcome, settlement, and any eligible consultation or follow-up.
 *   resolution.work_request_followup_create(...) — standalone follow-up route.
 *
 * This module only validates the HTTP shape, calls the function, and maps the
 * typed SQL error suffix to an HTTP status. It never writes the existing plan
 * or ticket pipeline tables.
 */

export interface Queryable {
  query(text: string, values?: unknown[]): Promise<{ rows: any[] }>;
}

export const OUTCOME_SQL =
  "SELECT outcome_id, followup_id FROM resolution.work_request_outcome_record_with_followup($1::uuid, $2::uuid, $3, $4, $5, $6, $7::jsonb, $8)";

export const FOLLOWUP_SQL =
  "SELECT resolution.work_request_followup_create($1::uuid, $2, $3, $4, $5, $6::jsonb, $7) AS followup_id";

const UUID_RE =
  /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

const OUTCOME_STATUS: Record<string, number> = {
  claim_not_found: 404,
  request_mismatch: 409,
  claim_not_active: 409,
  claim_expired: 409,
  job_mismatch: 409,
  role_mismatch: 409,
  role_not_eligible: 409,
  outcome_exists: 409,
  unknown_outcome_type: 422,
  invalid_summary: 422,
};

const FOLLOWUP_STATUS: Record<string, number> = {
  outcome_not_found: 404,
  source_not_settled: 409,
  followup_exists: 409,
  invalid_title: 422,
  invalid_description: 422,
  role_unknown: 422,
  request_kind_unknown: 422,
  invalid_acceptance_criteria: 422,
  invalid_created_by: 422,
};

const ATOMIC_OUTCOME_STATUS: Record<string, number> = {
  ...OUTCOME_STATUS,
  ...FOLLOWUP_STATUS,
};

export interface OutcomeInput {
  requestId: string;
  claimId: string;
  jobId: string;
  role: string;
  outcomeType: string;
  summary: string;
  evidence?: unknown;
  suggestedRole?: string | null;
}

export interface FollowupInput {
  outcomeId: string;
  title: string;
  description: string;
  role: string;
  requestKind: string;
  acceptanceCriteria?: unknown;
  createdBy: string;
}

export interface LaneResult {
  status: number;
  body: Record<string, any>;
}

function isUuid(value: unknown): boolean {
  return typeof value === "string" && UUID_RE.test(value.trim());
}

function nonEmpty(value: unknown): string {
  return typeof value === "string" ? value.trim() : "";
}

function errorCode(message: string, fn: string): string {
  const match = new RegExp(`${fn}:\\s*([a-z_]+)`, "i").exec(message);
  return match ? match[1].toLowerCase() : "unknown_error";
}

function sqlFailure(message: string, fn: string, statuses: Record<string, number>): LaneResult {
  const code = errorCode(message, fn);
  const status = statuses[code] ?? 500;
  return {
    status,
    body: {
      error: status === 500 ? "work_request_lane_failed" : code,
      code,
      detail: message,
    },
  };
}

/** Accept an object, or a JSON object string, as evidence. */
export function normalizeEvidence(value: unknown): { ok: boolean; value?: Record<string, any>; error?: string } {
  if (value === undefined || value === null) return { ok: true, value: {} };
  if (typeof value === "object" && !Array.isArray(value)) {
    return { ok: true, value: value as Record<string, any> };
  }
  if (typeof value === "string") {
    try {
      const parsed = JSON.parse(value);
      if (parsed && typeof parsed === "object" && !Array.isArray(parsed)) {
        return { ok: true, value: parsed };
      }
    } catch {
      /* fall through */
    }
  }
  return { ok: false, error: "evidence must be a JSON object" };
}

/** Accept an array, or a JSON array string, as acceptance criteria. */
export function normalizeAcceptanceCriteria(value: unknown): { ok: boolean; value?: any[]; error?: string } {
  if (value === undefined || value === null) return { ok: true, value: [] };
  if (Array.isArray(value)) return { ok: true, value };
  if (typeof value === "string") {
    try {
      const parsed = JSON.parse(value);
      if (Array.isArray(parsed)) return { ok: true, value: parsed };
    } catch {
      /* fall through */
    }
  }
  return { ok: false, error: "acceptance_criteria must be a JSON array" };
}

function atomicSqlFailure(message: string): LaneResult {
  let code = errorCode(message, "work_request_outcome_record");
  if (code === "unknown_error") {
    code = errorCode(message, "work_request_followup_create");
  }
  const status = ATOMIC_OUTCOME_STATUS[code] ?? 500;
  return {
    status,
    body: {
      error: status === 500 ? "work_request_lane_failed" : code,
      code,
      detail: message,
    },
  };
}

export async function recordWorkRequestOutcome(
  db: Queryable,
  input: OutcomeInput
): Promise<LaneResult> {
  if (!isUuid(input.requestId)) {
    return { status: 422, body: { error: "invalid_request_id" } };
  }
  if (!isUuid(input.claimId)) {
    return { status: 422, body: { error: "invalid_claim_id" } };
  }
  if (!nonEmpty(input.jobId)) {
    return { status: 422, body: { error: "harness_job_id is required" } };
  }
  if (!nonEmpty(input.role)) {
    return { status: 422, body: { error: "role is required" } };
  }
  if (!nonEmpty(input.outcomeType)) {
    return { status: 422, body: { error: "outcome_type is required" } };
  }
  if (!nonEmpty(input.summary)) {
    return { status: 422, body: { error: "summary is required" } };
  }
  const evidence = normalizeEvidence(input.evidence);
  if (!evidence.ok) {
    return { status: 422, body: { error: "invalid_evidence", detail: evidence.error } };
  }

  try {
    const result = await db.query(OUTCOME_SQL, [
      input.requestId.trim(),
      input.claimId.trim(),
      input.jobId.trim(),
      input.role.trim(),
      input.outcomeType.trim(),
      input.summary.trim(),
      evidence.value,
      input.suggestedRole ? String(input.suggestedRole).trim() : null,
    ]);
    const row = result.rows?.[0] ?? {};
    const body: Record<string, any> = { outcome_id: row.outcome_id ?? null };
    if (row.followup_id) {
      body.followup_id = row.followup_id;
    }
    return { status: 201, body };
  } catch (err: any) {
    return atomicSqlFailure(String(err?.message ?? err));
  }
}

export async function createWorkRequestFollowup(
  db: Queryable,
  input: FollowupInput
): Promise<LaneResult> {
  if (!isUuid(input.outcomeId)) {
    return { status: 422, body: { error: "invalid_outcome_id" } };
  }
  if (!nonEmpty(input.title)) {
    return { status: 422, body: { error: "title is required" } };
  }
  if (!nonEmpty(input.description)) {
    return { status: 422, body: { error: "description is required" } };
  }
  if (!nonEmpty(input.role)) {
    return { status: 422, body: { error: "role is required" } };
  }
  if (!nonEmpty(input.requestKind)) {
    return { status: 422, body: { error: "request_kind is required" } };
  }
  if (!nonEmpty(input.createdBy)) {
    return { status: 422, body: { error: "created_by is required" } };
  }
  const acceptance = normalizeAcceptanceCriteria(input.acceptanceCriteria);
  if (!acceptance.ok) {
    return {
      status: 422,
      body: { error: "invalid_acceptance_criteria", detail: acceptance.error },
    };
  }

  try {
    const result = await db.query(FOLLOWUP_SQL, [
      input.outcomeId.trim(),
      input.title.trim(),
      input.description.trim(),
      input.role.trim(),
      input.requestKind.trim(),
      // node-postgres serializes JS arrays as PostgreSQL arrays, not JSON;
      // stringify so the $6::jsonb cast receives valid JSON text.
      JSON.stringify(acceptance.value ?? []),
      input.createdBy.trim(),
    ]);
    const followupId = result.rows?.[0]?.followup_id;
    return {
      status: 201,
      body: { request_id: followupId ?? null, followup_id: followupId ?? null },
    };
  } catch (err: any) {
    return sqlFailure(String(err?.message ?? err), "work_request_followup_create", FOLLOWUP_STATUS);
  }
}
