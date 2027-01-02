import rateLimit from "express-rate-limit";

/**
 * Read limiter for the attestation lookup endpoint (GET /api/attestations).
 * Scoped to this single route (mounted as route middleware in routes.ts):
 * nebula-srv is the fleet's busiest store and pre-existing routes predate
 * the scanner, so the limiter is added narrowly where new traffic lands.
 * Same posture as resolution-srv's limiter.ts: 300 req/min/IP keeps normal
 * operator/agent polling (merge-gate gate 3) well clear of the ceiling
 * while capping resource-exhaustion floods. CodeQL js/missing-rate-limiting
 * remediation — tester finding 59bdd08f / alert #711.
 */
export const attestationsLimiter = rateLimit({
  windowMs: 60 * 1000,
  max: 300,
  standardHeaders: "draft-7",
  legacyHeaders: false,
  message: { error: "nebula-srv attestation lookup rate limit exceeded" },
});

/**
 * Limiter for the governed requirement-compilation API
 * (POST /v1/capabilities/requirement-compile/compile and
 *  GET  /v1/capabilities/requirement-compile/receipts/:receiptId).
 *
 * Same posture and ceiling as attestationsLimiter — 300 req/min/IP. These
 * endpoints are the expensive ones in this surface: compile performs requirement
 * selection + evaluation and mints a durable receipt, and the receipts read
 * backs a receipt lookup. Both are the paths a flood would hit first.
 *
 * CodeQL js/missing-rate-limiting remediation for #749. This is a REPEAT of the
 * identical rule fixed six days ago in assembly-srv (`63aa4a1ae` / #694, the
 * bridges router); express-rate-limit ^7.5.1 was already a nebula-srv dependency,
 * so no new dependency was needed.
 */
export const requirementCompileLimiter = rateLimit({
  windowMs: 60 * 1000,
  max: 300,
  standardHeaders: "draft-7",
  legacyHeaders: false,
  message: { error: "nebula-srv requirement-compile rate limit exceeded" },
});

/**
 * Limiter for the kanban status-move endpoint
 * (POST /api/requirements/:id/move).
 *
 * Scoped to this route, 300 req/min/IP, same posture as the two above. It is a
 * transaction that takes an advisory lock and rewrites lifecycle state, so a
 * flood here contends on rows other callers need; the advisory lock that
 * replaced the FOR UPDATE in P4a makes the endpoint's own serialization
 * explicit, which is exactly why it should not be reachable unbounded.
 *
 * CodeQL js/missing-rate-limiting remediation (P4a).
 */
export const requirementMoveLimiter = rateLimit({
  windowMs: 60 * 1000,
  max: 300,
  standardHeaders: "draft-7",
  legacyHeaders: false,
  message: { error: "nebula-srv requirement move rate limit exceeded" },
});

/**
 * Limiter for the artifact-provenance write endpoints
 * (POST /api/artifact-provenance, DELETE /api/artifact-provenance/:id).
 *
 * Scoped to these two routes, 300 req/min/IP, same posture as the others.
 * Both writes land on the SCD4 history ledger (append-only intervals since
 * migration 073), so a flood appends or closes intervals other lineage reads
 * depend on; the POST also does insert-then-refresh against the active row.
 *
 * CodeQL js/missing-rate-limiting remediation (the POST's insert/refresh
 * rewrite moved it into new-code scope).
 */
export const artifactProvenanceLimiter = rateLimit({
  windowMs: 60 * 1000,
  max: 300,
  standardHeaders: "draft-7",
  legacyHeaders: false,
  message: { error: "nebula-srv artifact provenance rate limit exceeded" },
});

/**
 * Limiter for the P4a requirement-delete cascade endpoints
 * (DELETE /api/systems/:id, /api/subsystems/:id, /api/features/:id,
 *  DELETE /api/requirements/:id).
 *
 * Scoped to these four routes, 300 req/min/IP, same posture as the three
 * above. Each handler opens a transaction that walks the governance scope
 * and deletes leaf-first through the canonical delete guard, so a flood
 * here contends on rows other callers need; the P4a rewrite made these the
 * expensive delete paths, which is exactly why they should not be reachable
 * unbounded.
 *
 * CodeQL js/missing-rate-limiting remediation (P4a).
 */
/**
 * Limiter for the single-record point read (GET /api/agent-records/:id).
 *
 * Scoped to this route, 300 req/min/IP, same posture as the four above.
 * The handler's SELECT changed to project metadata via a shared column
 * constant, which re-armed the pre-existing js/missing-rate-limiting
 * alert on the handler as new-in-PR for CodeQL. This is the fleet's
 * established remediation (a real ceiling, not a suppression), and a
 * single-record read is exactly the cheap-but-floodable path the posture
 * exists for.
 */
export const agentRecordPointLimiter = rateLimit({
  windowMs: 60 * 1000,
  max: 300,
  standardHeaders: "draft-7",
  legacyHeaders: false,
  message: { error: "nebula-srv agent-record point read rate limit exceeded" },
});

