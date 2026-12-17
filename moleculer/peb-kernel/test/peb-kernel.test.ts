/**
 * Hermetic jest suite for the peb-kernel twin.
 *
 * Uses the in-memory PEB store (no PostgreSQL) and the twin's Express app
 * directly through supertest, so every route, FastAPI envelope, and governance
 * rule is exercised in-process without touching the live single-writer
 * database.
 */
import { createHash } from "node:crypto";
import request from "supertest";
import { createPebKernelApp } from "../services/express-app.js";
import { InMemoryPebStore } from "../services/store.js";
import { PebHashService } from "../services/hashing.js";
import { PebStateHash } from "../services/domain.js";

function sha256(text: string): string {
  return createHash("sha256").update(text, "utf8").digest("hex");
}

function makeHarness(store = new InMemoryPebStore()) {
  const app = createPebKernelApp({ store, limiter: false });
  return { app, store };
}

function txBody(overrides: Record<string, any> = {}) {
  return {
    idempotencyKey: "test-key",
    entityId: "test-entity",
    toolName: "peb_validate_transition",
    input: {},
    ...overrides,
  };
}

describe("GET /actuator/health", () => {
  it("returns the UP health envelope with application/json content-type", async () => {
    const { app } = makeHarness();
    const res = await request(app).get("/actuator/health");
    expect(res.status).toBe(200);
    expect(res.headers["content-type"]).toBe("application/json");
    expect(res.body).toEqual({ status: "UP", database: "reachable", schema: "peb" });
  });
});

describe("GET /api/v1/peb/state/hash", () => {
  it("returns the empty-store contract shape", async () => {
    const { app } = makeHarness();
    const res = await request(app).get("/api/v1/peb/state/hash");
    expect(res.status).toBe(200);
    const emptyHash = sha256("empty");
    expect(res.body).toEqual({
      peb_state_hash: emptyHash,
      document_hashes: {},
      last_decision_hash: "",
      thought_context_hash: sha256(`${emptyHash}:`),
      cognitive_mode: "operational",
    });
  });

  it("reflects states and latest decision with sorted document hashes", async () => {
    const store = new InMemoryPebStore();
    await store.saveState({
      id: "11111111-1111-1111-1111-111111111111",
      key: "zebra",
      content: {},
      checksum: "z",
      metadata: null,
      version: 0,
      createdAt: null,
      updatedAt: null,
    });
    await store.saveState({
      id: "22222222-2222-2222-2222-222222222222",
      key: "alpha",
      content: {},
      checksum: "a",
      metadata: null,
      version: 0,
      createdAt: null,
      updatedAt: null,
    });
    await store.saveDecision({
      id: "33333333-3333-3333-3333-333333333333",
      transactionId: "44444444-4444-4444-4444-444444444444",
      adrNumber: null,
      title: "decision",
      status: "DRAFT",
      summary: null,
      affectedKeys: [],
      entropyClass: null,
      beforeHash: null,
      afterHash: "d".repeat(64),
      authorId: "engineer",
      parentDecisionId: null,
      rollbackOf: null,
      createdAt: "2026-01-01T00:00:00.000000+00:00",
    });
    const { app } = makeHarness(store);
    const res = await request(app).get("/api/v1/peb/state/hash");
    expect(res.status).toBe(200);
    expect(Object.keys(res.body.document_hashes)).toEqual(["alpha", "zebra"]);
    expect(res.body.document_hashes).toEqual({ alpha: "a", zebra: "z" });
    expect(res.body.last_decision_hash).toBe("d".repeat(64));
    const states = await store.listStates();
    const latest = await store.latestDecision();
    const expectedRoot = new PebHashService().computeSystemHash(states, latest).value;
    expect(res.body.peb_state_hash).toBe(expectedRoot);
    expect(res.body.thought_context_hash).toBe(
      sha256(`${expectedRoot}:${"d".repeat(64)}`),
    );
  });
});

