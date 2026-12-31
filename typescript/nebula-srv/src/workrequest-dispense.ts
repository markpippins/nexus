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
  SELECT id, role, scope, channel, holder_session_id, status, model,
         budget_units, consumed_units, window_end, expires_at
    FROM tackle.role_leases
   WHERE (($4::uuid IS NOT NULL AND id = $4::uuid)
       OR ($4::uuid IS NULL
       AND role = $1
       AND scope = $2
       AND ($3::text IS NULL OR channel = $3::text)
       AND status = 'ACTIVE'
       AND COALESCE(expires_at, window_end) > NOW()))
   ORDER BY CASE WHEN holder_session_id IS NULL
                      OR ($5::text IS NOT NULL AND holder_session_id = $5::text)
                 THEN 0 ELSE 1 END,
            (budget_units IS NULL OR consumed_units < budget_units) DESC,
            COALESCE(expires_at, window_end) DESC
   LIMIT 1
`;

export const CHECK_ROLE_LEASE_FOR_UPDATE_SQL = `${CHECK_ROLE_LEASE_SQL.trimEnd()}\n  FOR UPDATE`;

export const CONSUME_ROLE_LEASE_SQL = `
  UPDATE tackle.role_leases
     SET consumed_units = consumed_units + 1,
         updated_at = NOW()
   WHERE id = $1::uuid
     AND role = $2
     AND scope = $3
     AND ($4::text IS NULL OR channel = $4::text)
     AND (holder_session_id IS NULL OR ($5::text IS NOT NULL AND holder_session_id = $5::text))
     AND status = 'ACTIVE'
     AND COALESCE(expires_at, window_end) > NOW()
     AND (budget_units IS NULL OR consumed_units < budget_units)
  RETURNING id, role, scope, channel, holder_session_id, model, consumed_units,
            budget_units, window_end, expires_at
`;

export const RECHECK_ROLE_LEASE_SQL = `
  SELECT id, role, scope, channel, holder_session_id, status,
         budget_units, consumed_units, window_end, expires_at
    FROM tackle.role_leases
   WHERE id = $1::uuid
`;

export const EXHAUST_ROLE_LEASE_SQL = `
  UPDATE tackle.role_leases
     SET status = 'RELEASED',
         released_at = NOW(),
         release_reason = 'exhausted',
         updated_at = NOW()
   WHERE id = $1::uuid
     AND role = $2
     AND scope = $3
     AND status = 'ACTIVE'
  RETURNING id
`;

export const BIND_JOB_SQL =
  "SELECT resolution.work_request_claim_bind_job($1::uuid, $2, $3)";

export const RELEASE_CLAIM_SQL =
  "SELECT resolution.work_request_claim_release($1::uuid, $2)";

export const RESERVE_DISPENSE_IDEMPOTENCY_SQL = `
  INSERT INTO resolution.work_request_dispense_idempotency
      (idempotency_key, authority_fingerprint, role, scope, channel,
       holder_session_id, campaign, lease_id, response_status, response_body)
  VALUES ($1, $2, $3, $4, $5, $6, $7, $8::uuid, 0, '{}'::jsonb)
  ON CONFLICT (idempotency_key) DO NOTHING
  RETURNING idempotency_key
`;

export const SELECT_DISPENSE_IDEMPOTENCY_SQL = `
  SELECT idempotency_key, authority_fingerprint, role, scope, channel,
         holder_session_id, campaign, lease_id, claim_id, request_id,
         response_status, response_body
    FROM resolution.work_request_dispense_idempotency
   WHERE idempotency_key = $1
   FOR UPDATE
`;

export const FINALIZE_DISPENSE_IDEMPOTENCY_SQL = `
  UPDATE resolution.work_request_dispense_idempotency
     SET lease_id        = $2::uuid,
         claim_id        = $3::uuid,
         request_id      = $4::uuid,
         response_status = $5,
         response_body   = $6::jsonb,
         updated_at      = NOW()
   WHERE idempotency_key = $1
`;

export const DELETE_DISPENSE_IDEMPOTENCY_SQL = `
  DELETE FROM resolution.work_request_dispense_idempotency
   WHERE idempotency_key = $1
     AND response_status = 0
