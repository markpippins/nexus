/**
 * workrequest-dispense.ts — Pull-side "Pez Dispenser" stateless worker pool API
 * (POST /api/work-requests/dispense).
 *
 * Allows interactive CLI workers (FreeBuff, Codex, Agy, OpenCode) and stateless
 * pull-mode worker loops to pop the next eligible WorkRequest from the canonical
 * SQL authority without creating new database migrations:
 *   - Default path: calls existing `resolution.work_request_claim_next($1, $2)`.
 *   - Campaign-filtered path: single atomic static parameterized CTE mirroring
 *     V238's `work_request_claim_next` predicates + `work_request_admission_check`
 *     filtered on `COALESCE(NULLIF(wr.context->>'campaign', ''), 'default') = $3`.
 *   - Optional `consumeRoleLease === true`: fail-closed against `tackle.role_leases`
 *     (HTTP 409 `LEASE_REQUIRED` / `BUDGET_EXHAUSTED`), consuming 1 unit only when
 *     a WorkRequest is actually dispensed (never burning budget on an empty queue).
 *   - Optional `holderSessionId`: binds a claim-unique job id via existing
 *     `resolution.work_request_claim_bind_job($1::uuid, $2, $3)` so the worker can
 *     settle the claim directly via `outcomeEndpoint`.
 *
 * Every SQL statement in this module is a static parameterized constant (Sonar
 * `typescript:S2077` clean).
 */

export interface Queryable {
  query(text: string, values?: unknown[]): Promise<{ rows: any[] }>;
}

export const DEFAULT_LEASE_SECONDS = 900;
export const MAX_LEASE_SECONDS = 86400;
export const DEFAULT_SCOPE = "default";
export const WORKTREE_ROOT = "/home/codex/dev/nexus-worktrees";

const ROLE_RE = /^[a-z0-9][a-z0-9_-]{0,63}$/i;

export const CLAIM_NEXT_SQL = `
  SELECT claim_id, request_id, role, title, description, context,
         constraints, request_kind, prior_business_status, lease_expires_at
    FROM resolution.work_request_claim_next($1, $2)
`;

export const CLAIM_NEXT_CAMPAIGN_SQL = `
  WITH candidate AS (
    SELECT wr.id, wr.business_status, wr.title, wr.description,
           wr.context, wr.constraints, wr.request_kind
      FROM resolution.work_request wr
     WHERE wr.business_status IN ('DRAFT', 'APPROVED')
       AND wr.consumed_at IS NULL
       AND COALESCE(NULLIF(wr.context->>'campaign', ''), 'default') = $3
       AND EXISTS (
             SELECT 1
               FROM resolution.request_role_eligibility e
              WHERE e.request_id = wr.id
                AND e.role = $1
           )
       AND NOT EXISTS (
             SELECT 1
               FROM resolution.work_request_claim c
              WHERE c.request_id = wr.id
                AND c.state = 'ACTIVE'
           )
       AND NOT EXISTS (
             SELECT 1
               FROM resolution.work_request_dead_letter dl
              WHERE dl.request_id = wr.id
                AND dl.requeued_at IS NULL
           )
       AND NOT EXISTS (
             SELECT 1
               FROM resolution.work_request_edge e
               JOIN resolution.work_request blocker
                 ON blocker.id = e.child_work_request_id
              WHERE e.parent_work_request_id = wr.id
                AND e.edge_type = 'blocked_by'
                AND e.valid_until = 'infinity'::timestamptz
                AND blocker.business_status NOT IN ('COMPLETED', 'CANCELLED')
           )
     ORDER BY wr.created_at ASC, wr.id ASC
     LIMIT 1
     FOR UPDATE OF wr SKIP LOCKED
  ),
  admitted AS (
    SELECT c.*
      FROM candidate c
      CROSS JOIN LATERAL resolution.work_request_admission_check($1, c.id) ac
     WHERE COALESCE(ac.allowed, false)
  ),
  inserted_claim AS (
    INSERT INTO resolution.work_request_claim
        (request_id, role, state, prior_business_status, lease_expires_at)
    SELECT a.id, $1, 'ACTIVE', a.business_status,
           NOW() + make_interval(secs => $2)
      FROM admitted a
    RETURNING id AS claim_id, request_id, role, prior_business_status, lease_expires_at
  ),
  dispatched AS (
    UPDATE resolution.work_request wr
       SET business_status = 'DISPATCHED',
           updated_at = NOW()
      FROM inserted_claim ic
     WHERE wr.id = ic.request_id
  )
  SELECT ic.claim_id,
         a.id AS request_id,
         ic.role,
         a.title,
         a.description,
         a.context,
         a.constraints,
         a.request_kind,
         ic.prior_business_status,
         ic.lease_expires_at
    FROM inserted_claim ic
    JOIN admitted a ON a.id = ic.request_id
`;

