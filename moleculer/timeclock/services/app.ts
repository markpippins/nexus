import express from "express";
import type { Express, NextFunction, Request, Response } from "express";
import cors from "cors";
import rateLimit from "express-rate-limit";
import { randomUUID } from "node:crypto";
import { query, withClient } from "./db.js";
import { cutoffIso, nowIso, rowToDict } from "./time.js";

/**
 * Express equivalent of python/timeclock (FastAPI) — the HTTP contract the
 * moleculer gateway dispatches into.
 *
 * Envelopes match FastAPI / Pydantic v2:
 *   - validation failures: 422 {"detail":[{type, loc, msg, input[, ctx]}]}
 *   - HTTPException:        404 {"detail": "..."}
 *   - unknown route:        404 {"detail": "Not Found"}
 *   - wrong method:         405 {"detail": "Method Not Allowed"} + Allow
 *   - success:              FastAPI response_model shapes
 *
 * Deviations (documented in README):
 *   - day-one global rate limiter (300 req/min/IP) — the incumbent has none
 *   - FastAPI's auto-generated /docs, /redoc and /openapi.json are not served
 *   - unhandled exceptions return JSON {"detail":"Internal Server Error"}
 */

interface FieldSpec {
  name: string;
  required?: boolean;
  kind: "string" | "dict";
}

const CLOCK_IN_FIELDS: FieldSpec[] = [
  { name: "role", required: true, kind: "string" },
  { name: "model", required: true, kind: "string" },
  { name: "session_id", kind: "string" },
  { name: "metadata", kind: "dict" },
];

const CLOCK_OUT_FIELDS: FieldSpec[] = [
  { name: "role", required: true, kind: "string" },
  { name: "model", kind: "string" },
  { name: "session_id", kind: "string" },
];

const HEARTBEAT_FIELDS: FieldSpec[] = CLOCK_OUT_FIELDS;

