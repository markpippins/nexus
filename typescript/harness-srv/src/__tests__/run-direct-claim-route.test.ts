/**
 * run-direct-claim-route.test.ts — /run-direct rejects a bad WorkRequest claim
 * before it registers or spawns a job.
 *
 * The SQL authority is mocked here; the point is the route seam: the claim is
 * validated after the role/model checks and before prompt-file/registry/spawn,
 * and a rejection is a 409 with the typed code.
 */
import { afterAll, beforeEach, describe, expect, it, vi } from "vitest";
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
  pool: { query: vi.fn() },
  redis: {},
  checkConfigAdmission: vi.fn(async () => ({ valid: true })),
  incrementConsumedUnits: vi.fn(async () => undefined),
  emitGovernanceReceipt: vi.fn(async () => undefined),
}));

vi.mock("../capacity-admission", () => ({
  checkCapacityAdmission: vi.fn(async () => ({ ok: true })),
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
import { bindWorkRequestClaim } from "../workrequest-claims";
import { safeRecordJobStart } from "../job-registry";

const bindMock = vi.mocked(bindWorkRequestClaim);
const recordStartMock = vi.mocked(safeRecordJobStart);
const CLAIM_ID = "11111111-1111-4111-8111-111111111111";

beforeEach(() => {
  bindMock.mockReset();
  recordStartMock.mockReset();
  // Role-memory is best-effort; make the probe fail fast instead of waiting.
  vi.stubGlobal("fetch", vi.fn(async () => ({ ok: false, status: 503, json: async () => ({}) })));
});

afterAll(() => {
  vi.unstubAllGlobals();
});

describe("POST /run-direct with work_request_claim_id", () => {
  it("returns 409 and does not register or spawn when the claim is rejected", async () => {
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
    expect(response.body.error).toBe("claim_validation_failed");
    expect(response.body.code).toBe("claim_expired");
    expect(bindMock).toHaveBeenCalledTimes(1);
    expect(bindMock).toHaveBeenCalledWith({
      claimId: CLAIM_ID,
      jobId: response.body.job_id,
      role: "devops",
    });
    expect(recordStartMock).not.toHaveBeenCalled();
  });
});
