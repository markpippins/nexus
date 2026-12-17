/**
 * Hermetic jest suite for the lilac twin.
 *
 * `services/db.js` is mocked at the module boundary with the incumbent's own
 * in-memory FakeDb (SQL-shape parser), so no PostgreSQL is needed. Everything
 * under test is the incumbent's verbatim route stack wrapped in the twin's
 * express-app.
 */
jest.mock("../services/db.js", () => {
  // eslint-disable-next-line @typescript-eslint/no-var-requires
  const { FakeDb } = require("./fake-db");
  const db = new FakeDb();
  return {
    poolDb: () => db,
    pool: { end: jest.fn(async () => {}) },
    __db: db,
  };
});

import request from "supertest";
import app from "../services/express-app.js";

// eslint-disable-next-line @typescript-eslint/no-var-requires
const db = require("../services/db.js").__db;

function env(key: string, route: string) {
  return {
    source_implementation: "moleculer-lilac",
    runtime_route: route,
    contract_version: 1,
    source_identity: `test-${key}`,
    idempotency_key: `idem-${key}-0001`,
  };
}

beforeEach(() => {
  db.tables.receipt = [];
  db.tables.ticket = [];
  db.tables.ticket_transition = [];
  db.tables.fanout_transition = [];
  db.tables.mutation_provenance = [];
  db.tables.parity_evidence = [];
  db.queries.length = 0;
});

describe("reads and identity", () => {
  it("GET /health returns contract version", async () => {
    const res = await request(app).get("/health");
    expect(res.status).toBe(200);
    expect(res.body).toEqual({ status: "ok", service: "lilac-srv", contract_version: 1 });
  });

  it("GET /v1/meta declares staged-inert posture", async () => {
    const res = await request(app).get("/v1/meta");
    expect(res.status).toBe(200);
    expect(res.body).toMatchObject({
      service: "lilac-srv",
      contract_version: 1,
      staged_inert: true,
      live_callers: [],
      authorities_not_owned: ["peb_admission", "wind_workflow_definition"],
    });
  });

  it("GET /v1/parity reports empty evidence as recorded:false", async () => {
    const res = await request(app).get("/v1/parity");
    expect(res.status).toBe(200);
    expect(res.body).toEqual({ recorded: false, evidence: [], provenance: [] });
  });

  it("GET timeline on absent ticket → 404 typed refusal", async () => {
    const res = await request(app).get("/v1/tickets/not-a-ticket/timeline");
    expect(res.status).toBe(404);
    expect(res.body).toEqual({
      outcome: "refused",
      code: "PROVENANCE_ORPHAN",
      message: "ticket not found",
      detail: { ticket_id: "not-a-ticket" },
    });
  });

  it("unknown route → 404", async () => {
    const res = await request(app).get("/definitely-not-a-route");
    expect(res.status).toBe(404);
  });
});

describe("validation negatives (refuse before SQL)", () => {
  it.each([
    ["POST /v1/receipts", "/v1/receipts", []],
    ["POST /v1/tickets", "/v1/tickets", []],
    ["POST /v1/fanouts", "/v1/fanouts", []],
    ["POST /v1/tickets/:id/transitions", "/v1/tickets/abc/transitions", []],
  ])("%s {} → 422 REQUEST_INVALID without SQL", async (_label, url, expectedMissing) => {
    const res = await request(app).post(url).send({});
    expect(res.status).toBe(422);
    expect(res.body.outcome).toBe("refused");
    expect(res.body.code).toBe("REQUEST_INVALID");
    expect(Array.isArray(res.body.detail.missing)).toBe(true);
    expect(db.queries).toEqual([]);
    void expectedMissing;
  });

  it("POST /v1/receipts missing provenance → 422 PROVENANCE_MISSING", async () => {
    const res = await request(app).post("/v1/receipts").send({
      producer_id: "lilac-srv",
      kind: "implementation",
      source_system: "conduit",
      source_receipt_id: "src-1",
      payload: { a: 1 },
    });
    expect(res.status).toBe(422);
    expect(res.body.code).toBe("PROVENANCE_MISSING");
    expect(db.queries).toEqual([]);
  });

  it("POST /v1/receipts provenance claiming wrong route → 422 PROVENANCE_AMBIGUOUS", async () => {
    const res = await request(app).post("/v1/receipts").send({
      provenance: env("wrong-route", "POST /v1/tickets"),
      producer_id: "lilac-srv",
      kind: "implementation",
      source_system: "conduit",
      source_receipt_id: "src-2",
      payload: { a: 1 },
    });
    expect(res.status).toBe(422);
    expect(res.body.code).toBe("PROVENANCE_AMBIGUOUS");
    expect(db.queries).toEqual([]);
  });

  it("POST /v1/receipts unsupported contract_version → 422", async () => {
    const res = await request(app).post("/v1/receipts").send({
      provenance: { ...env("bad-ver", "POST /v1/receipts"), contract_version: 2 },
      producer_id: "lilac-srv",
      kind: "implementation",
      source_system: "conduit",
      source_receipt_id: "src-3",
      payload: { a: 1 },
    });
    expect(res.status).toBe(422);
    expect(res.body.code).toBe("CONTRACT_VERSION_UNSUPPORTED");
    expect(db.queries).toEqual([]);
  });
});

describe("mutations and idempotent replay (FakeDb)", () => {
  const receiptBody = {
    provenance: env("r1", "POST /v1/receipts"),
    producer_id: "lilac-srv",
    kind: "implementation",
    source_system: "conduit",
    source_receipt_id: "src-r1",
    payload: { answer: 42 },
  };

  it("POST /v1/receipts creates then replays duplicate-equivalent then conflicts", async () => {
    const first = await request(app).post("/v1/receipts").send(receiptBody);
    expect(first.status).toBe(201);
    expect(first.body.outcome).toBe("accepted");
    expect(first.body.surface).toBe("receipt");

    const replay = await request(app)
      .post("/v1/receipts")
      .send({
        ...receiptBody,
        provenance: { ...env("r2", "POST /v1/receipts") },
      });
    expect(replay.status).toBe(200);
    expect(replay.body.outcome).toBe("duplicate-equivalent");
    expect(replay.body.target_id).toBe(first.body.target_id);

    const conflict = await request(app)
      .post("/v1/receipts")
      .send({
        ...receiptBody,
        payload: { answer: 43 },
        provenance: { ...env("r3", "POST /v1/receipts") },
      });
    expect(conflict.status).toBe(409);
    expect(conflict.body.code).toBe("CONFLICT");
  });

  it("POST /v1/tickets creates then timeline returns the ticket", async () => {
    const res = await request(app).post("/v1/tickets").send({
      provenance: env("t1", "POST /v1/tickets"),
      workflow_ref: "wf-1",
      role: "builder",
      position: 1,
    });
    expect(res.status).toBe(201);
    expect(res.body.outcome).toBe("accepted");

    const timeline = await request(app).get(`/v1/tickets/${res.body.target_id}/timeline`);
    expect(timeline.status).toBe(200);
    expect(timeline.body.ticket.id).toBe(res.body.target_id);
    expect(timeline.body.transitions).toEqual([]);
  });
});
