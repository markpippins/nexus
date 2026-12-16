/**
 * workrequest-claims.test.ts — dispatch-side claim binding.
 *
 * Pins the contract the WorkRequest lane relies on: a valid claim is bound to
 * the job id before launch, and every SQL authority rejection is a 409 that
 * the lane can turn into a launch_failed release. No database is touched.
 */
import { describe, it, expect, vi } from "vitest";
import {
  BIND_CLAIM_SQL,
  bindWorkRequestClaim,
  claimErrorCode,
  classifyClaimError,
} from "../workrequest-claims";

const CLAIM_ID = "11111111-1111-4111-8111-111111111111";
const JOB_ID = "job-abc";

describe("bindWorkRequestClaim", () => {
  it("binds a valid claim to the job with the exact SQL authority call", async () => {
    const query = vi.fn().mockResolvedValue({ rows: [] });

    const result = await bindWorkRequestClaim(
      { claimId: CLAIM_ID, jobId: JOB_ID, role: "devops" },
      query
    );

    expect(result).toEqual({ ok: true, status: 200 });
    expect(query).toHaveBeenCalledWith(BIND_CLAIM_SQL, [CLAIM_ID, JOB_ID, "devops"]);
  });

  it("trims the claim id before binding", async () => {
    const query = vi.fn().mockResolvedValue({ rows: [] });

    await bindWorkRequestClaim(
      { claimId: `  ${CLAIM_ID}  `, jobId: JOB_ID, role: "devops" },
      query
    );

    expect(query).toHaveBeenCalledWith(BIND_CLAIM_SQL, [CLAIM_ID, JOB_ID, "devops"]);
  });

  it("rejects a non-UUID claim locally without a query", async () => {
    const query = vi.fn();

    const result = await bindWorkRequestClaim(
      { claimId: "not-a-uuid", jobId: JOB_ID, role: "devops" },
      query
    );

    expect(result.ok).toBe(false);
    expect(result.status).toBe(409);
    expect(result.code).toBe("claim_not_found");
    expect(query).not.toHaveBeenCalled();
  });

  it.each([
    "claim_not_found",
    "claim_not_active",
    "claim_expired",
    "role_mismatch",
    "role_not_eligible",
    "claim_already_bound",
    "job_already_bound",
    "invalid_job_id",
  ])("maps %s to a 409 conflict", async (code) => {
    const query = vi
      .fn()
      .mockRejectedValue(new Error(`work_request_claim_bind_job: ${code}`));

    const result = await bindWorkRequestClaim(
      { claimId: CLAIM_ID, jobId: JOB_ID, role: "devops" },
      query
    );

    expect(result.ok).toBe(false);
    expect(result.status).toBe(409);
    expect(result.code).toBe(code);
  });

  it("maps an unexpected database error to 500", async () => {
    const query = vi.fn().mockRejectedValue(new Error("connection refused"));

    const result = await bindWorkRequestClaim(
      { claimId: CLAIM_ID, jobId: JOB_ID, role: "devops" },
      query
    );

    expect(result.ok).toBe(false);
    expect(result.status).toBe(500);
    expect(result.code).toBe("claim_binding_failed");
  });
});

describe("claim error parsing", () => {
  it("extracts the typed suffix", () => {
    expect(claimErrorCode("work_request_claim_bind_job: claim_expired")).toBe(
      "claim_expired"
    );
  });

  it("falls back for an untyped error", () => {
    expect(claimErrorCode("some other failure")).toBe("claim_binding_failed");
    expect(classifyClaimError("some other failure")).toEqual({
      status: 500,
      code: "claim_binding_failed",
    });
  });
});