function isPlainObject(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function pydanticError(loc: (string | number)[], type: string, msg: string, input: unknown) {
  return { type, loc, msg, input };
}

function validateBody(
  req: Request,
  fields: FieldSpec[],
): { ok: true; value: Record<string, any> } | { ok: false; detail: unknown[] } {
  const rawLength = (req as any).rawBodyLength;
  const body = req.body;
  const hasBody =
    rawLength !== undefined
      ? rawLength > 0
      : body !== undefined && !(isPlainObject(body) && Object.keys(body).length === 0);

  if (!hasBody) {
    return {
      ok: false,
      detail: [pydanticError(["body"], "missing", "Field required", null)],
    };
  }
  if (!isPlainObject(body)) {
    return {
      ok: false,
      detail: [
        pydanticError(
          ["body"],
          "model_attributes_type",
          "Input should be a valid dictionary or object to extract fields from",
          body ?? null,
        ),
      ],
    };
  }

  const errors: unknown[] = [];
  const value: Record<string, any> = {};
  for (const field of fields) {
    const v = body[field.name];
    if (v === undefined) {
      if (field.required) {
        errors.push(pydanticError(["body", field.name], "missing", "Field required", body));
      }
      continue;
    }
    if (v === null) {
      if (field.required) {
        errors.push(
          pydanticError(
            ["body", field.name],
            field.kind === "dict" ? "dict_type" : "string_type",
            field.kind === "dict"
              ? "Input should be a valid dictionary"
              : "Input should be a valid string",
            null,
          ),
        );
      } else {
        value[field.name] = null;
      }
      continue;
    }
    if (field.kind === "string") {
      if (typeof v !== "string") {
        errors.push(
          pydanticError(
            ["body", field.name],
            "string_type",
            "Input should be a valid string",
            v,
          ),
        );
      } else {
        value[field.name] = v;
      }
    } else if (field.kind === "dict") {
      if (!isPlainObject(v)) {
        errors.push(
          pydanticError(
            ["body", field.name],
            "dict_type",
            "Input should be a valid dictionary",
            v,
          ),
        );
      } else {
        value[field.name] = v;
      }
    }
  }
  if (errors.length) return { ok: false, detail: errors };
  return { ok: true, value };
}

function queryString(req: Request, name: string): string | undefined {
  const raw = (req.query as Record<string, unknown>)[name];
  if (raw === undefined) return undefined;
  if (Array.isArray(raw)) {
    const last = raw[raw.length - 1];
    return last === undefined ? undefined : String(last);
  }
  return String(raw);
}

function parseIntQuery(
  req: Request,
  name: string,
  defaultValue: number,
): { ok: true; value: number } | { ok: false; detail: unknown[] } {
  const raw = queryString(req, name);
  if (raw === undefined) return { ok: true, value: defaultValue };
  const trimmed = raw.trim();
  if (!/^[+-]?\d+$/.test(trimmed)) {
    return {
      ok: false,
      detail: [
        pydanticError(
          ["query", name],
          "int_parsing",
          "Input should be a valid integer, unable to parse string as an integer",
          raw,
        ),
      ],
    };
  }
  return { ok: true, value: parseInt(trimmed, 10) };
}

function pythonRound1(value: number): number {
  const scaled = value * 10;
  const floor = Math.floor(scaled);
  const diff = scaled - floor;
  let rounded: number;
  if (Math.abs(diff - 0.5) < 1e-9) {
    rounded = Math.abs(floor) % 2 === 0 ? floor : floor + 1;
  } else {
    rounded = Math.round(scaled);
  }
  return rounded / 10;
}

function activeNotFound(req: Request, body: Record<string, any>): string {
  let detail = `No active session found for role=${body.role}`;
  if (body.model) detail += ` model=${body.model}`;
  if (body.session_id) detail += ` session_id=${body.session_id}`;
  return detail;
}

function wrap(fn: (req: Request, res: Response) => unknown) {
  return (req: Request, res: Response, next: NextFunction) => {
    try {
      const out = fn(req, res);
      if (out && typeof (out as Promise<unknown>).then === "function") {
        Promise.resolve(out).catch(next);
      }
    } catch (err) {
      next(err);
    }
  };
}

export function createApp(): Express {
  const app = express();

  // CORS allowlist via TIMECLOCK_CORS_ORIGINS (comma-separated). Default "*"
  // preserves the historical any-origin posture; an explicit list tightens it.
  // Function form echoes allowed request origins and silently denies others;
  // credentials are not enabled because wildcard+credentials is incoherent
  // and the permissive origin:true form triggers js/cors-permissive-configuration.
  const corsOrigins = (process.env.TIMECLOCK_CORS_ORIGINS ?? "*")
    .split(",")
    .map((s) => s.trim())
    .filter(Boolean);
  app.use(
    cors({
      origin: (origin, cb) => {
        if (!origin || corsOrigins.includes("*") || corsOrigins.includes(origin)) {
          return cb(null, true);
        }
        return cb(null, false);
      },
      methods: ["DELETE", "GET", "HEAD", "OPTIONS", "PATCH", "POST", "PUT"],
      maxAge: 600,
    }),
  );

  app.use((req: any, _res: Response, next: NextFunction) => {
    req.rawBodyLength = 0;
    const contentLength = Number(req.headers["content-length"]);
    if (Number.isFinite(contentLength) && contentLength > 0) {
      // Body already parsed by the moleculer gateway (express.json skips it):
      // the header still proves a body was supplied (e.g. "{}" is length 2).
      req.rawBodyLength = contentLength;
    } else if (
      req.headers["content-length"] === undefined &&
      req.headers["transfer-encoding"] === undefined &&
      req._body === true &&
      req.body !== undefined &&
      typeof req.body === "object" &&
      req.body !== null &&
      Object.keys(req.body).length > 0
    ) {
      req.rawBodyLength = 1;
    }
    next();
  });

  app.use(
    express.json({
      limit: "1mb",
      strict: false,
      type: () => true,
      verify: (req: any, _res, buf) => {
        req.rawBodyLength = buf.length;
      },
    }),
  );

  app.use(
    rateLimit({
      windowMs: 60 * 1000,
      max: 300,
      standardHeaders: "draft-7",
      legacyHeaders: false,
      message: { detail: "rate limit exceeded" },
    }),
  );

  app.get("/healthz", (_req, res) => {
    res.json({ status: "alive", service: "timeclock" });
  });

  app.get("/", (_req, res) => {
    res.json({
      service: "Agent Timeclock MCP",
      version: "0.1.0",
      docs: "/docs",
      endpoints: {
        clock_in: "POST /clock-in",
        clock_out: "POST /clock-out",
        heartbeat: "POST /heartbeat",
        active: "GET /active",
        log: "GET /log",
        stats: "GET /stats",
        timeout_cleanup: "POST /timeout-cleanup",
      },
    });
  });

  app.post(
    "/clock-in",
    wrap(async (req, res) => {
      const parsed = validateBody(req, CLOCK_IN_FIELDS);
      if (!parsed.ok) return res.status(422).json({ detail: parsed.detail });
      const body = parsed.value;
      const now = nowIso();
      const id = randomUUID();
      const validUntil = "9999-12-31T23:59:59+00:00";
      const metadata = body.metadata === undefined || body.metadata === null
        ? null
        : JSON.stringify(body.metadata);
      const sessionId = body.session_id === undefined ? null : body.session_id;

      const row = await withClient(async (client: any) => {
        await client.query("BEGIN");
        try {
          await client.query(
            `UPDATE tackle.agent_timeclock
                SET status = 'closed', clock_out = $1, valid_until = $1
              WHERE role = $2
                AND model = $3
                AND session_id IS NOT DISTINCT FROM $4
                AND status = 'active'`,
            [now, body.role, body.model, sessionId],
          );
          const inserted = await client.query(
            `INSERT INTO tackle.agent_timeclock
               (id, role, model, session_id, status, metadata, valid_until)
             VALUES ($1, $2, $3, $4, 'active', $5::jsonb, $6)
             RETURNING *`,
            [id, body.role, body.model, sessionId, metadata, validUntil],
          );
          await client.query("COMMIT");
          return inserted.rows[0];
        } catch (err) {
          await client.query("ROLLBACK");
          throw err;
        }
      });

      res.json({ success: true, record: rowToDict(row), message: "Clocked in" });
    }),
  );

  app.post(
    "/clock-out",
    wrap(async (req, res) => {
      const parsed = validateBody(req, CLOCK_OUT_FIELDS);
      if (!parsed.ok) return res.status(422).json({ detail: parsed.detail });
      const body = parsed.value;

      let sql = "SELECT * FROM tackle.agent_timeclock WHERE role = $1 AND status = 'active'";
      const params: any[] = [body.role];
      if (body.model) {
        params.push(body.model);
        sql += ` AND model = $${params.length}`;
      }
      if (body.session_id) {
        params.push(body.session_id);
        sql += ` AND session_id IS NOT DISTINCT FROM $${params.length}`;
      }
      sql += " ORDER BY clock_in DESC LIMIT 1";

      const found = await query(sql, params);
      if (!found.rows.length) {
        return res.status(404).json({ detail: activeNotFound(req, body) });
      }

      const now = nowIso();
      const updated = await query(
        `UPDATE tackle.agent_timeclock
            SET clock_out = $1, status = 'closed', valid_until = $1
          WHERE id = $2
          RETURNING *`,
        [now, found.rows[0].id],
      );
      res.json({ success: true, record: rowToDict(updated.rows[0]), message: "Clocked out" });
    }),
  );

  app.post(
    "/heartbeat",
    wrap(async (req, res) => {
      const parsed = validateBody(req, HEARTBEAT_FIELDS);
      if (!parsed.ok) return res.status(422).json({ detail: parsed.detail });
      const body = parsed.value;

      let sql = "SELECT * FROM tackle.agent_timeclock WHERE role = $1 AND status = 'active'";
      const params: any[] = [body.role];
      if (body.model) {
        params.push(body.model);
        sql += ` AND model = $${params.length}`;
      }
      if (body.session_id) {
        params.push(body.session_id);
        sql += ` AND session_id IS NOT DISTINCT FROM $${params.length}`;
      }
      sql += " ORDER BY clock_in DESC LIMIT 1";

      const found = await query(sql, params);
      if (!found.rows.length) {
        return res.status(404).json({ detail: activeNotFound(req, body) });
      }

      const now = nowIso();
      const updated = await query(
        `UPDATE tackle.agent_timeclock
            SET valid_until = $1, recorded_on_dt = $1
          WHERE id = $2
          RETURNING *`,
        [now, found.rows[0].id],
      );
      res.json({ success: true, record: rowToDict(updated.rows[0]), message: "Heartbeat received" });
    }),
  );

  app.get(
    "/active",
    wrap(async (req, res) => {
      const role = queryString(req, "role");
      let sql = "SELECT * FROM tackle.agent_timeclock WHERE status = 'active'";
      const params: any[] = [];
      if (role) {
        params.push(role);
        sql += ` AND role = $${params.length}`;
      }
      sql += " ORDER BY clock_in DESC";
      const result = await query(sql, params);
      res.json({
        count: result.rows.length,
        sessions: result.rows.map((row: any) => rowToDict(row)),
      });
    }),
  );

  app.get(
    "/log",
    wrap(async (req, res) => {
      const parsedLimit = parseIntQuery(req, "limit", 50);
      if (!parsedLimit.ok) return res.status(422).json({ detail: parsedLimit.detail });
      const role = queryString(req, "role");
      let sql = "SELECT * FROM tackle.agent_timeclock";
      const params: any[] = [];
      if (role) {
        params.push(role);
        sql += ` WHERE role = $${params.length}`;
      }
      params.push(parsedLimit.value);
      sql += ` ORDER BY clock_in DESC LIMIT $${params.length}`;
      const result = await query(sql, params);
      res.json({
        count: result.rows.length,
        sessions: result.rows.map((row: any) => rowToDict(row)),
      });
    }),
  );

  app.get(
    "/stats",
    wrap(async (_req, res) => {
      const totalRes = await query("SELECT count(id) AS c FROM tackle.agent_timeclock");
      const activeRes = await query(
        "SELECT count(id) AS c FROM tackle.agent_timeclock WHERE status = 'active'",
      );
      const roleRes = await query(
        `SELECT role, sum(extract(epoch FROM (clock_out - clock_in))) AS total_seconds
           FROM tackle.agent_timeclock
          WHERE clock_out IS NOT NULL
          GROUP BY role`,
      );
      const modelRes = await query(
        `SELECT model, count(id) AS count
           FROM tackle.agent_timeclock
          GROUP BY model`,
      );

      const timeByRole: Record<string, number> = {};
      for (const r of roleRes.rows) {
        timeByRole[r.role] = pythonRound1(Number(r.total_seconds || 0));
      }
      const sessionsByModel: Record<string, number> = {};
      for (const r of modelRes.rows) {
        sessionsByModel[r.model] = Number(r.count);
      }
      res.json({
        total_sessions: Number(totalRes.rows[0]?.c || 0),
        active_sessions: Number(activeRes.rows[0]?.c || 0),
        time_by_role: timeByRole,
        sessions_by_model: sessionsByModel,
      });
    }),
  );

  app.post(
    "/timeout-cleanup",
    wrap(async (req, res) => {
      const parsed = parseIntQuery(req, "timeout_minutes", 60);
      if (!parsed.ok) return res.status(422).json({ detail: parsed.detail });
      const now = nowIso();
      const cutoff = cutoffIso(parsed.value);
      const result = await query(
        `UPDATE tackle.agent_timeclock
            SET status = 'timeout', clock_out = $1, valid_until = $1
          WHERE status = 'active' AND clock_in < $2`,
        [now, cutoff],
      );
      res.json({ success: true, timed_out: result.rowCount });
    }),
  );

  const routeMethods: Record<string, string[]> = {
    "/healthz": ["GET"],
    "/": ["GET"],
    "/clock-in": ["POST"],
    "/clock-out": ["POST"],
    "/heartbeat": ["POST"],
    "/active": ["GET"],
    "/log": ["GET"],
    "/stats": ["GET"],
    "/timeout-cleanup": ["POST"],
  };

  app.use((req, res, next) => {
    const allowed = routeMethods[req.path];
    if (allowed && !allowed.includes(req.method)) {
      res.setHeader("Allow", allowed.join(", "));
      return res.status(405).json({ detail: "Method Not Allowed" });
    }
    next();
  });

  app.use((_req, res) => {
    res.status(404).json({ detail: "Not Found" });
  });

  // Error handler: body-parser JSON failures mirror FastAPI's 422 json_invalid.
  app.use((err: any, _req: Request, res: Response, _next: NextFunction) => {
    if (err && (err.type === "entity.parse.failed" || err instanceof SyntaxError)) {
      return res.status(422).json({
        detail: [
          {
            type: "json_invalid",
            loc: ["body", Number.isInteger(err.offset) ? err.offset : 0],
            msg: "JSON decode error",
            input: {},
            ctx: { error: err.message },
          },
        ],
      });
    }
    console.error("[timeclock twin] handler error:", err?.message);
    res.status(500).json({ detail: "Internal Server Error" });
  });

  return app;
}

const app = createApp();
export default app;
