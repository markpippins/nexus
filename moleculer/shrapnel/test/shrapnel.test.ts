/**
 * Hermetic jest suite for the shrapnel twin.
 *
 * `services/db.js` is mocked at the module boundary, so no PostgreSQL is
 * needed. Everything under test is the incumbent's verbatim route stack
 * wrapped in the twin's express-app (which keeps the incumbent rate
 * limiters — under the test ceiling, 429s never fire).
 */
jest.mock("../services/db.js", () => {
  const pool = {
    connect: jest.fn(),
    on: jest.fn(),
    end: jest.fn(async () => {}),
    query: jest.fn(),
  };
  const query = jest.fn();
  const withTransaction = jest.fn();
  return {
    pool,
    query,
    withTransaction,
    dsnInfo: "postgresql://pguser:***@localhost:5432/postgres",
  };
});

import request from "supertest";
import app from "../services/express-app.js";
import { pool } from "../services/db.js";

const mockedQuery = pool.query as jest.Mock;

beforeEach(() => {
  mockedQuery.mockReset();
  mockedQuery.mockResolvedValue({ rows: [], rowCount: 0 });
});

afterAll(async () => {
  await pool.end();
});

describe("GET /health", () => {
  it("returns the incumbent envelope with ok, masked dsn and port", async () => {
    const res = await request(app).get("/health");
    expect(res.status).toBe(200);
    expect(res.body.ok).toBe(true);
    expect(res.body.dsn).toBe("postgresql://pguser:***@localhost:5432/postgres");
    expect(typeof res.body.port).toBe("string");
  });
});

describe("GET /api/health", () => {
  it("returns status healthy and the count envelope", async () => {
    mockedQuery.mockResolvedValue({
      rows: [
        {
          field_type_count: 7,
          field_count: 50,
          object_count: 10,
          value_count: 20,
          binding_count: 20,
        },
      ],
      rowCount: 1,
    });
    const res = await request(app).get("/api/health");
    expect(res.status).toBe(200);
    expect(res.body).toEqual({
      status: "healthy",
      counts: {
        field_type_count: 7,
        field_count: 50,
        object_count: 10,
        value_count: 20,
        binding_count: 20,
      },
    });
  });
});

describe("GET /api/field-types", () => {
  it("returns the field_types envelope", async () => {
    mockedQuery.mockResolvedValue({
      rows: [{ code: 1, name: "Long", pg_type: "bigint" }],
      rowCount: 1,
    });
    const res = await request(app).get("/api/field-types");
    expect(res.status).toBe(200);
    expect(res.body).toEqual({
      field_types: [{ code: 1, name: "Long", pg_type: "bigint" }],
    });
  });

  it("returns 400 on a non-integer code", async () => {
    const res = await request(app).get("/api/field-types/abc");
    expect(res.status).toBe(400);
    expect(res.body).toEqual({ error: { message: "code must be an integer 1..7" } });
  });

  it("returns 404 not_found for an absent code", async () => {
    const res = await request(app).get("/api/field-types/99");
    expect(res.status).toBe(404);
    expect(res.body).toEqual({ error: { message: "not_found" } });
  });
});

describe("GET /api/fields", () => {
  it("returns fields and passes clamped limit/offset to the query", async () => {
    mockedQuery.mockResolvedValue({ rows: [{ id: 1, property_name: "name" }], rowCount: 1 });
    const res = await request(app).get("/api/fields?limit=5&offset=2");
    expect(res.status).toBe(200);
    expect(res.body).toEqual({ fields: [{ id: 1, property_name: "name" }] });
    const [sql, args] = mockedQuery.mock.calls[0];
    expect(sql).toContain("FROM shrapnel.field");
    expect(args).toEqual([5, 2]);
  });

  it("returns 400 on a non-integer field id", async () => {
    const res = await request(app).get("/api/fields/abc");
    expect(res.status).toBe(400);
    expect(res.body).toEqual({ error: { message: "id must be integer" } });
  });

  it("returns 404 when the field is absent", async () => {
    const res = await request(app).get("/api/fields/999999999");
    expect(res.status).toBe(404);
    expect(res.body).toEqual({ error: { message: "not_found" } });
  });
});

describe("object route negatives", () => {
  it("GET /api/objects/abc → 400", async () => {
    const res = await request(app).get("/api/objects/abc");
    expect(res.status).toBe(400);
    expect(res.body).toEqual({ error: { message: "id must be integer" } });
  });

  it("GET /api/objects/:id → 404 when absent", async () => {
    const res = await request(app).get("/api/objects/999999999");
    expect(res.status).toBe(404);
    expect(res.body).toEqual({ error: { message: "not_found" } });
  });

  it("GET /api/objects/abc/values → 400", async () => {
    const res = await request(app).get("/api/objects/abc/values");
    expect(res.status).toBe(400);
    expect(res.body).toEqual({ error: { message: "id must be integer" } });
  });

  it("GET /api/objects/999999999/values → 404 when absent", async () => {
    const res = await request(app).get("/api/objects/999999999/values");
    expect(res.status).toBe(404);
    expect(res.body).toEqual({ error: { message: "not_found" } });
  });

  it("DELETE /api/objects/abc → 400 before any DB write", async () => {
    const res = await request(app).delete("/api/objects/abc");
    expect(res.status).toBe(400);
    expect(res.body).toEqual({ error: { message: "id must be integer" } });
    expect(mockedQuery).not.toHaveBeenCalled();
  });
});

