import { Router } from "express";
import crypto from "crypto";
import rateLimit from "express-rate-limit";
import { getResolvedRoleConfig } from "../tackle-client";

/**
 * `GET /config/ai/resolve/:role` — the resolved role config, including the
 * real provider `api_key` that `python/tackle`'s agent_chat hands to the
 * provider.
 *
 * The route is gated: tackle-srv requires `x-tackle-resolve-token` on its own
 * copy, and this service forwards that token upstream, so an ungated route
 * here would be an unauthenticated proxy around tackle-srv's gate. Posture is
 * fail closed — no configured token ⇒ 503 (disabled, not open), missing header
 * ⇒ 401, wrong header ⇒ 403, match ⇒ handler. Comparison is constant-time so
 * the secret cannot be probed byte-by-byte.
 *
 * The route lives in its own module so it can be exercised with supertest;
 * importing index.ts would open the PG/Redis connections and bind the port.
 */

const TOKEN_HEADER = "x-tackle-resolve-token";

function tokenMatches(presented: string, expected: string): boolean {
  const a = Buffer.from(presented, "utf8");
  const b = Buffer.from(expected, "utf8");
  // Unequal lengths short-circuit; the length comparison leaks only length.
  return a.length === b.length && crypto.timingSafeEqual(a, b);
}

export function createResolveRouter(): Router {
  const router = Router();

  // A credential-bearing route that verifies a secret is also a guessing
  // surface, so it is rate-limited ahead of the check (CodeQL
  // js/missing-rate-limiting; same 300/minute window as tackle-srv).
  const limiter = rateLimit({
    windowMs: 60 * 1000,
    max: 300,
    standardHeaders: "draft-7",
    legacyHeaders: false,
    message: { error: "tackle-mcp resolve rate limit exceeded" },
  });

  router.get(
    "/config/ai/resolve/:role",
    limiter,
    (req, res, next) => {
      const expected = (process.env.TACKLE_RESOLVE_TOKEN || "").trim();
      if (!expected) {
        res.status(503).json({
          error:
            "GET /config/ai/resolve/:role is disabled: TACKLE_RESOLVE_TOKEN is not set on tackle-mcp.",
        });
        return;
      }

      const presented = (req.get(TOKEN_HEADER) || "").trim();
      if (!presented) {
        res.status(401).json({ error: `Missing ${TOKEN_HEADER} header` });
        return;
      }
      if (!tokenMatches(presented, expected)) {
        res.status(403).json({ error: `Invalid ${TOKEN_HEADER} header` });
        return;
      }

      // The body is a credential: never let a proxy or browser cache it.
      res.setHeader("Cache-Control", "no-store");
      next();
    },
    async (req, res) => {
      try {
        const role = String(req.params.role);
        const config = await getResolvedRoleConfig(role);
        if (!config) {
          res.status(404).json({ error: `No config found for role '${role}'` });
          return;
        }
        res.json(config);
      } catch (e: any) {
        res.status(500).json({ error: e.message });
      }
    },
  );

  return router;
}
