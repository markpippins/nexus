/**
 * WorkRequest write path against the projection view (PR #1027).
 *
 * vision.work_requests exists in two shapes: a base TABLE on older databases,
 * and a read-only VIEW over resolution.work_request on the current layout.
 * createWorkRequest/appendEvent must target whichever shape exists — a write
 * to the view fails with "cannot insert into view", and a write to the base
 * table on a view-shaped database would bypass the canonical row entirely.
 *
 * Hermetic: the pg Pool is replaced with a scripted fake, so no Postgres is
 * needed. The fake records every statement so the tests can assert WHICH
 * tables were written, not just that the call resolved.
 */
import { beforeEach, describe, expect, it, vi } from "vitest";

const h = vi.hoisted(() => {
  const state = {
    relkind: "r",
    existingId: null as string | null,
    planNumber: null as string | null,
    queries: [] as { text: string; values: any[] }[],
  };
  const query = async (text: string, values: any[] = []) => {
    state.queries.push({ text, values });
    if (text.includes("COALESCE(MAX(version)")) {
      // Pretend every migration is applied: initDb only needs the pool here.
      return { rows: [{ current_version: 9999 }], rowCount: 1 };
    }
    if (text.includes("relkind")) {
      return { rows: [{ relkind: state.relkind }], rowCount: 1 };
    }
    if (text.includes("SELECT id FROM resolution.work_request")) {
      return {
        rows: state.existingId ? [{ id: state.existingId }] : [],
        rowCount: state.existingId ? 1 : 0,
      };
    }
    if (text.includes("SELECT plan_number FROM resolution.implementation_plan")) {
      return {
        rows: state.planNumber ? [{ plan_number: state.planNumber }] : [],
        rowCount: state.planNumber ? 1 : 0,
      };
    }
    return { rows: [], rowCount: 0 };
  };
  const client = { query, release: () => {} };
  const pool = { query, connect: async () => client, end: async () => {} };
  return { state, client, pool };
});

vi.mock("pg", () => {
  const types = {
    builtins: { TIMESTAMPTZ: 1184, TIMESTAMP: 1114 },
    setTypeParser: () => {},
  };
  class Pool {
    constructor() {
      return h.pool as any;
    }
  }
  return { Pool, types };
});

async function freshDb(): Promise<typeof import("./db")> {
  // Reset the module so the process-wide relkind cache starts empty for each
  // test; the cache is the behaviour under test, not an implementation detail
  // to reach into.
  vi.resetModules();
  const db = await import("./db");
  await db.initDb();
  return db;
}

const writes = (fragment: string) =>
  h.state.queries.filter((q) => q.text.includes(fragment));

beforeEach(() => {
  vi.clearAllMocks();
  h.state.relkind = "r";
  h.state.existingId = null;
  h.state.planNumber = null;
  h.state.queries.length = 0;
});

describe("createWorkRequest on a base-table database", () => {
  it("writes vision.work_requests directly and stamps plan_id into the context", async () => {
    const db = await freshDb();

    const res = await db.createWorkRequest({
      id: "8261675",
      dco_json: '{"goal":"probe"}',
      title: "probe",
      context: { intent: { kind: "probe" } },
    });

    expect(res.ok).toBe(true);
    expect(res.work_request_uuid).toMatch(
      /^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/,
    );

    const inserts = writes("INSERT INTO vision.work_requests");
    expect(inserts).toHaveLength(1);
    const contextJson = inserts[0].values.find(
      (v) => typeof v === "string" && v.startsWith("{") && v.includes('"plan_id"'),
    ) as string | undefined;
    expect(contextJson).toBeTruthy();
    const ctx = JSON.parse(contextJson as string);
    expect(ctx.plan_id).toBe("8261675");
    expect(ctx.work_request_uuid).toBe(res.work_request_uuid);

    // The view-shaped writes must not run against the base-table shape.
    expect(writes("INSERT INTO resolution.work_request")).toHaveLength(0);
    expect(writes("INSERT INTO vision.work_request_legacy_id_map")).toHaveLength(0);
  });
});