`;

export interface DispenseInput {
  role?: unknown;
  leaseSeconds?: unknown;
  holderSessionId?: unknown;
  campaign?: unknown;
  consumeRoleLease?: unknown;
  scope?: unknown;
  leaseId?: unknown;
  channel?: unknown;
  idempotencyKey?: unknown;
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
  leaseId: string | null;
  channel: string | null;
  idempotencyKey: string | null;
}

const UUID_RE = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;
const CHANNEL_RE = /^[a-z0-9][a-z0-9_-]{0,63}$/;
type AuthorityCode = "DISPENSED" | "QUEUE_EMPTY" | "LEASE_REQUIRED" | "BUDGET_EXHAUSTED" |
  "SCOPE_MISMATCH" | "LEASE_MISMATCH" | "CLAIM_BIND_FAILED";

/**
 * Retained as a backwards-compatible no-op export.
 * Dispense idempotency is now strictly persisted in PostgreSQL
 * (`resolution.work_request_dispense_idempotency`), never in process memory.
 */
export function clearDispenseIdempotencyCache(): void {
  // Intentional no-op: durable idempotency lives solely in PostgreSQL.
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

  let leaseId: string | null = null;
  if (input.leaseId !== undefined && input.leaseId !== null) {
    if (typeof input.leaseId !== "string" || !UUID_RE.test(input.leaseId.trim())) {
      return { ok: false, result: { status: 400, body: { error: "invalid_lease_id", detail: "leaseId must be a UUID" } } };
    }
    leaseId = input.leaseId.trim();
  }

  let channel: string | null = null;
  if (input.channel !== undefined && input.channel !== null) {
    if (typeof input.channel !== "string" || !CHANNEL_RE.test(input.channel)) {
      return { ok: false, result: { status: 400, body: { error: "invalid_channel", detail: "channel must match ^[a-z0-9][a-z0-9_-]{0,63}$" } } };
    }
    channel = input.channel;
  }

  let idempotencyKey: string | null = null;
  if (input.idempotencyKey !== undefined && input.idempotencyKey !== null) {
    if (typeof input.idempotencyKey !== "string" || input.idempotencyKey.length < 1 || input.idempotencyKey.length > 128) {
      return { ok: false, result: { status: 400, body: { error: "invalid_idempotency_key", detail: "idempotencyKey must be 1 to 128 characters" } } };
    }
    idempotencyKey = input.idempotencyKey;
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
    value: { role, leaseSeconds, holderSessionId, campaign, consumeRoleLease, scope, leaseId, channel, idempotencyKey },
  };
}

async function releaseClaimBestEffort(db: Queryable, claimId: string, reason: string): Promise<void> {
  try {
    await db.query(RELEASE_CLAIM_SQL, [claimId, reason]);
  } catch {
    /* best effort rollback when post-claim step fails */
  }
}

function balance(row: any): { consumed: number; budget: number | null; remaining: number | null; status: string | null } {
  const consumed = Number(row?.consumed_units ?? 0);
  const budget = row?.budget_units === undefined || row?.budget_units === null ? null : Number(row.budget_units);
  return { consumed, budget, remaining: budget === null ? null : Math.max(0, budget - consumed), status: row?.status ?? null };
}

function authorityResult(code: AuthorityCode, reason: string, row: any, parsed: ParsedInput, granted?: any) {
  const before = balance(row);
  return {
    verdict: code === "DISPENSED" ? "ADMIT" : code === "QUEUE_EMPTY" ? "NO_OP" : "REFUSE",
    code,
    reason,
    leaseId: parsed.leaseId ?? (row?.id == null ? null : String(row.id)),
    role: parsed.role,
    scope: parsed.scope,
    grantedScope: granted?.scope ?? row?.scope ?? null,
    channel: parsed.channel,
    grantedChannel: granted?.channel ?? row?.channel ?? null,
    holderSessionId: parsed.holderSessionId,
    grantedHolderSessionId: granted?.holder_session_id ?? row?.holder_session_id ?? null,
    replayed: false,
    before,
    after: before,
  };
}

export function evaluateLeaseAuthority(leaseRow: any, parsedInput: {
  role: string; scope: string; channel: string | null; holderSessionId: string | null;
}, nowMs = Date.now()): { code: AuthorityCode; reason: string; receipt: any } {
  const receipt = (code: AuthorityCode, reason: string) => ({
    ...authorityResult(code, reason, leaseRow, { ...parsedInput, leaseId: leaseRow?.id ? String(leaseRow.id) : null } as ParsedInput),
  });
  if (!leaseRow) return { code: "LEASE_REQUIRED", reason: "lease_required", receipt: receipt("LEASE_REQUIRED", "lease_required") };
  if (leaseRow.scope !== undefined && leaseRow.scope !== null && leaseRow.scope !== parsedInput.scope) {
    return { code: "SCOPE_MISMATCH", reason: "scope_mismatch", receipt: receipt("SCOPE_MISMATCH", "scope_mismatch") };
  }
  if (leaseRow.role !== undefined && leaseRow.role !== null && leaseRow.role !== parsedInput.role) {
    return { code: "LEASE_MISMATCH", reason: "role_mismatch", receipt: receipt("LEASE_MISMATCH", "role_mismatch") };
  }
  if (parsedInput.channel !== null && leaseRow.channel !== undefined && leaseRow.channel !== null && leaseRow.channel !== parsedInput.channel) {
    return { code: "LEASE_MISMATCH", reason: "channel_mismatch", receipt: receipt("LEASE_MISMATCH", "channel_mismatch") };
  }
  if (leaseRow.holder_session_id !== undefined && leaseRow.holder_session_id !== null &&
      (parsedInput.holderSessionId === null || parsedInput.holderSessionId !== leaseRow.holder_session_id)) {
    return { code: "LEASE_MISMATCH", reason: "holder_session_mismatch", receipt: receipt("LEASE_MISMATCH", "holder_session_mismatch") };
  }
  if (leaseRow.status !== undefined && leaseRow.status !== null && leaseRow.status !== "ACTIVE") {
    return { code: "LEASE_MISMATCH", reason: "lease_inactive", receipt: receipt("LEASE_MISMATCH", "lease_inactive") };
  }
  const expiry = leaseRow.expires_at ?? leaseRow.window_end;
  if (expiry !== undefined && expiry !== null && new Date(expiry).getTime() <= nowMs) {
    return { code: "LEASE_MISMATCH", reason: "lease_expired", receipt: receipt("LEASE_MISMATCH", "lease_expired") };
  }
  const budget = leaseRow.budget_units === null || leaseRow.budget_units === undefined ? null : Number(leaseRow.budget_units);
  const consumed = Number(leaseRow.consumed_units ?? 0);
  if (budget !== null && consumed >= budget) {
    return { code: "BUDGET_EXHAUSTED", reason: "budget_exhausted", receipt: receipt("BUDGET_EXHAUSTED", "budget_exhausted") };
  }
  return { code: "DISPENSED", reason: "admitted", receipt: receipt("DISPENSED", "admitted") };
}

function refusal(code: AuthorityCode, reason: string, parsed: ParsedInput, row: any, detail: string): DispenseResult {
  const receipt = authorityResult(code, reason, row, parsed);
  return { status: 409, body: {
    dispensed: false, error: code, code, role: parsed.role, detail, authorityReceipt: receipt,
    ...(row?.id ? { leaseId: String(row.id) } : {}),
    ...(code === "BUDGET_EXHAUSTED" && row?.budget_units !== undefined ? { consumed: Number(row.consumed_units ?? 0), budget: Number(row.budget_units) } : {}),
  } };
}

async function releasePendingIdempotencyBestEffort(
  db: Queryable,
  idempotencyKey: string
): Promise<void> {
  try {
    await db.query(DELETE_DISPENSE_IDEMPOTENCY_SQL, [idempotencyKey]);
  } catch {
    /* best effort cleanup for non-transactional callers */
  }
}

function buildReplayedResult(
  existing: any,
  fingerprint: string,
  parsed: ParsedInput
): DispenseResult {
  if (existing.authority_fingerprint !== fingerprint) {
    let priorScope: unknown = null;
    try {
      const prior = JSON.parse(String(existing.authority_fingerprint ?? "[]"));
      priorScope = Array.isArray(prior) ? prior[1] : null;
    } catch {
      priorScope = existing.scope ?? null;
    }
    const code: AuthorityCode = priorScope !== parsed.scope ? "SCOPE_MISMATCH" : "LEASE_MISMATCH";
    const reason = code === "SCOPE_MISMATCH" ? "scope_mismatch" : "idempotency_key_mismatch";
    return refusal(
      code,
      reason,
      parsed,
      null,
      "Idempotency key was already bound to a different target or authority input"
    );
  }
  const persistedStatus = Number(existing.response_status ?? 0);
  if (persistedStatus < 200) {
    return refusal(
      "LEASE_MISMATCH",
      "idempotency_in_progress",
      parsed,
      null,
      "Idempotency key reservation is still in progress"
    );
  }
  const rawBody = parseJsonObject(existing.response_body);
  const body = JSON.parse(JSON.stringify(rawBody));
  if (body.authorityReceipt && typeof body.authorityReceipt === "object") {
    body.authorityReceipt.replayed = true;
    body.authorityReceipt.before = body.authorityReceipt.after;
  }
  body.idempotentReplay = true;
  return { status: persistedStatus, body };
}

async function reserveOrReplayIdempotency(
  q: Queryable,
  parsed: ParsedInput,
  fingerprint: string
): Promise<
  | { state: "reserved" }
  | { state: "replayed"; result: DispenseResult }
  | { state: "error"; result: DispenseResult }
> {
  const { idempotencyKey, role, scope, channel, holderSessionId, campaign, leaseId } = parsed;
  try {
    for (let attempt = 0; attempt < 2; attempt += 1) {
      const reserveRes = await q.query(RESERVE_DISPENSE_IDEMPOTENCY_SQL, [
        idempotencyKey,
        fingerprint,
        role,
        scope,
        channel,
        holderSessionId,
        campaign,
        leaseId,
      ]);
      if (reserveRes.rows && reserveRes.rows.length > 0) {
        return { state: "reserved" };
      }
      const existingRes = await q.query(SELECT_DISPENSE_IDEMPOTENCY_SQL, [idempotencyKey]);
      const existing = existingRes.rows?.[0];
      if (existing) {
        return { state: "replayed", result: buildReplayedResult(existing, fingerprint, parsed) };
      }
      // Concurrent holder rolled back between ON CONFLICT and SELECT; retry reservation once.
    }
    return {
      state: "error",
      result: {
        status: 500,
        body: {
          error: "dispense_idempotency_failed",
          detail: "Unable to reserve or load durable dispense idempotency record",
        },
      },
    };
  } catch (err: any) {
    return {
      state: "error",
      result: {
        status: 500,
        body: {
          error: "dispense_idempotency_failed",
          detail: String(err?.message ?? err),
        },
      },
    };
  }
}

export async function dispenseWorkRequest(
  db: Queryable,
  input: DispenseInput
): Promise<DispenseResult> {
  const validated = validateDispenseInput(input);
  if (!validated.ok) return validated.result;
  const parsed = validated.value;
  const { role, leaseSeconds, holderSessionId, campaign, consumeRoleLease, scope, leaseId, channel, idempotencyKey } = parsed;

  const fingerprint = JSON.stringify([role, scope, channel, holderSessionId, leaseId, campaign, consumeRoleLease]);
  const connectable = (db as any).connect;
  const needsTx = consumeRoleLease || idempotencyKey !== null;
  const client: any = needsTx && typeof connectable === "function" ? await connectable.call(db) : null;
  const q: Queryable = client || db;
  const transactional = !!client;
  const rollback = async () => { if (transactional) { try { await client.query("ROLLBACK"); } catch { /* best effort */ } } };
  const cleanupAndFinish = async (reservedIdempotency: boolean) => {
    if (transactional) {
      await rollback();
      client.release();
    } else if (reservedIdempotency && idempotencyKey) {
      await releasePendingIdempotencyBestEffort(db, idempotencyKey);
    }
  };

  if (transactional) await client.query("BEGIN");

  let idempotencyReserved = false;
  if (idempotencyKey) {
    const idem = await reserveOrReplayIdempotency(q, parsed, fingerprint);
    if (idem.state !== "reserved") {
      await cleanupAndFinish(false);
      return idem.result;
    }
    idempotencyReserved = true;
  }

  let activeLease: any = null;
  if (consumeRoleLease) {
    try {
      const leaseCheck = await q.query(transactional ? CHECK_ROLE_LEASE_FOR_UPDATE_SQL : CHECK_ROLE_LEASE_SQL,
        [role, scope, channel, leaseId, holderSessionId]);
      if (!leaseCheck.rows || leaseCheck.rows.length === 0) {
        await cleanupAndFinish(idempotencyReserved);
        return refusal("LEASE_REQUIRED", "lease_required", parsed, null, `No active unexpired role lease for role '${role}'`);
      }
      activeLease = leaseCheck.rows[0];
      const authority = evaluateLeaseAuthority(activeLease, parsed);
      if (authority.code !== "DISPENSED") {
        await cleanupAndFinish(idempotencyReserved);
        return refusal(authority.code, authority.reason, parsed, activeLease, `Role lease refused: ${authority.reason}`);
      }
    } catch (err: any) {
      await cleanupAndFinish(idempotencyReserved);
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
      ? await q.query(CLAIM_NEXT_CAMPAIGN_SQL, [role, leaseSeconds, campaign])
      : await q.query(CLAIM_NEXT_SQL, [role, leaseSeconds]);
    row = claimRes.rows?.[0] ?? null;
  } catch (err: any) {
    const msg = String(err?.message ?? err);
    await cleanupAndFinish(idempotencyReserved);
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
    if (consumeRoleLease) emptyBody.authorityReceipt = authorityResult("QUEUE_EMPTY", "queue_empty", activeLease, parsed);
    await cleanupAndFinish(idempotencyReserved);
    return { status: 200, body: emptyBody };
  }

  const claimId = String(row.claim_id);
  const requestId = String(row.request_id);
  const prefix = claimIdPrefixOf(claimId);

  let roleLeaseSummary: Record<string, any> | undefined;
  if (consumeRoleLease && activeLease) {
    try {
      const consumedRes = await q.query(CONSUME_ROLE_LEASE_SQL,
        [String(activeLease.id), role, scope, channel, holderSessionId]);
      if (!consumedRes.rows || consumedRes.rows.length === 0) {
        const recheck = await q.query(RECHECK_ROLE_LEASE_SQL, [String(activeLease.id)]);
        const post = recheck?.rows?.[0];
        const evaluated = post ? evaluateLeaseAuthority(post, parsed) : null;
        const authority = evaluated && evaluated.code !== "DISPENSED"
          ? evaluated
          : { code: "BUDGET_EXHAUSTED" as AuthorityCode, reason: "concurrent_exhaustion_or_revocation", receipt: null };
        if (transactional) await rollback(); else await releaseClaimBestEffort(db, claimId, "capacity_denied");
        if (transactional) client.release();
        else if (idempotencyReserved && idempotencyKey) await releasePendingIdempotencyBestEffort(db, idempotencyKey);
        return refusal(authority.code, authority.reason, parsed, post ?? activeLease, `Role lease for role '${role}' was exhausted or revoked concurrently`);
      }
      const updated = consumedRes.rows[0];
      const budget = updated.budget_units === null || updated.budget_units === undefined
        ? null
        : Number(updated.budget_units);
      const consumed = Number(updated.consumed_units ?? 0);
      const exhausted = budget !== null && consumed >= budget;
      if (exhausted) {
        await q.query(EXHAUST_ROLE_LEASE_SQL, [String(updated.id), role, scope]).catch(() => {});
      }
      roleLeaseSummary = {
        leaseId: String(updated.id),
        consumed,
        budget,
        exhausted,
      };
    } catch (err: any) {
      if (transactional) await rollback(); else await releaseClaimBestEffort(db, claimId, "capacity_denied");
      if (transactional) client.release();
      else if (idempotencyReserved && idempotencyKey) await releasePendingIdempotencyBestEffort(db, idempotencyKey);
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
      await q.query(BIND_JOB_SQL, [claimId, boundJobId, role]);
    } catch (err: any) {
      if (transactional) await rollback(); else await releaseClaimBestEffort(db, claimId, "launch_failed");
      if (transactional) client.release();
      else if (idempotencyReserved && idempotencyKey) await releasePendingIdempotencyBestEffort(db, idempotencyKey);
      return {
        status: 409,
        body: {
          dispensed: false,
          error: "claim_bind_failed",
          detail: String(err?.message ?? err),
          ...(consumeRoleLease ? { code: "CLAIM_BIND_FAILED", authorityReceipt: authorityResult("CLAIM_BIND_FAILED", "bind_failed", activeLease, parsed) } : {}),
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
  if (consumeRoleLease) {
    const before = balance(activeLease);
    const after = balance({ ...activeLease, consumed_units: roleLeaseSummary?.consumed, status: roleLeaseSummary?.exhausted ? "RELEASED" : activeLease?.status ?? "ACTIVE" });
    responseBody.authorityReceipt = { ...authorityResult("DISPENSED", "dispensed", activeLease, parsed), before, after };
  }
  if (idempotencyReserved && idempotencyKey) {
    try {
      const boundLeaseId = roleLeaseSummary?.leaseId ?? (activeLease?.id ? String(activeLease.id) : leaseId);
      await q.query(FINALIZE_DISPENSE_IDEMPOTENCY_SQL, [
        idempotencyKey,
        boundLeaseId,
        claimId,
        requestId,
        200,
        JSON.stringify(responseBody),
      ]);
    } catch (err: any) {
      if (transactional) await rollback(); else await releaseClaimBestEffort(db, claimId, "idempotency_persist_failed");
      if (transactional) client.release();
      else await releasePendingIdempotencyBestEffort(db, idempotencyKey);
      return {
        status: 500,
        body: {
          error: "dispense_idempotency_persist_failed",
          detail: String(err?.message ?? err),
        },
      };
    }
  }
  if (transactional) {
    await client.query("COMMIT");
    client.release();
  }
  return { status: 200, body: responseBody };
}
