/**
 * delete_plan's cascade cleanup must not write the projection view.
 *
 * The defect this locks (2026-12-13): `_cancelWorkRequestsAndSessions` ran
 * `UPDATE vision.work_requests SET status = 'cancelled' ...`. On a schema where
 * `vision.work_requests` is a projection view over `resolution.work_request`
 * that statement fails with `cannot update view "work_requests"`, so
 * `delete_plan` archived the plan and then returned -32603, leaving tickets
 * uncancelled. Every other write path in this file already branches on
 * `workRequestsIsProjectionView()`; this one did not.
 *
 * Pure and DB-free: the two statements fail differently on a real database
 * (view vs table), so the contract is checked against the source instead of a
 * throwaway schema that may not have either object. The live guard itself is
 * exercised by `bin/tests guards (db tier)` in CI.
 *
 * Usage:
 *   cd typescript/conduit-mcp && npx vitest run src/db.cancel-plan-work-requests.test.ts
 */
import { readFileSync } from "fs";
import { join } from "path";

import { describe, expect, it } from "vitest";

function readSrc(file: string): string {
  return readFileSync(join(__dirname, file), "utf8");
}

/** The body of `_cancelWorkRequestsAndSessions`, bounded at the next function. */
function cascadeSource(): string {
  const src = readSrc("db.ts");
  const start = src.indexOf("async function _cancelWorkRequestsAndSessions(");
  expect(start).toBeGreaterThan(-1);
  const end = src.indexOf("export async function cancelTicketsByPlan(", start);
  expect(end).toBeGreaterThan(start);
  return src.slice(start, end);
}

describe("_cancelWorkRequestsAndSessions and the work_requests projection view", () => {
  it("consults workRequestsIsProjectionView before cancelling", () => {
    const body = cascadeSource();
    expect(body).toContain("await workRequestsIsProjectionView()");
  });

  it("cancels through the canonical table on a projection-view schema", () => {
    const body = cascadeSource();
    expect(body).toMatch(
      /UPDATE resolution\.work_request\s+SET business_status = 'CANCELLED', updated_at = now\(\)/,
    );
    expect(body).toContain("COALESCE(context->>'plan_id', plan_id) = @planId");
    expect(body).toContain("business_status IN ('DRAFT', 'APPROVED')");
  });

  it("keeps the view UPDATE only as the non-projection branch", () => {
    const body = cascadeSource();
    const canonical = body.indexOf("UPDATE resolution.work_request");
    const viewUpdate = body.indexOf("UPDATE ${VISION_SCHEMA}.work_requests SET status = 'cancelled'");
    expect(canonical).toBeGreaterThan(-1);
    expect(viewUpdate).toBeGreaterThan(canonical);
    // The view write must sit in the fallback arm, never unguarded.
    const between = body.slice(canonical, viewUpdate);
    expect(between).toContain(": await runFn(");
  });
});