/**
 * Limiter for the canonical agent-record write path
 * (POST /api/agent-records).
 *
 * Scoped to this route, 300 req/min/IP, same posture as the limiters above.
 * The write-time (pr, head) idempotency pass added SELECT/UPDATE statements
 * to the handler, which re-armed the pre-existing js/missing-rate-limiting
 * alert on it as new-in-PR for CodeQL — the same situation #1045 hit on the
 * point read. A real ceiling, not a suppression: the established
 * remediation. Writes here are agent-paced (attestations, records,
 * projections), so 5 req/s per IP leaves ordinary traffic and bulk backfills
 * well clear of the limit while capping a flood.
 */
export const agentRecordCreateLimiter = rateLimit({
  windowMs: 60 * 1000,
  max: 300,
  standardHeaders: "draft-7",
  legacyHeaders: false,
  message: { error: "nebula-srv agent-record create rate limit exceeded" },
});

/**
 * Limiter for the single-record repair path
 * (PATCH /api/agent-records/:id).
 *
 * Scoped to this route, 300 req/min/IP, same posture as the limiters above.
 * The run-attribution branch added a SELECT to the handler (it must know
 * whether the row already names a run before it may fill one), which re-armed
 * the pre-existing js/missing-rate-limiting alert on the handler as new-in-PR
 * for CodeQL — the same situation #1045 (point read) and #1046 (create) hit.
 * A real ceiling, not a suppression: PATCH is how bin/harness_job_backfill.py,
 * supersede-record.sh and the janitor repair rows, so it is agent-paced and
 * 5 req/s per IP leaves ordinary repair traffic well clear of the limit.
 */
export const agentRecordPatchLimiter = rateLimit({
  windowMs: 60 * 1000,
  max: 300,
  standardHeaders: "draft-7",
  legacyHeaders: false,
  message: { error: "nebula-srv agent-record patch rate limit exceeded" },
});

export const requirementDeleteCascadeLimiter = rateLimit({
  windowMs: 60 * 1000,
  max: 300,
  standardHeaders: "draft-7",
  legacyHeaders: false,
  message: { error: "nebula-srv requirement delete rate limit exceeded" },
});

// List, detail and the board feed all read the same authority. Switching
// between those paths must not give a polling client a fresh budget.
export const nativeWorkRequestLimiter = rateLimit({
  windowMs: 60 * 1000,
  max: 300,
  standardHeaders: "draft-7",
  legacyHeaders: false,
  message: { error: "WorkRequest read rate limit exceeded" },
});

/**
 * Limiter for the Fleet Release & Reconciliation Control Plane API
 * (/api/fleet/* — releases, service specs, receipts, release-status, drain-status).
 *
 * Scoped to the fleet control-plane routes, 300 req/min/IP — accommodates
 * Throttler polling (15s interval), host reconcilers (60s timer), and CLI
 * promotion polling while capping floods (CodeQL js/missing-rate-limiting).
 */
export const fleetReleaseLimiter = rateLimit({
  windowMs: 60 * 1000,
  max: 300,
  standardHeaders: "draft-7",
  legacyHeaders: false,
  message: { error: "nebula-srv fleet release control-plane rate limit exceeded" },
});

/**
 * Limiter for the Role Leases API (/api/role-leases/* — issue, list, status, consume).
 *
 * Scoped to the role-lease routes, 300 req/min/IP — accommodates concurrent
 * scoped planner/worker lease checks, renewals, and consumption while capping
 * floods (CodeQL js/missing-rate-limiting).
 */
export const roleLeasesLimiter = rateLimit({
  windowMs: 60 * 1000,
  max: 300,
  standardHeaders: "draft-7",
  legacyHeaders: false,
  message: { error: "nebula-srv role leases rate limit exceeded" },
});

/**
 * Limiter for the pull-side WorkRequest dispense endpoint
 * (POST /api/work-requests/dispense — "Pez Dispenser" stateless worker pool).
 *
 * Scoped to this single route, 300 req/min/IP — accommodates multi-worker
 * interactive and CLI pull loops while capping claim-table floods
 * (CodeQL js/missing-rate-limiting).
 */
export const workRequestDispenseLimiter = rateLimit({
  windowMs: 60 * 1000,
  max: 300,
  standardHeaders: "draft-7",
  legacyHeaders: false,
  message: { error: "nebula-srv work-request dispense rate limit exceeded" },
});

/**
 * Limiter for authenticated cross-instance correspondence endpoints
 * (/api/correspondence/reports, /receipts/:receiptId, /discovery,
 *  /admissions/evaluate, /packages).
 *
 * 300 req/min/IP — CodeQL js/missing-rate-limiting remediation.
 */
export const correspondenceLimiter = rateLimit({
  windowMs: 60 * 1000,
  max: 300,
  standardHeaders: "draft-7",
  legacyHeaders: false,
  message: { error: "nebula-srv correspondence rate limit exceeded" },
});