describe("POST /api/v1/peb/transaction — admission", () => {
  it("returns the PebAdmissionResult envelope for a valid validation transaction", async () => {
    const { app } = makeHarness();
    const res = await request(app)
      .post("/api/v1/peb/transaction")
      .send(txBody({ idempotencyKey: "valid-1" }));
    expect(res.status).toBe(200);
    expect(res.headers["content-type"]).toBe("application/json");
    expect(Object.keys(res.body).sort()).toEqual(
      [
        "admitted",
        "admission_result",
        "envelope_id",
        "evaluation_fingerprint",
        "message",
        "transaction_id",
      ].sort(),
    );
    expect(res.body.admitted).toBe(true);
    expect(res.body.admission_result).toBe("ALLOWED");
    expect(res.body.message).toBe("Validation processed");
    expect(res.body.envelope_id).toBeNull();
    expect(res.body.evaluation_fingerprint).toBeNull();
    expect(typeof res.body.transaction_id).toBe("string");
  });

  it("processes mutation tools with 'Mutation processed'", async () => {
    const { app } = makeHarness();
    const res = await request(app)
      .post("/api/v1/peb/transaction")
      .send(txBody({ idempotencyKey: "mut-1", toolName: "peb_record_decision" }));
    expect(res.status).toBe(200);
    expect(res.body.message).toBe("Mutation processed");
    expect(res.body.admission_result).toBe("ALLOWED");
  });

  it("rejects unknown tools with 422 REJECTED", async () => {
    const { app } = makeHarness();
    const res = await request(app)
      .post("/api/v1/peb/transaction")
      .send(txBody({ idempotencyKey: "unknown-1", toolName: "unknown_tool" }));
    expect(res.status).toBe(422);
    expect(res.body.admission_result).toBe("REJECTED");
    expect(res.body.admitted).toBe(false);
    expect(res.body.message).toBe("Admission denied by invariant validator");
  });

  it("carries envelope_id and evaluation_fingerprint through", async () => {
    const { app } = makeHarness();
    const envId = "11111111-2222-4333-8444-555555555555";
    const fp = `sha256:${"a".repeat(64)}`;
    const res = await request(app)
      .post("/api/v1/peb/transaction")
      .send(
        txBody({
          idempotencyKey: "env-1",
          envelope_id: envId,
          evaluation_fingerprint: fp,
        }),
      );
    expect(res.status).toBe(200);
    expect(res.body.envelope_id).toBe(envId);
    expect(res.body.evaluation_fingerprint).toBe(fp);
  });

  it("returns 400 for missing fields, blank entity, and null input", async () => {
    const { app } = makeHarness();
    let res = await request(app).post("/api/v1/peb/transaction").send({});
    expect(res.status).toBe(400);
    expect(res.body).toEqual({
      message:
        "Malformed admission request: missing required field(s): idempotencyKey, entityId, toolName, input",
    });

    res = await request(app)
      .post("/api/v1/peb/transaction")
      .send(txBody({ idempotencyKey: "blank-1", entityId: "" }));
    expect(res.status).toBe(400);
    expect(res.body.message).toContain("entityId");

    res = await request(app)
      .post("/api/v1/peb/transaction")
      .send(txBody({ idempotencyKey: "null-input-1", input: null }));
    expect(res.status).toBe(400);
    expect(res.body.message).toBe(
      "Malformed admission request: missing required field(s): input",
    );
  });

  it("returns 400 transaction body for a JSON null body", async () => {
    const { app } = makeHarness();
    const res = await request(app)
      .post("/api/v1/peb/transaction")
      .set("Content-Type", "application/json")
      .send("null");
    expect(res.status).toBe(400);
    expect(res.body).toEqual({
      message:
        "Malformed admission request: missing required field(s): transaction body",
    });
  });

  it("returns FastAPI dict_type 422 for array/string bodies", async () => {
    const { app } = makeHarness();
    for (const [raw, input] of [
      ["[]", []],
      ['"str"', "str"],
    ] as const) {
      const res = await request(app)
        .post("/api/v1/peb/transaction")
        .set("Content-Type", "application/json")
        .send(raw);
      expect(res.status).toBe(422);
      expect(res.body).toEqual({
        detail: [
          {
            type: "dict_type",
            loc: ["body"],
            msg: "Input should be a valid dictionary",
            input,
          },
        ],
      });
    }
  });

  it("returns 422 with no partial write for a malformed violation report", async () => {
    const { app, store } = makeHarness();
    const res = await request(app)
      .post("/api/v1/peb/transaction")
      .send(
        txBody({
          idempotencyKey: "bad-violation-1",
          toolName: "peb_report_violation",
          input: { severity: "hard" },
        }),
      );
    expect(res.status).toBe(422);
    expect(res.body.message).toContain("violation_type");
    expect(res.body.admitted).toBe(false);
    expect(store.transactions).toHaveLength(0);
  });

  it("records a valid violation and replays it idempotently", async () => {
    const { app, store } = makeHarness();
    const body = txBody({
      idempotencyKey: "violation-1",
      toolName: "peb_report_violation",
      input: { violation_type: "authority_leakage", severity: "hard" },
    });
    let res = await request(app).post("/api/v1/peb/transaction").send(body);
    expect(res.status).toBe(200);
    expect(res.body).toMatchObject({
      admission_result: "REJECTED",
      admitted: true,
      message: "Violation recorded as REJECTED",
    });
    expect(store.violations).toHaveLength(1);

    res = await request(app).post("/api/v1/peb/transaction").send(body);
    expect(res.status).toBe(200);
    expect(res.body.message).toBe("Idempotent replay: violation already recorded");
    expect(res.body.admitted).toBe(true);
    expect(store.transactions).toHaveLength(1);

    const conflict = await request(app)
      .post("/api/v1/peb/transaction")
      .send({ ...body, input: { violation_type: "rcl", severity: "soft" } });
    expect(conflict.status).toBe(409);
    expect(conflict.body.message).toBe(
      "Conflicting replay: idempotency key already used with a different payload",
    );
    expect(typeof conflict.body.transaction_id).toBe("string");
  });

  it("replays an admitted transaction with the recorded ALLOWED result", async () => {
    const { app } = makeHarness();
    const body = txBody({ idempotencyKey: "replay-ok-1" });
    await request(app).post("/api/v1/peb/transaction").send(body);
    const res = await request(app).post("/api/v1/peb/transaction").send(body);
    expect(res.status).toBe(200);
    expect(res.body.message).toBe("Idempotent replay: recorded admission result ALLOWED");
    expect(res.body.admitted).toBe(true);
  });
});

