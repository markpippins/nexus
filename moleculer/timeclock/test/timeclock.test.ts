/**
 * Hermetic jest suite for the timeclock twin.
 *
 * `services/db.js` is mocked at the module boundary, so no PostgreSQL is
 * needed. The Express app reproduces python/timeclock's FastAPI contract:
 * exact bodies/status codes for reads, validation negatives that reject
 * before any SQL, and the write envelopes with staged DB rows.
 */
jest.mock("../services/db.js", () => {
  const pool = {
    connect: jest.fn(),
    on: jest.fn(),
    end: jest.fn(async () => {}),
    query: jest.fn(),
  };
  return {
    pool,
    query: jest.fn(),
    withClient: jest.fn(),
  };
});

import request from "supertest";
import app, { createApp } from "../services/app.js";
import { query, withClient } from "../services/db.js";

const mockedQuery = query as jest.Mock;
const mockedWithClient = withClient as jest.Mock;

function makeRow(overrides: Record<string, unknown> = {}) {
  return {
    id: "11111111-1111-1111-1111-111111111111",
    role: "builder",
    model: "big-pickle",
    session_id: null,
    clock_in: "2026-12-16 21:38:49.140556+00",
    clock_out: null,
    status: "active",
    metadata: null,
    ...overrides,
  };
}

beforeEach(() => {
  mockedQuery.mockReset();
  mockedWithClient.mockReset();
});

describe("cors", () => {
  it("echoes a request origin without credentials and clears js/cors-permissive-configuration", async () => {
    const prev = process.env.TIMECLOCK_CORS_ORIGINS;
    delete process.env.TIMECLOCK_CORS_ORIGINS;
    try {
      const fresh = createApp();
      const res = await request(fresh)
        .options("/healthz")
        .set("Origin", "http://localhost:4200")
        .set("Access-Control-Request-Method", "GET");
      expect(res.headers["access-control-allow-origin"]).toBe("http://localhost:4200");
      expect(res.headers["access-control-allow-credentials"]).toBeUndefined();
    } finally {
      if (prev === undefined) delete process.env.TIMECLOCK_CORS_ORIGINS;
      else process.env.TIMECLOCK_CORS_ORIGINS = prev;
    }
  });

  it("passes a no-Origin request through", async () => {
    const res = await request(app).get("/healthz");
    expect(res.status).toBe(200);
  });

  it("silently denies a non-allowlisted origin when TIMECLOCK_CORS_ORIGINS pins a list", async () => {
    const prev = process.env.TIMECLOCK_CORS_ORIGINS;
    process.env.TIMECLOCK_CORS_ORIGINS = "http://good.local";
    try {
      const fresh = createApp();
      const denied = await request(fresh)
        .options("/healthz")
        .set("Origin", "http://evil.local")
        .set("Access-Control-Request-Method", "GET");
      expect(denied.headers["access-control-allow-origin"]).toBeUndefined();
      const allowed = await request(fresh)
        .options("/healthz")
        .set("Origin", "http://good.local")
        .set("Access-Control-Request-Method", "GET");
      expect(allowed.headers["access-control-allow-origin"]).toBe("http://good.local");
    } finally {
      if (prev === undefined) delete process.env.TIMECLOCK_CORS_ORIGINS;
      else process.env.TIMECLOCK_CORS_ORIGINS = prev;
    }
  });
});

