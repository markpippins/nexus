/**
 * capacity-admission.test.ts — shared admission governor seam.
 *
 * Pins the SQL call shape and denial mapping for harness-srv /run-direct.
 * No database is touched; the query function is injected.
 */
import { describe, it, expect, vi } from "vitest";
import {
  CAPACITY_ADMISSION_SQL,
  checkCapacityAdmission,
} from "../capacity-admission";

describe("checkCapacityAdmission", () => {
  it("calls the shared SQL authority with every dimension parameter", async () => {
    const query = vi.fn().mockResolvedValue({
      rows: [{ allowed: true, reason: "allowed" }],
    });

    const result = await checkCapacityAdmission(
      {
        role: "devops",
        requestId: "22222222-2222-4222-8222-222222222222",
        providerModel: "provider/model",
        campaign: "camp-1",
        resource: "gpu",
        lineage: "root-1",
        priority: "normal",
        writer: "writer-1",
        timeWindow: "2026-12-18T10",
        claimId: "11111111-1111-4111-8111-111111111111",
      },
      query
    );

    expect(result).toEqual({ ok: true });
    expect(query).toHaveBeenCalledWith(CAPACITY_ADMISSION_SQL, [
      "devops",
      "22222222-2222-4222-8222-222222222222",
      "provider/model",
      "camp-1",
      "gpu",
      "root-1",
      "normal",
      "writer-1",
      "2026-12-18T10",
      "11111111-1111-4111-8111-111111111111",
    ]);
  });

  it("maps a denial to a 429 capacity_denied queue outcome", async () => {
    const query = vi.fn().mockResolvedValue({
      rows: [
        {
          allowed: false,
          denied_dimension: "role",
          denied_key: "devops",
          limit_value: 1,
          active_count: 1,
          reason: "capacity_denied",
          event_id: "33333333-3333-4333-8333-333333333333",
        },
      ],
    });

    const result = await checkCapacityAdmission({ role: "devops" }, query);

    expect(result).toMatchObject({
      ok: false,
      status: 429,
      code: "capacity_denied",
      outcome: "CAPACITY_DENIED",
      reason: "capacity_denied",
      dimension: "role",
      dimension_key: "devops",
      limit: 1,
      active: 1,
    });
  });

  it("passes null for omitted optional dimensions", async () => {
    const query = vi.fn().mockResolvedValue({ rows: [{ allowed: true }] });
    await checkCapacityAdmission({ role: "builder" }, query);
    const values = query.mock.calls[0][1];
    expect(values[0]).toBe("builder");
    expect(values.slice(1)).toEqual([null, null, null, null, null, null, null, null, null]);
  });
});
