/**
 * Express app for the peb-kernel twin.
 *
 * Mirrors the five FastAPI routes of python/peb-kernel/src/peb_kernel/api.py
 * with Starlette/FastAPI envelope shapes: compact JSON bodies, content-type
 * `application/json` (no charset), dict_type 422 validation detail, 405 with
 * Allow header, and the {"detail":"Not Found"} catch-all.
 *
 * Deliberate deviation: day-one global rate limiter (300 req/min/IP, the
 * #575 fleet posture; the Python incumbent carries none) and a 5MB body cap.
 * Envelopes below the limiter ceiling are unchanged.
 */
import express from "express";
import type { Express, NextFunction, Request, Response } from "express";
import cors from "cors";
import rateLimit from "express-rate-limit";
import { AdmissionController } from "./controller.js";
import { PebGovernanceEngine } from "./engine.js";
import { ResolutionExecutionClaimAdapter } from "./adapters.js";
import { InMemoryPebStore, PostgresPebStore, storeFromEnvironment } from "./store.js";

export interface AppOptions {
  store?: InMemoryPebStore | PostgresPebStore;
  controller?: AdmissionController;
  limiter?: boolean;
}

const MAX_BODY_BYTES = 5 * 1024 * 1024;
const JSON_CONTENT_TYPE = "application/json";

function respondJson(res: Response, status: number, body: unknown): void {
  if (res.headersSent) return;
  res.statusCode = status;
  res.setHeader("Content-Type", JSON_CONTENT_TYPE);
  res.end(JSON.stringify(body));
}

function parseBody(req: Request):
  | { ok: true; payload: Record<string, any> | null }
  | { ok: false; status: number; body: Record<string, any> } {
  const raw: string = (req as any).rawBody ?? "";
  if (raw.length === 0) return { ok: true, payload: null };
  const contentType = String(req.headers["content-type"] || "")
    .split(";")[0]
    .trim()
    .toLowerCase();
  const isJson = contentType === "application/json" || contentType.endsWith("+json");
  if (!isJson) {
    return {
      ok: false,
      status: 422,
      body: {
        detail: [
          {
            type: "dict_type",
            loc: ["body"],
            msg: "Input should be a valid dictionary",
            input: raw,
          },
        ],
      },
    };
  }
  let parsed: unknown;
  try {
    parsed = JSON.parse(raw);
  } catch {
    return {
      ok: false,
      status: 422,
      body: {
        detail: [
          {
            type: "json_invalid",
            loc: ["body", 0],
            msg: "JSON decode error",
            input: {},
            ctx: { error: "Expecting value" },
          },
        ],
      },
    };
  }
  if (parsed === null) return { ok: true, payload: null };
  if (typeof parsed !== "object" || Array.isArray(parsed)) {
    return {
      ok: false,
      status: 422,
      body: {
        detail: [
          {
            type: "dict_type",
            loc: ["body"],
            msg: "Input should be a valid dictionary",
            input: parsed,
          },
        ],
      },
    };
  }
  return { ok: true, payload: parsed as Record<string, any> };
}

export function createPebKernelApp(options: AppOptions = {}): Express {
  const store = options.store ?? storeFromEnvironment();
  const controller =
    options.controller ??
    new AdmissionController(
      new PebGovernanceEngine(store, {
        resolutionClaimAdapter: new ResolutionExecutionClaimAdapter(
          (store as any).dsn ?? undefined,
        ),
      }),
    );

  const app = express();
  app.disable("x-powered-by");
  app.use(cors());

  if (options.limiter !== false) {
    app.use(
      rateLimit({
        windowMs: 60 * 1000,
        max: 300,
        standardHeaders: "draft-7",
        legacyHeaders: false,
        message: { detail: "Too Many Requests" },
      }),
    );
  }

  // Raw body collector: FastAPI parses JSON only for JSON content-types and
  // surfaces raw strings as dict_type 422 otherwise (unlike express.json,
  // which silently leaves req.body empty for other content-types).
  app.use((req: Request, res: Response, next: NextFunction) => {
    const chunks: Buffer[] = [];
    let size = 0;
    let aborted = false;
    req.on("data", (chunk: Buffer) => {
      if (aborted) return;
      size += chunk.length;
      if (size > MAX_BODY_BYTES) {
        aborted = true;
        respondJson(res, 413, { detail: "Request Entity Too Large" });
        req.resume();
        return;
      }
      chunks.push(chunk);
    });
    req.on("end", () => {
      if (aborted) return;
      (req as any).rawBody = Buffer.concat(chunks).toString("utf8");
      next();
    });
    req.on("error", (err) => {
      if (!aborted) next(err);
    });
  });

  app.post("/api/v1/peb/transaction", async (req: Request, res: Response, next: NextFunction) => {
    try {
      const parsed = parseBody(req);
      if (!parsed.ok) return respondJson(res, parsed.status, parsed.body);
      const result = await controller.submitTransaction(parsed.payload);
      respondJson(res, result.statusCode, result.body);
    } catch (err) {
      next(err);
    }
  });

  app.get("/actuator/health", async (_req: Request, res: Response, next: NextFunction) => {
    try {
      const result = await controller.health();
      respondJson(res, result.statusCode, result.body);
    } catch (err) {
      next(err);
    }
  });

  app.get("/api/v1/peb/state/hash", async (_req: Request, res: Response, next: NextFunction) => {
    try {
      const result = await controller.stateHash();
      respondJson(res, result.statusCode, result.body);
    } catch (err) {
      next(err);
    }
  });

  app.post("/api/v1/peb/capabilities", async (req: Request, res: Response, next: NextFunction) => {
    try {
      const parsed = parseBody(req);
      if (!parsed.ok) return respondJson(res, parsed.status, parsed.body);
      const result = await controller.registerCapability(parsed.payload);
      respondJson(res, result.statusCode, result.body);
    } catch (err) {
      next(err);
    }
  });

  app.get("/api/v1/peb/capabilities", async (_req: Request, res: Response, next: NextFunction) => {
    try {
      const result = await controller.listCapabilities();
      respondJson(res, result.statusCode, result.body);
    } catch (err) {
      next(err);
    }
  });

  const allowedMethods: Record<string, string[]> = {
    "/api/v1/peb/transaction": ["POST"],
    "/actuator/health": ["GET"],
    "/api/v1/peb/state/hash": ["GET"],
    "/api/v1/peb/capabilities": ["GET", "POST"],
  };

  app.use((req: Request, res: Response) => {
    const path = (req.path || "").replace(/\/+$/, "") || "/";
    const allowed = allowedMethods[path];
    if (allowed && !allowed.includes(req.method)) {
      res.setHeader("Allow", allowed.join(", "));
      return respondJson(res, 405, { detail: "Method Not Allowed" });
    }
    respondJson(res, 404, { detail: "Not Found" });
  });

  // FastAPI's default unhandled-exception response is plain text 500.
  app.use((err: any, _req: Request, res: Response, _next: NextFunction) => {
    console.error("[peb-kernel twin] handler error:", err?.message || err);
    if (res.headersSent) return;
    res.statusCode = 500;
    res.setHeader("Content-Type", "text/plain; charset=utf-8");
    res.end("Internal Server Error");
  });

  return app;
}

const app = createPebKernelApp();
export default app;
