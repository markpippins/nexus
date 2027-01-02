/**
 * run-direct-capacity-route.test.ts — /run-direct returns a queue outcome
 * (429 capacity_denied) before binding a claim, registering a job, or spawning.
 */
import { afterAll, afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import request from "supertest";

vi.mock("../db", () => ({
  resolveContext: vi.fn(),
  resolveRoleModel: vi.fn(async () => ({
    harness_id: "harness-test",
    opencode_model_id: "provider/model",
    invocation_mode: "CLI",
    fallback_models: [],
  })),
  emitEvent: vi.fn(async () => undefined),
  pool: { query: vi.fn(), connect: vi.fn() },
  redis: {},
  checkConfigAdmission: vi.fn(async () => ({ valid: true })),
  incrementConsumedUnits: vi.fn(async () => undefined),
  emitGovernanceReceipt: vi.fn(async () => undefined),
}));

vi.mock("../capacity-admission", () => ({
  checkCapacityAdmission: vi.fn(),
}));

vi.mock("../workrequest-claims", () => ({
  bindWorkRequestClaim: vi.fn(),
}));

vi.mock("../job-registry", () => ({
  clampLimit: vi.fn(),
  listJobs: vi.fn(),
  safeRecordJobFinish: vi.fn(),
  safeRecordJobStart: vi.fn(),
}));

import app from "../app";
import { pool, resolveContext, resolveRoleModel } from "../db";
import { checkCapacityAdmission } from "../capacity-admission";
import { bindWorkRequestClaim } from "../workrequest-claims";
import { safeRecordJobStart } from "../job-registry";

const capacityMock = vi.mocked(checkCapacityAdmission);
const bindMock = vi.mocked(bindWorkRequestClaim);
const recordStartMock = vi.mocked(safeRecordJobStart);
const CLAIM_ID = "11111111-1111-4111-8111-111111111111";

beforeEach(() => {
  capacityMock.mockReset();
  bindMock.mockReset();
  recordStartMock.mockReset();
  vi.stubGlobal("fetch", vi.fn(async () => ({ ok: false, status: 503, json: async () => ({}) })));
});

afterAll(() => {
  vi.unstubAllGlobals();
});

describe("POST /run-direct capacity admission", () => {
  it("returns 429 capacity_denied and launches nothing when the governor denies", async () => {
    capacityMock.mockResolvedValue({
      ok: false,
      status: 429,
      code: "capacity_denied",
      outcome: "CAPACITY_DENIED",
      reason: "capacity_denied",
      dimension: "global",
      dimension_key: "*",
      limit: 2,
      active: 2,
      event_id: "33333333-3333-4333-8333-333333333333",
    });

    const response = await request(app)
      .post("/run-direct")
      .send({
        role: "devops",
        prompt: "test prompt",
        work_dir: "/home/codex/dev/nexus",
        async: true,
        work_request_claim_id: CLAIM_ID,
      });

    expect(response.status).toBe(429);
    expect(response.body.error).toBe("capacity_denied");
    expect(response.body.outcome).toBe("CAPACITY_DENIED");
    expect(response.body.admission).toMatchObject({
      outcome: "CAPACITY_DENIED",
      reason: "capacity_denied",
      dimension: "global",
      dimension_key: "*",
      limit: 2,
      active: 2,
    });
    expect(capacityMock).toHaveBeenCalledWith({
      role: "devops",
      providerModel: "provider/model",
      claimId: CLAIM_ID,
    });
    expect(bindMock).not.toHaveBeenCalled();
    expect(recordStartMock).not.toHaveBeenCalled();
  });

  it("launches only after the governor admits the claim", async () => {
    capacityMock.mockResolvedValue({ ok: true });
    bindMock.mockResolvedValue({
      ok: false,
      status: 409,
      code: "claim_expired",
      error: "work_request_claim_bind_job: claim_expired",
    });

    const response = await request(app)
      .post("/run-direct")
      .send({
        role: "devops",
        prompt: "test prompt",
        work_dir: "/home/codex/dev/nexus",
        async: true,
        work_request_claim_id: CLAIM_ID,
      });

    expect(response.status).toBe(409);
    expect(capacityMock).toHaveBeenCalledTimes(1);
    expect(bindMock).toHaveBeenCalledTimes(1);
    expect(recordStartMock).not.toHaveBeenCalled();
  });
});


it("denies Wind execution before any spawn or lifecycle receipt", async () => {
  vi.mocked(resolveContext).mockResolvedValue({
    role: "architect", harness_id: "test", model: null, task: {}, prompt: "",
  } as unknown as Awaited<ReturnType<typeof resolveContext>>);
  capacityMock.mockResolvedValue({
    ok: false, status: 429, code: "capacity_denied", outcome: "CAPACITY_DENIED",
    dimension: "global", dimension_key: "*", reason: "capacity_denied",
    limit: 1, active: 1, event_id: null,
  });
  const result = await request(app).post("/run").send({ wind_task_id: CLAIM_ID, work_dir: "/home/codex/dev/nexus" });
  expect(result.status).toBe(429);
  expect(capacityMock).toHaveBeenCalledWith(expect.objectContaining({
    role: "architect", reservation: expect.objectContaining({ jobId: result.body.job_id }),
  }));
});

describe("GS09 direct route", () => {
  const gs09 = {
    job_id: "14970786-7a4a-44cc-9855-ecb64cf61ea5",
    lease_id: "7b41d116-47d2-478b-b39c-eb5c4fd99824",
    holder_session_id: "4782f128-a6aa-4a28-8963-03f5673b2cb3",
    model: "provider/model", scope: "gs09-test", consumed_before: 0,
  };
  const body = { role: "planner", async: true, prompt: "synthetic", gs09 };
  beforeEach(() => {
    vi.mocked(resolveRoleModel).mockResolvedValueOnce({
      invocation_mode: "CLI", harness_id: "harn-codex-cli",
      opencode_model_id: "provider/model", fallback_models: [],
    } as unknown as Awaited<ReturnType<typeof resolveRoleModel>>);
  });
  it.each([{ model: "provider/model" }, { agent: "reviewer" }, { async: false },
           { work_request_claim_id: CLAIM_ID }, { gs09: null }])(
    "refuses unsafe options %o before ordinary admission", async (change) => {
      const response = await request(app).post("/run-direct").send({ ...body, ...change });
      expect(response.status).toBe(400);
      expect(response.body.error).toBe("invalid_gs09_launch");
      expect(capacityMock).not.toHaveBeenCalled();
      expect(recordStartMock).not.toHaveBeenCalled();
    });
  afterEach(() => vi.unstubAllEnvs());
  it("refuses unavailable role memory before reservation or debit", async () => {
    vi.mocked(pool.connect).mockClear();
    const response = await request(app).post("/run-direct").send(body);
    expect(response.status).toBe(503);
    expect(response.body.error).toBe("gs09_procedures_unavailable");
    expect(pool.connect).not.toHaveBeenCalled();
    expect(capacityMock).not.toHaveBeenCalled();
    expect(recordStartMock).not.toHaveBeenCalled();
  });
  it("requires a successful charge before registering the supplied job id", async () => {
    vi.stubEnv("NEXUS_CORE_URL", "http://127.0.0.1:18092");
    vi.stubGlobal("fetch", vi.fn()
      .mockResolvedValueOnce(Response.json({ status: "UP" }))
      .mockResolvedValueOnce(Response.json({
        role: "planner", count: 1,
        procedures: [{ slug: "contained-environment", summary: "Stay local" }],
      })));
    capacityMock.mockResolvedValue({ok:true});
    const query = vi.fn(async () => ({ rows: [] }));
    vi.mocked(pool.connect).mockImplementationOnce(async () => ({query, release: vi.fn()}));
    const response = await request(app).post("/run-direct").send(body);
    expect(response.status).toBe(409);
    expect(response.body.error).toBe("gs09_lease_refused");
    expect(capacityMock).toHaveBeenCalledWith(expect.objectContaining({
      role: "planner", reservation: expect.objectContaining({ jobId: gs09.job_id }),
    }), expect.any(Function));
    expect(query).toHaveBeenLastCalledWith("ROLLBACK");
    expect(recordStartMock).not.toHaveBeenCalled();
  });
});