describe("capability registry routes", () => {
  it("registers and lists a capability", async () => {
    const { app } = makeHarness();
    let res = await request(app)
      .post("/api/v1/peb/capabilities")
      .send({ capability: "filesystem.write", entityId: "engineer", grantedBy: "engineer" });
    expect(res.status).toBe(201);
    expect(res.body).toMatchObject({
      entityId: "engineer",
      capability: "filesystem.write",
      active: true,
      activeCapabilities: 1,
    });
    expect(typeof res.body.id).toBe("string");

    res = await request(app).get("/api/v1/peb/capabilities");
    expect(res.status).toBe(200);
    expect(res.body.total).toBe(1);
    expect(res.body.items).toHaveLength(1);
    expect(res.body.items[0]).toMatchObject({
      entityId: "engineer",
      capability: "filesystem.write",
      grantedBy: "engineer",
      expiresAt: null,
      active: true,
    });
    expect(res.body.items[0].createdAt).toMatch(/\+00:00$/);
  });

  it("validates capability input without writing", async () => {
    const { app, store } = makeHarness();
    let res = await request(app).post("/api/v1/peb/capabilities").send({});
    expect(res.status).toBe(400);
    expect(res.body).toEqual({ message: "capability (string) is required" });

    res = await request(app)
      .post("/api/v1/peb/capabilities")
      .send({ capability: "x", entityId: "e", expiresAt: "nope" });
    expect(res.status).toBe(400);
    expect(res.body).toEqual({ message: "invalid expiresAt: nope" });

    res = await request(app)
      .post("/api/v1/peb/capabilities")
      .set("Content-Type", "application/json")
      .send("null");
    expect(res.status).toBe(400);
    expect(res.body).toEqual({ message: "capability body required" });

    res = await request(app)
      .post("/api/v1/peb/capabilities")
      .set("Content-Type", "application/json")
      .send("[]");
    expect(res.status).toBe(422);
    expect(res.body.detail[0].type).toBe("dict_type");
    expect(await store.listCapabilities()).toHaveLength(0);
  });
});

describe("routing fallbacks", () => {
  it("returns FastAPI's JSON 404 detail", async () => {
    const { app } = makeHarness();
    const res = await request(app).get("/nope");
    expect(res.status).toBe(404);
    expect(res.headers["content-type"]).toBe("application/json");
    expect(res.body).toEqual({ detail: "Not Found" });
  });

  it("returns 405 with the Allow header on a wrong method", async () => {
    const { app } = makeHarness();
    const res = await request(app).post("/actuator/health");
    expect(res.status).toBe(405);
    expect(res.headers.allow).toBe("GET");
    expect(res.body).toEqual({ detail: "Method Not Allowed" });
  });
});

describe("hashing parity helpers", () => {
  it("PebHashService matches the documented empty root", () => {
    expect(PebStateHash.compute("empty").value).toBe(sha256("empty"));
  });
});