describe("fastapi parity reads", () => {
  it("GET /healthz returns the exact body", async () => {
    const res = await request(app).get("/healthz");
    expect(res.status).toBe(200);
    expect(res.body).toEqual({ status: "alive", service: "timeclock" });
  });

  it("GET / returns the exact service root", async () => {
    const res = await request(app).get("/");
    expect(res.status).toBe(200);
    expect(res.body).toEqual({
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

  it("GET /active returns count + serialized sessions", async () => {
    mockedQuery.mockResolvedValue({ rows: [makeRow()], rowCount: 1 });
    const res = await request(app).get("/active?role=builder");
    expect(res.status).toBe(200);
    expect(res.body.count).toBe(1);
    expect(res.body.sessions[0]).toEqual({
      id: "11111111-1111-1111-1111-111111111111",
      role: "builder",
      model: "big-pickle",
      session_id: null,
      clock_in: "2026-12-16T21:38:49.140556+00:00",
      clock_out: null,
      status: "active",
      metadata: null,
      duration_seconds: expect.any(Number),
    });
    expect(mockedQuery.mock.calls[0][0]).toContain("status = 'active'");
    expect(mockedQuery.mock.calls[0][0]).toContain("AND role = $1");
    expect(mockedQuery.mock.calls[0][1]).toEqual(["builder"]);
  });

  it("GET /active without role has no role filter", async () => {
    mockedQuery.mockResolvedValue({ rows: [], rowCount: 0 });
    const res = await request(app).get("/active");
    expect(res.status).toBe(200);
    expect(res.body).toEqual({ count: 0, sessions: [] });
    expect(mockedQuery.mock.calls[0][1]).toEqual([]);
  });

  it("GET /log applies role + limit", async () => {
    mockedQuery.mockResolvedValue({ rows: [makeRow({ status: "closed", clock_out: "2026-12-16 22:00:00+00" })], rowCount: 1 });
    const res = await request(app).get("/log?role=builder&limit=3");
    expect(res.status).toBe(200);
    expect(res.body.count).toBe(1);
    expect(res.body.sessions[0].clock_out).toBe("2026-12-16T22:00:00+00:00");
    expect(mockedQuery.mock.calls[0][0]).toContain("LIMIT $2");
    expect(mockedQuery.mock.calls[0][1]).toEqual(["builder", 3]);
  });

  it("GET /log defaults limit to 50", async () => {
    mockedQuery.mockResolvedValue({ rows: [], rowCount: 0 });
    await request(app).get("/log");
    expect(mockedQuery.mock.calls[0][1]).toEqual([50]);
  });

  it("GET /stats folds aggregate rows with python rounding", async () => {
    mockedQuery
      .mockResolvedValueOnce({ rows: [{ c: "5" }], rowCount: 1 })
      .mockResolvedValueOnce({ rows: [{ c: "2" }], rowCount: 1 })
      .mockResolvedValueOnce({
        rows: [
          { role: "a", total_seconds: "12.34" },
          { role: "b", total_seconds: null },
        ],
        rowCount: 2,
      })
      .mockResolvedValueOnce({ rows: [{ model: "m", count: "3" }], rowCount: 1 });

    const res = await request(app).get("/stats");
    expect(res.status).toBe(200);
    expect(res.body).toEqual({
      total_sessions: 5,
      active_sessions: 2,
      time_by_role: { a: 12.3, b: 0 },
      sessions_by_model: { m: 3 },
    });
  });
});

describe("fastapi validation negatives (reject before any SQL)", () => {
  it.each([
    ["POST /clock-in {}", "post", "/clock-in", {}, [
      { type: "missing", loc: ["body", "role"], msg: "Field required", input: {} },
      { type: "missing", loc: ["body", "model"], msg: "Field required", input: {} },
    ]],
    ["POST /clock-in missing model", "post", "/clock-in", { role: "x" }, [
      { type: "missing", loc: ["body", "model"], msg: "Field required", input: { role: "x" } },
    ]],
    ["POST /clock-in wrong types", "post", "/clock-in", { role: 123, model: null }, [
      { type: "string_type", loc: ["body", "role"], msg: "Input should be a valid string", input: 123 },
      { type: "string_type", loc: ["body", "model"], msg: "Input should be a valid string", input: null },
    ]],
    ["POST /clock-in bad metadata", "post", "/clock-in", { role: "x", model: "m", metadata: [] }, [
      { type: "dict_type", loc: ["body", "metadata"], msg: "Input should be a valid dictionary", input: [] },
    ]],
    ["POST /clock-out {}", "post", "/clock-out", {}, [
      { type: "missing", loc: ["body", "role"], msg: "Field required", input: {} },
    ]],
    ["POST /heartbeat {}", "post", "/heartbeat", {}, [
      { type: "missing", loc: ["body", "role"], msg: "Field required", input: {} },
    ]],
  ])("%s → 422", async (_label, method, url, body, detail) => {
    const res = await (request(app) as any)[method](url).send(body);
    expect(res.status).toBe(422);
    expect(res.body).toEqual({ detail });
    expect(mockedQuery).not.toHaveBeenCalled();
    expect(mockedWithClient).not.toHaveBeenCalled();
  });

  it("POST /clock-in with no body → missing body error", async () => {
    const res = await request(app).post("/clock-in");
    expect(res.status).toBe(422);
    expect(res.body).toEqual({
      detail: [{ type: "missing", loc: ["body"], msg: "Field required", input: null }],
    });
    expect(mockedWithClient).not.toHaveBeenCalled();
  });

  it.each([
    ["GET /log?limit=abc", "/log?limit=abc"],
    ["GET /log?limit=1.5", "/log?limit=1.5"],
    ["POST /timeout-cleanup?timeout_minutes=abc", "/timeout-cleanup?timeout_minutes=abc"],
  ])("%s → 422 int_parsing", async (_label, url) => {
    const method = url.startsWith("/timeout-cleanup") ? request(app).post(url) : request(app).get(url);
    const res = await method;
    expect(res.status).toBe(422);
    expect(res.body.detail[0].type).toBe("int_parsing");
    expect(res.body.detail[0].loc[0]).toBe("query");
    expect(mockedQuery).not.toHaveBeenCalled();
  });
});

describe("clock-in", () => {
  it("supersedes same-identity active rows and inserts a fresh row", async () => {
    const inserted = makeRow({ id: "22222222-2222-2222-2222-222222222222", metadata: { a: 1 } });
    const calls: Array<[string, any[]]> = [];
    const client = {
      query: jest.fn(async (sql: string, params?: any[]) => {
        calls.push([sql, params ?? []]);
        if (sql.includes("INSERT")) return { rows: [inserted], rowCount: 1 };
        return { rows: [], rowCount: 1 };
      }),
    };
    mockedWithClient.mockImplementation(async (fn: any) => fn(client));

    const res = await request(app)
      .post("/clock-in")
      .send({ role: "builder", model: "big-pickle", metadata: { a: 1 } });

    expect(res.status).toBe(200);
    expect(res.body.success).toBe(true);
    expect(res.body.message).toBe("Clocked in");
    expect(res.body.record).toEqual({
      id: "22222222-2222-2222-2222-222222222222",
      role: "builder",
      model: "big-pickle",
      session_id: null,
      clock_in: "2026-12-16T21:38:49.140556+00:00",
      clock_out: null,
      status: "active",
      metadata: { a: 1 },
      duration_seconds: expect.any(Number),
    });
    expect(calls.map((c) => c[0].trim().split(/\s+/)[0])).toEqual([
      "BEGIN",
      "UPDATE",
      "INSERT",
      "COMMIT",
    ]);
    const update = calls[1];
    expect(update[0]).toContain("session_id IS NOT DISTINCT FROM $4");
    expect(update[1]).toEqual([expect.any(String), "builder", "big-pickle", null]);
    const insert = calls[2];
    expect(insert[1]).toEqual([
      expect.any(String),
      "builder",
      "big-pickle",
      null,
      JSON.stringify({ a: 1 }),
      "9999-12-31T23:59:59+00:00",
    ]);
  });

  it("rolls back on insert failure", async () => {
    const calls: string[] = [];
    const client = {
      query: jest.fn(async (sql: string) => {
        calls.push(sql.trim().split(/\s+/)[0]);
        if (sql.includes("INSERT")) throw new Error("db boom");
        return { rows: [], rowCount: 0 };
      }),
    };
    mockedWithClient.mockImplementation(async (fn: any) => fn(client));

    const res = await request(app).post("/clock-in").send({ role: "builder", model: "m" });
    expect(res.status).toBe(500);
    expect(res.body).toEqual({ detail: "Internal Server Error" });
    expect(calls).toContain("ROLLBACK");
  });
});

describe("clock-out", () => {
  it("404s with the incumbent detail when no active session exists", async () => {
    mockedQuery.mockResolvedValue({ rows: [], rowCount: 0 });
    const res = await request(app)
      .post("/clock-out")
      .send({ role: "ghost", model: "m1", session_id: "s1" });
    expect(res.status).toBe(404);
    expect(res.body).toEqual({
      detail: "No active session found for role=ghost model=m1 session_id=s1",
    });
    expect(mockedQuery).toHaveBeenCalledTimes(1);
    const [sql, params] = mockedQuery.mock.calls[0];
    expect(sql).toContain("session_id IS NOT DISTINCT FROM $3");
    expect(params).toEqual(["ghost", "m1", "s1"]);
  });

  it("closes the most recent active row and returns duration_seconds", async () => {
    const open = makeRow();
    const closed = {
      ...open,
      status: "closed",
      clock_out: "2026-12-16 21:39:49.640556+00",
    };
    mockedQuery
      .mockResolvedValueOnce({ rows: [open], rowCount: 1 })
      .mockResolvedValueOnce({ rows: [closed], rowCount: 1 });

    const res = await request(app).post("/clock-out").send({ role: "builder" });
    expect(res.status).toBe(200);
    expect(res.body.success).toBe(true);
    expect(res.body.message).toBe("Clocked out");
    expect(res.body.record.status).toBe("closed");
    expect(res.body.record.clock_out).toBe("2026-12-16T21:39:49.640556+00:00");
    expect(res.body.record.duration_seconds).toBeCloseTo(60.5, 6);
  });
});

describe("heartbeat", () => {
  it("404s with identity narrowed detail", async () => {
    mockedQuery.mockResolvedValue({ rows: [], rowCount: 0 });
    const res = await request(app).post("/heartbeat").send({ role: "ghost", model: "m1" });
    expect(res.status).toBe(404);
    expect(res.body).toEqual({ detail: "No active session found for role=ghost model=m1" });
    expect(mockedQuery.mock.calls[0][1]).toEqual(["ghost", "m1"]);
  });

  it("touches valid_until and recorded_on_dt", async () => {
    const open = makeRow();
    mockedQuery
      .mockResolvedValueOnce({ rows: [open], rowCount: 1 })
      .mockResolvedValueOnce({ rows: [open], rowCount: 1 });

    const res = await request(app).post("/heartbeat").send({ role: "builder" });
    expect(res.status).toBe(200);
    expect(res.body.message).toBe("Heartbeat received");
    expect(res.body.record.status).toBe("active");
    const [sql, params] = mockedQuery.mock.calls[1];
    expect(sql).toContain("recorded_on_dt = $1");
    expect(params).toEqual([expect.any(String), open.id]);
  });
});

describe("timeout-cleanup", () => {
  it("returns the updated row count", async () => {
    mockedQuery.mockResolvedValue({ rows: [], rowCount: 4 });
    const res = await request(app).post("/timeout-cleanup?timeout_minutes=30");
    expect(res.status).toBe(200);
    expect(res.body).toEqual({ success: true, timed_out: 4 });
    const [sql, params] = mockedQuery.mock.calls[0];
    expect(sql).toContain("status = 'timeout'");
    expect(params[0]).toEqual(expect.any(String));
    expect(params[1]).toEqual(expect.any(String));
  });

  it("defaults timeout_minutes to 60", async () => {
    mockedQuery.mockResolvedValue({ rows: [], rowCount: 0 });
    const res = await request(app).post("/timeout-cleanup");
    expect(res.status).toBe(200);
    expect(res.body).toEqual({ success: true, timed_out: 0 });
  });
});

describe("routing boundaries", () => {
  it("unknown route → 404 FastAPI detail", async () => {
    const res = await request(app).get("/nope");
    expect(res.status).toBe(404);
    expect(res.body).toEqual({ detail: "Not Found" });
  });

  it("wrong method → 405 with Allow", async () => {
    const res = await request(app).post("/active");
    expect(res.status).toBe(405);
    expect(res.body).toEqual({ detail: "Method Not Allowed" });
    expect(res.headers.allow).toBe("GET");
  });
});
