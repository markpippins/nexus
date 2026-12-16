import express from "express";
import type { Express } from "express";
import cors from "cors";
import rateLimit from "express-rate-limit";
import dotenv from "dotenv";
import { errorHandler } from "./http.js";
import { linksRouter } from "./routes/links.js";
import { segmentSetsRouter } from "./routes/segment-sets.js";
import { initPool, getPool } from "./db.js";

dotenv.config({ path: "../../.env" });
dotenv.config({ path: ".env" });

/**
 * The incumbent's Express app, verbatim — built by this module instead of
 * index.ts so the moleculer gateway can dispatch into it.
 *
 * Mirrors the incumbent's createApp() (index.ts) exactly:
 *   - cors allowlist (SUBSTANCE_CORS_ORIGINS, default "*" → any-origin
 *     echo; function form clears js/cors-permissive-configuration),
 *     express.json 10mb — kept in verbatim parity with the incumbent's
 *     createApp() (backfill-ledger entry 1: the backfill reached the twin
 *     in the same change as the incumbent)
 *   - /healthz liveness — NO DB probe (incumbent /healthz is static
 *     {status:"ok"}; the DB preflight lived in start(), which the broker
 *     replaces). Parity keeps the static envelope.
 *   - segment-sets router at /segment-sets; links router at root (the
 *     /{domain_type}/{domain_id}/segment-sets surface) — same mounting and
 *     route ORDER as the incumbent (from-segments before the UUID parser)
 *
 * Deviations from typescript/substance-srv/src/index.ts:
 *   - no app.listen / DB preflight / heartbeat loop / pg-notify listener /
 *     SIGTERM shutdown (the broker owns lifecycle; parity surface is
 *     HTTP-only). The heartbeat (registry :8085, id 117) and the
 *     segment_expired cache invalidation listener are process background
 *     subsystems, not HTTP contract; the twin leaves them to the incumbent
 *     and relies on the Redis TTL as the staleness bound, exactly as the
 *     listener itself documents.
 *   - DAY-ONE ADDITION: global rate limiter (300 req/min/IP — same posture
 *     as the PR #575 family; the incumbent carries none). Additive;
 *     envelopes below the 429 ceiling are byte-identical.
 */
const app: Express = express();

// CORS allowlist — identical form to the incumbent's createApp()
// (SUBSTANCE_CORS_ORIGINS, default "*" → historical any-origin posture;
// function form echoes the request origin, silently denies unlisted
// origins, and drops the incoherent wildcard+credentials combination).
const CORS_ORIGINS = (process.env.SUBSTANCE_CORS_ORIGINS ?? "*")
  .split(",")
  .map((s) => s.trim())
  .filter(Boolean);
app.use(
  cors({
    origin: (origin, cb) => {
      if (!origin || CORS_ORIGINS.includes("*") || CORS_ORIGINS.includes(origin)) return cb(null, true);
      return cb(null, false); // no-Origin (curl/same-origin) and allowlisted pass; others silent-deny
    },
  }),
);
app.use(express.json({ limit: "10mb" }));

// FastAPI/uvicorn sends `application/json` without a charset parameter, while
// Express appends `; charset=utf-8` on every res.json()/res.send(). Rewrite the
// header just before the response flushes so JSON responses match byte-for-byte.
app.use((_req, res, next) => {
  const end = res.end.bind(res);
  (res as any).end = (...args: any[]) => {
    const ct = res.getHeader("Content-Type");
    if (typeof ct === "string" && ct.toLowerCase() === "application/json; charset=utf-8") {
      res.setHeader("Content-Type", "application/json");
    }
    return (end as any)(...args);
  };
  next();
});

app.use(
  rateLimit({
    windowMs: 60 * 1000,
    max: 300,
    standardHeaders: "draft-7",
    legacyHeaders: false,
    message: { detail: "substance-srv rate limit exceeded" },
  }),
);

app.get("/healthz", (_req, res) => {
  res.json({ status: "ok" });
});

// Same mounting and order as the incumbent's createApp():
// segment-sets carries its prefix; the domain-links router is mounted at root.
app.use("/segment-sets", segmentSetsRouter);
app.use("/", linksRouter);

// FastAPI's unmatched-route response: 404 {"detail":"Not Found"} as JSON.
app.use((_req, res) => {
  res.status(404).json({ detail: "Not Found" });
});

app.use(errorHandler());

export default app;

// Exported for the service module: the incumbent lazily initialises the pool
// on first query; the twin initialises it eagerly at service start so the
// first canary request behaves like a warm incumbent.
export function ensureDb(): void {
  try {
    getPool();
  } catch {
    initPool();
  }
}