describe("stereotype route negatives", () => {
  it("GET /api/stereotypes/:name → 404 with incumbent message", async () => {
    mockedQuery.mockResolvedValue({ rows: [], rowCount: 0 });
    const res = await request(app).get("/api/stereotypes/nope");
    expect(res.status).toBe(404);
    expect(res.body).toEqual({ error: { message: "stereotype 'nope' not found" } });
  });

  it("POST /api/stereotypes/revisions {} → 400 name is required before DB work", async () => {
    const res = await request(app).post("/api/stereotypes/revisions").send({});
    expect(res.status).toBe(400);
    expect(res.body).toEqual({ error: { message: "name is required" } });
    expect(mockedQuery).not.toHaveBeenCalled();
  });
});

describe("verbatim error mapping", () => {
  it("POST /api/fields {} → 500 internal_error envelope (incumbent ordering)", async () => {
    const res = await request(app).post("/api/fields").send({});
    expect(res.status).toBe(500);
    expect(res.body).toEqual({ error: { message: "internal_error" } });
  });

  it("maps PG unique violation (23505) to 409 duplicate", async () => {
    mockedQuery.mockRejectedValue({ code: "23505", detail: "dup key" });
    const res = await request(app).get("/api/fields");
    expect(res.status).toBe(409);
    expect(res.body).toEqual({ error: { message: "duplicate", details: "dup key" } });
  });
});

describe("sheets surface (schema present/absent parity)", () => {
  it("GET /api/sheets → 503 SHEETS-SCHEMA when V166 is not applied", async () => {
    mockedQuery.mockResolvedValue({ rows: [{ functions: 0, views: 0 }], rowCount: 1 });
    const res = await request(app).get("/api/sheets");
    expect(res.status).toBe(503);
    expect(res.body.error.details).toEqual({ sheets_code: "SHEETS-SCHEMA" });
  });

  it("returns rate-limit headers (draft-7) on /api routes", async () => {
    mockedQuery.mockResolvedValue({ rows: [], rowCount: 0 });
    const res = await request(app).get("/api/field-types");
    expect(res.headers["ratelimit-policy"]).toBeTruthy();
    expect(res.headers["ratelimit"]).toBeTruthy();
  });
});

describe("JSON catch-all 404", () => {
  it("returns the incumbent envelope on unmatched paths", async () => {
    const res = await request(app).get("/api/definitely/not/a/route");
    expect(res.status).toBe(404);
    expect(res.body).toEqual({ error: { message: "not_found" } });
  });
});

// ══════════════════════════════════════════════════════════════════════════
// LIVE-GATEWAY HARNESS (hermetic) — real broker + moleculer-web on an
// ephemeral port. Proves the onBeforeCall $req/$res stash, the gateway
// catch-all 404 envelope, and wrong-method behavior. No live PG/incumbent.
// ══════════════════════════════════════════════════════════════════════════
process.env.SERVICE_PORT = "0";

describe("live gateway (real broker + moleculer-web on ephemeral port)", () => {
  const UNMATCHED = "/definitely/not/a/gateway/route";
  let base = "";
  let stop = async () => {};

  beforeAll(async () => {
    const { ServiceBroker } = require("moleculer");
    const ApiService = require("../services/api.service").default;
    const TwinService = require("../services/shrapnel.service").default;
    const broker = new ServiceBroker({ transporter: null, logger: false, metrics: false });
    broker.createService(ApiService);
    broker.createService(TwinService);
    await broker.start();
    const gw = broker.getLocalService("api") as any;
    base = `http://127.0.0.1:${gw.server.address().port}`;
    stop = async () => {
      await broker.stop();
    };
  }, 30000);

  afterAll(() => stop());

  it("matched route 200 — proves the onBeforeCall $req/$res stash", async () => {
    const res = await fetch(`${base}/health`);
    expect(res.status).toBe(200);
  });

  it("unmatched path 404 — incumbent 404 shape, exact JSON", async () => {
    const res = await fetch(`${base}${UNMATCHED}`);
    expect(res.status).toBe(404);
    expect(res.headers.get("content-type")).toContain("application/json");
    expect(await res.json()).toEqual({ error: { message: "not_found" } });
  });

  it("wrong-method request 404 — GET-only aliases never 405/500", async () => {
    const res = await fetch(`${base}/health`, { method: "POST" });
    expect(res.status).toBe(404);
  });
});
