/**
 * delete_plan's cascade cleanup must not write the projection view.
 *
 * The defect this locks (2026-12-13): `_cancelWorkRequestsAndSessions` ran
 * `UPDATE vision.work_requests SET status = 'cancelled' ...`. On a schema where
 * `vision.work_requests` is a projection view over `resolution.work_request`
 * that statement fails with `cannot update view "work_requests"`, so
 * `delete_plan` archived the plan and then returned -32603, leaving the cascade
 * half-done. Every other write path in `db.ts` already branches on
 * `workRequestsIsProjectionView()`; this one did not.
 *
 * The cascade is driven with a fake transaction client, so the real function
 * body runs and the SQL it chooses is what the test asserts. No database.
 */
import { describe, expect, it } from "vitest";

import { _cancelWorkRequestsAndSessions } from "./db";

type Query = { text: string; values: unknown[] };

type FakeOptions = {
  relkind: "v" | "r";
  rows?: unknown[];
  cancelled?: number;
  sessions?: number;
};

function fakeClient({ relkind, rows = [], cancelled = 0, sessions = 0 }: FakeOptions) {
  const queries: Query[] = [];
  const client = {
    query: async (text: string, values: unknown[]) => {
      queries.push({ text, values });
      if (text.includes("relkind")) return { rows: [{ relkind }], rowCount: 1 };
      if (text.includes("UPDATE") && text.includes("sessions")) {
        return { rows: [], rowCount: sessions };
      }
      if (text.includes("UPDATE")) return { rows: [], rowCount: cancelled };
      if (text.includes("INSERT")) return { rows: [], rowCount: 1 };
      return { rows, rowCount: rows.length };
    },
  };
  return { client: client as any, queries };
}

describe("_cancelWorkRequestsAndSessions over the projection view", () => {
  it("cancels canonical rows, records the transition and closes sessions", async () => {
    const { client, queries } = fakeClient({
      relkind: "v",
      rows: [{ work_request_uuid: "wr-1", status: "draft" }],
      cancelled: 1,
      sessions: 1,
    });

    await _cancelWorkRequestsAndSessions("plan-1", new Date().toISOString(), client);

    const canonical = queries.filter((q) => q.text.includes("UPDATE resolution.work_request"));
    expect(canonical).toHaveLength(1);
    expect(canonical[0].text).toContain("business_status = 'CANCELLED'");
    expect(canonical[0].text).toContain("COALESCE(context->>'plan_id', plan_id)");
    expect(canonical[0].text).toContain("business_status IN ('DRAFT', 'APPROVED')");

    // The cancelled row gets an auditable transition, in the same transaction.
    const transition = queries.filter((q) =>
      q.text.includes("INSERT INTO") && q.text.includes("transition_event"),
    );
    expect(transition).toHaveLength(1);
    expect(transition[0].values).toContain("work_request.failed");
    expect(transition[0].values).toContain("wr-1");

    // Running sessions picked up from the work_request context are closed.
    const sessionUpdate = queries.filter(
      (q) => q.text.includes("UPDATE") && q.text.includes("sessions"),
    );
    expect(sessionUpdate).toHaveLength(1);
    expect(sessionUpdate[0].text).toContain("is_running = 0");

    expect(queries.some((q) => q.text.includes("UPDATE vision.work_requests"))).toBe(false);
  });

  it("keeps the view UPDATE when work_requests really is a table", async () => {
    const { client, queries } = fakeClient({ relkind: "r", rows: [], cancelled: 0 });

    await _cancelWorkRequestsAndSessions("plan-2", new Date().toISOString(), client);

    const viewUpdate = queries.filter((q) =>
      q.text.includes("UPDATE vision.work_requests SET status = 'cancelled'"),
    );
    expect(viewUpdate).toHaveLength(1);
    expect(viewUpdate[0].values).toContain("plan-2");
    expect(queries.some((q) => q.text.includes("UPDATE resolution.work_request"))).toBe(false);
    expect(queries.some((q) => q.text.includes("transition_event"))).toBe(false);
  });
});
