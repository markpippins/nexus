import express from "express";
import type { Express } from "express";
import cors from "cors";
import dotenv from "dotenv";
import { routes } from "./routes/index.js";
import { errorHandler, notFoundHandler } from "./error-handler.js";
import { dsnInfo } from "./db.js";
import { apiLimiter } from "./lib/rate-limit.js";

dotenv.config({ path: "../../.env" });
dotenv.config({ path: ".env" });

/**
 * The incumbent's Express app, verbatim — built by this module instead of
 * src/index.js so the moleculer gateway can dispatch into it.
 *
 * Deviations from typescript/shrapnel/src/index.js:
 *   - no app.listen / heartbeat / process-level handlers (the broker owns
 *     lifecycle; parity surface is HTTP-only)
 *   - imports carry .js extensions (NodeNext compilation)
 *   - PORT falls back to SERVICE_PORT so the /health port field is the port
 *     the twin is actually bound to when SHRAPNEL_SRV_PORT is unset
 *   - the incumbent's own apiLimiter / writeLimiter are kept verbatim
 */
const PORT =
  process.env.SHRAPNEL_SRV_PORT || process.env.SERVICE_PORT || "3110";

const app: Express = express();

app.use(cors());
app.use(express.json({ limit: "4mb" }));

// Global rate limit for every /api route (verbatim lib/rate-limit.js).
app.use(apiLimiter);

app.get("/health", (_req, res) => res.json({ ok: true, dsn: dsnInfo, port: PORT }));

app.use("/api", routes);

app.use(notFoundHandler);
app.use(errorHandler);

export default app;
