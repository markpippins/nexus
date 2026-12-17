/**
 * Access gate for `GET /config/ai/resolve/:role`.
 *
 * This is the one provider-facing read that returns real `api_key` values.
 * Fail closed: unset token → 503, missing header → 401, wrong header → 403.
 */
import crypto from "crypto";
import type { RequestHandler } from "express";

export const RESOLVE_TOKEN_HEADER = "x-tackle-resolve-token";

const DISABLED_MESSAGE =
  "GET /config/ai/resolve/:role is disabled: TACKLE_RESOLVE_TOKEN is not set on tackle-srv. " +
  "Set it on tackle-srv and on the callers that need resolved provider config.";

export type ResolveAuthDecision =
  | { ok: true }
  | { ok: false; status: number; error: string };

/** Pure decision function — the gate with the expected token injected. */
export function decideResolveAuth(
  presented: string | undefined | null,
  expected: string,
): ResolveAuthDecision {
  if (!expected) return { ok: false, status: 503, error: DISABLED_MESSAGE };
  const token = (presented || "").trim();
  if (!token) {
    return { ok: false, status: 401, error: `Missing ${RESOLVE_TOKEN_HEADER} header` };
  }
  const a = Buffer.from(token, "utf8");
  const b = Buffer.from(expected, "utf8");
  if (a.length !== b.length || !crypto.timingSafeEqual(a, b)) {
    return { ok: false, status: 403, error: `Invalid ${RESOLVE_TOKEN_HEADER} header` };
  }
  return { ok: true };
}

/** Express middleware wrapping decideResolveAuth. */
export const requireResolveToken: RequestHandler = (req, res, next) => {
  const expected = (process.env.TACKLE_RESOLVE_TOKEN || "").trim();
  const decision = decideResolveAuth(req.get(RESOLVE_TOKEN_HEADER), expected);
  if (!decision.ok) {
    res.status(decision.status).json({ error: decision.error });
    return;
  }
  res.setHeader("Cache-Control", "no-store");
  next();
};
