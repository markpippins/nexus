/**
 * resolve-auth.ts — access gate for `GET /config/ai/resolve/:role`.
 *
 * Why this route is special: every other provider-facing read masks
 * `providers.api_key` (see `MASKED_API_KEY` in db.ts). This one deliberately
 * cannot — it is the machine credential channel `python/tackle`'s agent_chat
 * uses to call the provider directly — so the endpoint itself is what has to
 * be locked down. tackle-srv listens without auth and with permissive CORS,
 * so before this gate any process (or browser page) that could reach the port
 * could read a live provider key in plaintext.
 *
 * Posture: fail closed.
 *   - `TACKLE_RESOLVE_TOKEN` unset  → 503. The route is disabled, not open.
 *   - token set, header missing     → 401.
 *   - token set, header wrong       → 403.
 *   - token set, header matching    → handler runs (Cache-Control: no-store).
 *
 * Callers that legitimately need the key hold the same secret:
 * python/tackle (`TACKLE_RESOLVE_TOKEN`), tackle-mcp (forwards it to this
 * service) and the shell harnesses. Comparison is constant-time so the gate
 * cannot be probed byte-by-byte.
 */
import crypto from "crypto";
import type { RequestHandler } from "express";

export const RESOLVE_TOKEN_HEADER = "x-tackle-resolve-token";

const DISABLED_MESSAGE =
  "GET /config/ai/resolve/:role is disabled: TACKLE_RESOLVE_TOKEN is not set on tackle-srv. " +
  "Set it on tackle-srv and on the callers that need resolved provider config.";

/** The token this service expects, read per request (never cached). */
export function configuredResolveToken(): string {
  return (process.env.TACKLE_RESOLVE_TOKEN || "").trim();
}

/** Constant-time comparison; unequal lengths short-circuit (length leaks only). */
function tokensMatch(presented: string, expected: string): boolean {
  const a = Buffer.from(presented, "utf8");
  const b = Buffer.from(expected, "utf8");
  if (a.length !== b.length) return false;
  return crypto.timingSafeEqual(a, b);
}

export type ResolveAuthDecision =
  | { ok: true }
  | { ok: false; status: number; error: string };

/**
 * Pure decision function — the whole gate, with the expected token injected so
 * it is testable without touching process.env or an HTTP server.
 */
export function decideResolveAuth(
  presented: string | undefined | null,
  expected: string,
): ResolveAuthDecision {
  if (!expected) return { ok: false, status: 503, error: DISABLED_MESSAGE };
  const token = (presented || "").trim();
  if (!token) return { ok: false, status: 401, error: `Missing ${RESOLVE_TOKEN_HEADER} header` };
  if (!tokensMatch(token, expected)) {
    return { ok: false, status: 403, error: `Invalid ${RESOLVE_TOKEN_HEADER} header` };
  }
  return { ok: true };
}

/** Express middleware wrapping decideResolveAuth. */
export const requireResolveToken: RequestHandler = (req, res, next) => {
  const decision = decideResolveAuth(req.get(RESOLVE_TOKEN_HEADER), configuredResolveToken());
  if (!decision.ok) {
    res.status(decision.status).json({ error: decision.error });
    return;
  }
  // Credentials in the body: never let a proxy or browser cache them.
  res.setHeader("Cache-Control", "no-store");
  next();
};