describe("createWorkRequest on the projection view", () => {
  it("reuses the canonical row's id and writes both sides in one transaction", async () => {
    h.state.relkind = "v";
    h.state.existingId = "11111111-1111-4111-8111-111111111111";
    h.state.planNumber = "8261675";
    const db = await freshDb();

    const res = await db.createWorkRequest({
      id: "8261675",
      dco_json: "{}",
      status: "pending",
    });

    expect(res.work_request_uuid).toBe(h.state.existingId);
    expect(h.state.queries.some((q) => q.text === "BEGIN")).toBe(true);
    expect(h.state.queries.some((q) => q.text === "COMMIT")).toBe(true);

    const canonical = writes("INSERT INTO resolution.work_request");
    expect(canonical).toHaveLength(1);
    expect(canonical[0].values).toContain("8261675"); // FK-validated plan_number
    expect(canonical[0].values).toContain("DRAFT"); // pending -> DRAFT
    expect(canonical[0].values).toContain(`vision.work_requests:8261675`);

    const legacy = writes("INSERT INTO vision.work_request_legacy_id_map");
    expect(legacy).toHaveLength(1);
    expect(legacy[0].values).toContain("8261675");
    expect(legacy[0].values).toContain(h.state.existingId);

    expect(writes("INSERT INTO vision.work_requests")).toHaveLength(0);
  });

  it("honours an explicit uuid, a missing plan and the status vocabulary", async () => {
    h.state.relkind = "v";
    h.state.planNumber = null;
    const uuid = "22222222-2222-4222-8222-222222222222";
    const db = await freshDb();

    await db.createWorkRequest({
      id: "8261676",
      work_request_uuid: uuid,
      dco_json: "{}",
      status: "approved",
    });

    // An explicit identity must not trigger the reuse lookup at all.
    expect(writes("SELECT id FROM resolution.work_request")).toHaveLength(0);

    const canonical = writes("INSERT INTO resolution.work_request");
    expect(canonical).toHaveLength(1);
    expect(canonical[0].values).toContain(uuid);
    expect(canonical[0].values).toContain("APPROVED");
    // A plan that exists only in nebula.implementation_plans must not fail the
    // WR write: plan_id is FK-constrained, so it degrades to NULL.
    const planValue = canonical[0].values.find(
      (v) => typeof v === "string" && v.includes("8261676"),
    );
    expect(planValue).toBeTruthy();
  });

  it("falls back to DRAFT for a status outside the business vocabulary", async () => {
    h.state.relkind = "v";
    const db = await freshDb();

    await db.createWorkRequest({
      id: "8261677",
      work_request_uuid: "33333333-3333-4333-8333-333333333333",
      dco_json: "{}",
      status: "teleported",
    });

    const canonical = writes("INSERT INTO resolution.work_request");
    expect(canonical).toHaveLength(1);
    expect(canonical[0].values).toContain("DRAFT");
  });
});

describe("appendEvent on the projection view", () => {
  const UUID = "44444444-4444-4444-8444-444444444444";

  it("projects the runtime status onto resolution.work_request", async () => {
    h.state.relkind = "v";
    const db = await freshDb();

    await db.appendEvent(UUID, "WR_SUBMITTED", { note: "submitted" });

    const updates = writes("UPDATE resolution.work_request");
    expect(updates).toHaveLength(1);
    expect(updates[0].text).toContain("business_status");
    expect(updates[0].values).toContain("APPROVED"); // validated -> APPROVED
    expect(writes("UPDATE vision.work_requests")).toHaveLength(0);

    // The kernel transition is still recorded in the same transaction.
    expect(writes("INSERT INTO kernel.transition_event")).toHaveLength(1);
  });

  it("skips the projection update when the runtime status has no business status", async () => {
    h.state.relkind = "v";
    const db = await freshDb();

    // WR_NOOP maps to runtime "noop", which is not a business_status value.
    await db.appendEvent(UUID, "WR_NOOP");

    expect(writes("UPDATE resolution.work_request")).toHaveLength(0);
    expect(writes("UPDATE vision.work_requests")).toHaveLength(0);
  });

  it("still updates the base table when the view does not exist", async () => {
    const db = await freshDb();

    await db.appendEvent(UUID, "WR_SETTLED");

    const updates = writes("UPDATE vision.work_requests");
    expect(updates).toHaveLength(1);
    expect(updates[0].text).toContain("status =");
    expect(updates[0].values).toContain("settled");
  });
});