export const CHECK_ROLE_LEASE_SQL = `
  SELECT id, role, channel, model, budget_units, consumed_units, window_end, expires_at
    FROM tackle.role_leases
   WHERE role = $1
     AND status = 'ACTIVE'
     AND COALESCE(expires_at, window_end) > NOW()
   ORDER BY (budget_units IS NULL OR consumed_units < budget_units) DESC,
            COALESCE(expires_at, window_end) DESC
   LIMIT 1
`;

export const CONSUME_ROLE_LEASE_SQL = `
  UPDATE tackle.role_leases
     SET consumed_units = consumed_units + 1,
         updated_at = NOW()
   WHERE id = $1::uuid
     AND status = 'ACTIVE'
     AND COALESCE(expires_at, window_end) > NOW()
     AND (budget_units IS NULL OR consumed_units < budget_units)
  RETURNING id, role, channel, model, consumed_units, budget_units, window_end
`;

export const EXHAUST_ROLE_LEASE_SQL = `
  UPDATE tackle.role_leases
     SET status = 'RELEASED',
         released_at = NOW(),
         release_reason = 'exhausted',
         updated_at = NOW()
   WHERE id = $1::uuid
     AND status = 'ACTIVE'
  RETURNING id
`;

export const BIND_JOB_SQL =
  "SELECT resolution.work_request_claim_bind_job($1::uuid, $2, $3)";

export const RELEASE_CLAIM_SQL =
  "SELECT resolution.work_request_claim_release($1::uuid, $2)";

export interface DispenseInput {
  role?: unknown;
  leaseSeconds?: unknown;
  holderSessionId?: unknown;
  campaign?: unknown;
  consumeRoleLease?: unknown;
  scope?: unknown;
}

export interface DispenseResult {
  status: number;
  body: Record<string, any>;
}

interface ParsedInput {
  role: string;
  leaseSeconds: number;
  holderSessionId: string | null;
  campaign: string | null;
  consumeRoleLease: boolean;
  scope: string;
}

export function claimIdPrefixOf(claimId: string): string {
  const mapped = String(claimId)
    .slice(0, 12)
    .replace(/[^a-zA-Z0-9_-]/g, "-");
  let start = 0;
  let end = mapped.length;
  while (start < end && mapped[start] === "-") start += 1;
  while (end > start && mapped[end - 1] === "-") end -= 1;
  return mapped.slice(start, end) || "claim";
}

export function recommendedWorktreeFor(claimId: string): string {
  return `${WORKTREE_ROOT}/wr-${claimIdPrefixOf(claimId)}`;
}

function parseJsonObject(value: unknown): Record<string, any> {
  if (value && typeof value === "object" && !Array.isArray(value)) {
    return value as Record<string, any>;
  }
  if (typeof value === "string" && value.trim()) {
    try {
      const parsed = JSON.parse(value);
      if (parsed && typeof parsed === "object" && !Array.isArray(parsed)) {
        return parsed;
      }
    } catch {
      /* ignore malformed json */
    }
  }
  return {};
}

