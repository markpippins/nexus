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
 */
export const workRequestDispenseLimiter = rateLimit({
  windowMs: 60 * 1000,
  max: 300,
  standardHeaders: "draft-7",
  legacyHeaders: false,
  message: { error: "nebula-srv work-request dispense rate limit exceeded" },
});