function validateDispenseInput(
  input: DispenseInput
): { ok: true; value: ParsedInput } | { ok: false; result: DispenseResult } {
  if (typeof input.role !== "string" || !ROLE_RE.test(input.role.trim())) {
    return {
      ok: false,
      result: {
        status: 400,
        body: {
          error: "invalid_role",
          detail: "role must be a non-empty alphanumeric/hyphen/underscore identifier",
        },
      },
    };
  }
  const role = input.role.trim();

  let leaseSeconds = DEFAULT_LEASE_SECONDS;
  if (input.leaseSeconds !== undefined && input.leaseSeconds !== null) {
    const parsed = Number(input.leaseSeconds);
    if (!Number.isInteger(parsed) || parsed < 1 || parsed > MAX_LEASE_SECONDS) {
      return {
        ok: false,
        result: {
          status: 400,
          body: {
            error: "invalid_lease_seconds",
            detail: `leaseSeconds must be an integer between 1 and ${MAX_LEASE_SECONDS}`,
          },
        },
      };
    }
    leaseSeconds = parsed;
  }

  let holderSessionId: string | null = null;
  if (input.holderSessionId !== undefined && input.holderSessionId !== null) {
    if (typeof input.holderSessionId !== "string") {
      return {
        ok: false,
        result: {
          status: 400,
          body: { error: "invalid_holder_session_id", detail: "holderSessionId must be a string" },
        },
      };
    }
    const trimmed = input.holderSessionId.trim();
    holderSessionId = trimmed || null;
  }

  let campaign: string | null = null;
  if (input.campaign !== undefined && input.campaign !== null) {
    if (typeof input.campaign !== "string") {
      return {
        ok: false,
        result: {
          status: 400,
          body: { error: "invalid_campaign", detail: "campaign must be a string" },
        },
      };
    }
    const trimmed = input.campaign.trim();
    campaign = trimmed || null;
  }

  let scope = DEFAULT_SCOPE;
  if (input.scope !== undefined && input.scope !== null) {
    if (typeof input.scope !== "string") {
      return {
        ok: false,
        result: {
          status: 400,
          body: { error: "invalid_scope", detail: "scope must be a string" },
        },
      };
    }
    const trimmed = input.scope.trim();
    scope = trimmed || DEFAULT_SCOPE;
  }

  if (
    input.consumeRoleLease !== undefined &&
    input.consumeRoleLease !== null &&
    typeof input.consumeRoleLease !== "boolean"
  ) {
    return {
      ok: false,
      result: {
        status: 400,
        body: { error: "invalid_consume_role_lease", detail: "consumeRoleLease must be a boolean" },
      },
    };
  }
  const consumeRoleLease = input.consumeRoleLease === true;

  return {
    ok: true,
    value: { role, leaseSeconds, holderSessionId, campaign, consumeRoleLease, scope },
  };
}

async function releaseClaimBestEffort(db: Queryable, claimId: string, reason: string): Promise<void> {
  try {
    await db.query(RELEASE_CLAIM_SQL, [claimId, reason]);
  } catch {
    /* best effort rollback when post-claim step fails */
  }
}

export async function dispenseWorkRequest(
  db: Queryable,
  input: DispenseInput
): Promise<DispenseResult> {
  const validated = validateDispenseInput(input);
  if (!validated.ok) return validated.result;
  const { role, leaseSeconds, holderSessionId, campaign, consumeRoleLease, scope } = validated.value;

  let activeLease: any = null;
  if (consumeRoleLease) {
    try {
      const leaseCheck = await db.query(CHECK_ROLE_LEASE_SQL, [role]);
      if (!leaseCheck.rows || leaseCheck.rows.length === 0) {
        return {
          status: 409,
          body: {
            dispensed: false,
            error: "LEASE_REQUIRED",
            code: "LEASE_REQUIRED",
            role,
            detail: `No active unexpired role lease for role '${role}'`,
          },
        };
      }
      activeLease = leaseCheck.rows[0];
      const budget = activeLease.budget_units === null || activeLease.budget_units === undefined
        ? null
        : Number(activeLease.budget_units);
      const consumed = Number(activeLease.consumed_units ?? 0);
      if (budget !== null && consumed >= budget) {
        return {
          status: 409,
          body: {
            dispensed: false,
            error: "BUDGET_EXHAUSTED",
            code: "BUDGET_EXHAUSTED",
            role,
            leaseId: String(activeLease.id),
            consumed,
            budget,
            detail: `Role lease budget exhausted for role '${role}'`,
          },
        };
      }
    } catch (err: any) {
      return {
        status: 500,
        body: {
          error: "role_lease_check_failed",
          detail: String(err?.message ?? err),
        },
      };
    }
  }

  let row: any;
  try {
    const claimRes = campaign
      ? await db.query(CLAIM_NEXT_CAMPAIGN_SQL, [role, leaseSeconds, campaign])
      : await db.query(CLAIM_NEXT_SQL, [role, leaseSeconds]);
    row = claimRes.rows?.[0] ?? null;
  } catch (err: any) {
    const msg = String(err?.message ?? err);
    if (/invalid_role/i.test(msg)) {
      return { status: 400, body: { error: "invalid_role", detail: msg } };
    }
    if (/invalid_lease_seconds/i.test(msg)) {
      return { status: 400, body: { error: "invalid_lease_seconds", detail: msg } };
    }
    return { status: 500, body: { error: "work_request_dispense_failed", detail: msg } };
  }

  if (!row) {
    const emptyBody: Record<string, any> = {
      dispensed: false,
      reason: "queue_empty",
      role,
      scope,
    };
    if (campaign) emptyBody.campaign = campaign;
    return { status: 200, body: emptyBody };
  }

  const claimId = String(row.claim_id);
  const requestId = String(row.request_id);
  const prefix = claimIdPrefixOf(claimId);

  let roleLeaseSummary: Record<string, any> | undefined;
  if (consumeRoleLease && activeLease) {
    try {
      const consumedRes = await db.query(CONSUME_ROLE_LEASE_SQL, [String(activeLease.id)]);
      if (!consumedRes.rows || consumedRes.rows.length === 0) {
        await releaseClaimBestEffort(db, claimId, "capacity_denied");
        return {
          status: 409,
          body: {
            dispensed: false,
            error: "BUDGET_EXHAUSTED",
            code: "BUDGET_EXHAUSTED",
            role,
            leaseId: String(activeLease.id),
            detail: `Role lease for role '${role}' was exhausted or revoked concurrently`,
          },
        };
      }
      const updated = consumedRes.rows[0];
      const budget = updated.budget_units === null || updated.budget_units === undefined
        ? null
        : Number(updated.budget_units);
      const consumed = Number(updated.consumed_units ?? 0);
      const exhausted = budget !== null && consumed >= budget;
      if (exhausted) {
        await db.query(EXHAUST_ROLE_LEASE_SQL, [String(updated.id)]).catch(() => {});
      }
      roleLeaseSummary = {
        leaseId: String(updated.id),
        consumed,
        budget,
        exhausted,
      };
    } catch (err: any) {
      await releaseClaimBestEffort(db, claimId, "capacity_denied");
      return {
        status: 500,
        body: {
          error: "role_lease_consume_failed",
          detail: String(err?.message ?? err),
        },
      };
    }
  }

  let boundJobId: string | null = null;
  if (holderSessionId) {
    boundJobId = `${holderSessionId}:${prefix}`;
    try {
      await db.query(BIND_JOB_SQL, [claimId, boundJobId, role]);
    } catch (err: any) {
      await releaseClaimBestEffort(db, claimId, "launch_failed");
      return {
        status: 409,
        body: {
          dispensed: false,
          error: "claim_bind_failed",
          detail: String(err?.message ?? err),
        },
      };
    }
  }

  const responseBody: Record<string, any> = {
    dispensed: true,
    scope,
    claim: {
      claimId,
      requestId,
      role: String(row.role ?? role),
      priorBusinessStatus: row.prior_business_status ?? null,
      leaseExpiresAt: row.lease_expires_at ?? null,
      leaseSeconds,
      holderSessionId,
      harnessJobId: boundJobId,
    },
    workRequest: {
      id: requestId,
      title: row.title ?? "",
      description: row.description ?? "",
      context: parseJsonObject(row.context),
      constraints: parseJsonObject(row.constraints),
      requestKind: row.request_kind ?? null,
      priorBusinessStatus: row.prior_business_status ?? null,
    },
    recommendedWorktree: recommendedWorktreeFor(claimId),
    recommendedBranch: `wr/${prefix}`,
    outcomeEndpoint: `/api/work-requests/${requestId}/outcome`,
  };
  if (campaign) {
    responseBody.campaign = campaign;
  }
  if (roleLeaseSummary) {
    responseBody.roleLease = roleLeaseSummary;
  }
  return { status: 200, body: responseBody };
}
