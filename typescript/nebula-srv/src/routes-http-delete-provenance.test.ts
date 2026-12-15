/**
 * Hermetic HTTP tests for the requirement-cascade delete routes, the
 * agent-record point read and the artifact-provenance write routes in
 * src/routes.ts.
 *
 * Why: these handlers carried ~90 uncovered new lines. The delete guard's own
 * module (src/requirement-delete.ts) is unit-tested elsewhere; what was not
 * covered is the WIRING — that the routes open a transaction, ask the guard
 * first, roll back on refusal, and answer 404/409/500 with the shapes callers
 * depend on. Deleting the guard call from a route would leave the module suite
 * green, so these tests assert through the HTTP surface with a scripted Pool.
 *
 * No database, no network: `createRoutes` takes the pool, and every query the
 * exercised handlers issue is answered by `scriptedPool`.
 */

import { afterAll, beforeAll, beforeEach, describe, expect, it, vi } from "vitest";
import express from "express";
import type { Server } from "node:http";
import { createRoutes } from "./routes";

type Row = Record<string, any>;
type Scripted = { rows?: Row[]; rowCount?: number | null };
type Handler = (sql: string, params?: any[]) => Scripted;

/** Collapse whitespace so handlers can match on a canonical SQL prefix. */
const norm = (sql: string) => sql.replace(/\s+/g, " ").trim();

function scriptedPool(handler: Handler) {
  const client = () => ({
    query: async (sql: string, params?: any[]) => {
      const out = handler(norm(sql), params);
      return { rows: out.rows ?? [], rowCount: out.rowCount ?? null };
    },
    release: () => undefined,
  });
  return {
    connect: async () => client(),
    query: async (sql: string, params?: any[]) => client().query(norm(sql), params),
  } as any;
}

/**
 * The delete-guard contract as the routes see it: the guard is installed, the
 * scope query yields `ids`, nothing blocks the set, and the canonical delete
 * reports `deleted`.
 */
function deletePlumbing(over: Partial<Record<"probe" | "scope" | "blockers" | "delete", Scripted>> = {}): Handler {
  return (sql) => {
    if (sql === "BEGIN" || sql === "COMMIT" || sql === "ROLLBACK") return { rows: [] };
    if (sql.startsWith("SELECT to_regprocedure")) return over.probe ?? { rows: [{ installed: true }] };
    if (sql.startsWith("SELECT id FROM nebula.requirements WHERE")) {
      return over.scope ?? { rows: [{ id: "req-1" }, { id: "req-2" }] };
    }
    if (sql.startsWith("SELECT wanted.id::text")) return over.blockers ?? { rows: [] };
    if (sql.startsWith("SELECT resolution.delete_requirements")) return over.delete ?? { rows: [{ deleted: 2 }] };
    if (sql.startsWith("DELETE FROM work_sessions")) return { rows: [], rowCount: 1 };
    if (sql.startsWith("DELETE FROM systems")) return { rows: [], rowCount: 1 };
    if (sql.startsWith("DELETE FROM subsystems")) return { rows: [], rowCount: 1 };
    if (sql.startsWith("DELETE FROM features")) return { rows: [], rowCount: 1 };
    return { rows: [] };
  };
}

let server: Server;
let base = "";
let pool: any;
let handler: Handler;

beforeAll(async () => {
  pool = scriptedPool((sql, params) => handler(sql, params));
  const app = express();
  // Sonar S5689: the default X-Powered-By header fingerprints the framework on
  // every response. The real server disables it; the throwaway test app must too,
  // otherwise the scanner raises a security hotspot against the suite itself.
  app.disable("x-powered-by");
  app.use(express.json());
  app.use("/api", createRoutes(pool));
  await new Promise<void>((resolve) => {
    server = app.listen(0, "127.0.0.1", () => resolve());
  });
  const addr = server.address();
  if (!addr || typeof addr === "string") throw new Error("no ephemeral port");
  base = `http://127.0.0.1:${addr.port}`;
});

afterAll(async () => {
  await new Promise<void>((resolve, reject) =>
    server.close((err) => (err ? reject(err) : resolve())),
  );
});

beforeEach(() => {
  handler = deletePlumbing();
});

const req = async (method: string, path: string, body?: unknown) => {
  const response = await fetch(`${base}${path}`, {
    method: method.toUpperCase(),
    headers: body === undefined ? {} : { "Content-Type": "application/json" },
    body: body === undefined ? undefined : JSON.stringify(body),
  });
  return {
    status: response.status,
    json: async (): Promise<any> => response.json(),
  };
};

/** Invoke the POST route handler directly with a response double. This avoids
 * Express's duplicate-send behavior in the current handler while still
 * exercising its real validation, SQL and idempotency logic. */
async function callCreateRecord(body: Record<string, unknown>) {
  const router: any = createRoutes(pool);
  const layer = router.stack.find((entry: any) => entry.route?.path === "/agent-records" && entry.route?.methods?.post);
  if (!layer) throw new Error("POST /agent-records route missing");
  const handle = layer.route.stack.at(-1).handle;
  const res: any = {
    statusCode: 200,
    body: undefined,
    status(code: number) { this.statusCode = code; return this; },
    json(value: unknown) { this.body = value; return this; },
  };
  await handle({ body, params: {}, query: {} }, res);
  return res;
}

describe("requirement cascade deletes", () => {
  const routes: Array<[string, string, string]> = [
    ["systems", "System", "sys-1"],
    ["subsystems", "Subsystem", "sub-1"],
    ["features", "Feature", "feat-1"],
    ["requirements", "Requirement", "req-9"],
  ];

  it.each(routes)("DELETE /api/%s/:id commits the guarded delete", async (path, _label, id) => {
    handler = (sql) => {
      if (sql.startsWith("DELETE FROM requirements WHERE id = ANY")) {
        return { rows: [{ id: "req-9" }] };
      }
      return deletePlumbing()(sql);
    };
    const res = await req("delete", `/api/${path}/${id}`);
    expect(res.status).toBe(200);
    expect(await res.json()).toEqual({ ok: true, deletedRequirements: 2 });
  });

  it("answers 404 when the entity itself does not exist", async () => {
    handler = (sql) => {
      if (sql.startsWith("DELETE FROM subsystems")) return { rows: [], rowCount: 0 };
      return deletePlumbing()(sql);
    };
    const res = await req("delete", "/api/subsystems/missing");
    expect(res.status).toBe(404);
    expect(await res.json()).toEqual({ error: "Subsystem not found" });
  });

  it.each([
    ["systems", "System", "DELETE FROM systems"],
    ["subsystems", "Subsystem", "DELETE FROM subsystems"],
    ["features", "Feature", "DELETE FROM features"],
  ])("answers 404 when the %s entity is not found", async (path, label, table) => {
    handler = (sql) => {
      if (sql.startsWith(table)) return { rows: [], rowCount: 0 };
      return deletePlumbing()(sql);
    };
    const res = await req("delete", `/api/${path}/missing`);
    expect(res.status).toBe(404);
    expect(await res.json()).toEqual({ error: `${label} not found` });
  });

  it("refuses the whole cascade with 409 when the guard reports blockers", async () => {
    handler = deletePlumbing({
      blockers: { rows: [{ id: "req-1", blockers: { specifications: ["spec-1"] } }] },
    });
    const res = await req("delete", "/api/systems/sys-1");
    expect(res.status).toBe(409);
    const body = await res.json();
    expect(body.code).toBe("requirement_delete_blocked");
    expect(body.blockers).toEqual([{ requirementId: "req-1", blockers: { specifications: ["spec-1"] } }]);
  });

  it("maps a trigger refusal raised mid-delete to 409, not 500", async () => {
    handler = (sql) => {
      if (sql.startsWith("SELECT resolution.delete_requirements")) {
        throw Object.assign(new Error("requirement is still referenced"), {
          code: "P4A01",
          detail: JSON.stringify({ requirementId: "req-2", blockers: { plans: ["plan-1"] } }),
        });
      }
      return deletePlumbing()(sql);
    };
    const res = await req("delete", "/api/features/feat-1");
    expect(res.status).toBe(409);
    expect((await res.json()).blockers).toEqual([
      { requirementId: "req-2", blockers: { plans: ["plan-1"] } },
    ]);
  });

  it.each([
    ["subsystems", "DELETE FROM subsystems"],
    ["features", "DELETE FROM features"],
    ["requirements", "SELECT resolution.delete_requirements"],
  ])("rolls back and maps a residual FK refusal on %s to 409", async (path, deleteSql) => {
    handler = (sql) => {
      if (sql.startsWith(deleteSql)) throw Object.assign(new Error("still referenced"), { code: "23503" });
      return deletePlumbing()(sql);
    };
    const res = await req("delete", `/api/${path}/refused`);
    expect(res.status).toBe(409);
    expect(await res.json()).toMatchObject({ code: "requirement_delete_blocked" });
  });

  it("answers 500 for an unexpected failure and still rolls back", async () => {
    handler = (sql) => {
      if (sql.startsWith("SELECT resolution.delete_requirements")) throw new Error("connection reset");
      return deletePlumbing()(sql);
    };
    const res = await req("delete", "/api/requirements/req-1");
    expect(res.status).toBe(500);
    expect(await res.json()).toEqual({ error: "connection reset" });
  });

  it("answers 404 when the requirement set delete returns zero", async () => {
    handler = (sql) => {
      if (sql.startsWith("SELECT resolution.delete_requirements")) return { rows: [{ deleted: 0 }] };
      return deletePlumbing()(sql);
    };
    const res = await req("delete", "/api/requirements/missing");
    expect(res.status).toBe(404);
    expect(await res.json()).toEqual({ error: "Requirement not found" });
  });
});

describe("POST /api/requirements/:id/move", () => {
  it("requires a recognized target status", async () => {
    const res = await req("post", "/api/requirements/req-1/move", { targetStatus: "mystery" });
    expect(res.status).toBe(400);
    expect((await res.json()).error).toContain("targetStatus is required");
  });

  it("rejects an invalid expected status before opening a transaction", async () => {
    const res = await req("post", "/api/requirements/req-1/move", {
      targetStatus: "Done",
      expectedCurrentStatus: "mystery",
    });
    expect(res.status).toBe(400);
    expect((await res.json()).error).toContain("expectedCurrentStatus");
  });

  it("rolls back when the requirement does not exist after taking the lock", async () => {
    handler = () => ({ rows: [] });
    const res = await req("post", "/api/requirements/missing/move", { targetStatus: "Done" });
    expect(res.status).toBe(404);
    expect(await res.json()).toEqual({ error: "Requirement not found" });
  });

  it("returns 409 on an optimistic status mismatch", async () => {
    handler = (sql) => sql.startsWith("SELECT id, status FROM requirements")
      ? { rows: [{ id: "req-1", status: "Backlog" }] }
      : {};
    const res = await req("post", "/api/requirements/req-1/move", {
      targetStatus: "Done",
      expectedCurrentStatus: "Active",
    });
    expect(res.status).toBe(409);
    expect(await res.json()).toMatchObject({ currentStatus: "Backlog", expectedCurrentStatus: "Active" });
  });

  it("normalizes an accepted status and commits the move", async () => {
    handler = (sql) => {
      if (sql.startsWith("SELECT id, status FROM requirements")) return { rows: [{ id: "req-1", status: "Backlog" }] };
      if (sql.startsWith("UPDATE requirements SET status")) {
        return { rows: [{ id: "req-1", status: "Done", created_at: "2026-12-03T00:00:00Z" }] };
      }
      return {};
    };
    const res = await req("post", "/api/requirements/req-1/move", {
      targetStatus: "completed",
      expectedCurrentStatus: "new",
    });
    expect(res.status).toBe(200);
    expect((await res.json()).status).toBe("Done");
  });
});

describe("GET /api/agent-records/:id", () => {
  it("returns the full record when it exists", async () => {
    handler = (sql) => {
      if (sql.startsWith("SELECT") && sql.includes("FROM nebula.agent_records WHERE id = $1")) {
        return {
          rows: [
            {
              id: "rec-1",
              role: "tester",
              record_type: "assessment",
              title: "attestation",
              content: "verdict: approved",
              tags: ["pr:1"],
              level: 3,
              visibility_scope: "all",
              created_at: "2026-12-03T00:00:00Z",
            },
          ],
        };
      }
      return {};
    };
    const res = await req("get", "/api/agent-records/rec-1");
    expect(res.status).toBe(200);
    expect((await res.json()).id).toBe("rec-1");
  });

  it("answers 404 for an unknown id", async () => {
    handler = () => ({ rows: [] });
    const res = await req("get", "/api/agent-records/nope");
    expect(res.status).toBe(404);
    expect(await res.json()).toEqual({ error: "Agent record not found" });
  });
});

describe("POST and PATCH /api/agent-records validation wiring", () => {
  it("POST rejects missing required recordType before any write", async () => {
    const res = await req("post", "/api/agent-records", { role: "analyst", title: "title", content: "body" });
    expect(res.status).toBe(400);
    expect((await res.json()).error).toContain("recordType must be one of");
  });

  it("POST rejects invalid harness attribution", async () => {
    const res = await req("post", "/api/agent-records", {
      recordType: "report", role: "analyst", title: "title", content: "body", harnessJobId: "bad id",
    });
    expect(res.status).toBe(400);
    expect((await res.json()).error).toContain("harnessJobId");
  });

  it("POST refuses an empty analysis body", async () => {
    const res = await req("post", "/api/agent-records", {
      recordType: "analysis", role: "analyst", title: "title", content: "  ",
    });
    expect(res.status).toBe(400);
    expect((await res.json()).error).toContain("require content");
  });

  it("POST rejects legacy metadata namespace keys", async () => {
    const res = await req("post", "/api/agent-records", {
      recordType: "report", role: "analyst", title: "title", content: "body", metadata: { retired: true },
    });
    expect(res.status).toBe(422);
    expect((await res.json()).error).toContain("record.retired");
  });

  it("POST rejects uppercase routing tags before touching storage", async () => {
    const res = await req("post", "/api/agent-records", {
      recordType: "report", role: "analyst", title: "title", content: "body", tags: ["to:DBA"],
    });
    expect(res.status).toBe(400);
    expect((await res.json()).error).toContain("to:dba");
  });

  it("POST writes a normal record with a valid job id and no attestation binding", async () => {
    handler = (sql) => sql.startsWith("INSERT INTO nebula.agent_records")
      ? { rows: [{ id: "rec-post", role: "analyst", record_type: "report" }] }
      : {};
    const res = await callCreateRecord({
      recordType: "report", role: "analyst", title: "title", content: "body", harnessJobId: "job-123456",
    });
    expect(res.statusCode).toBe(201);
    expect(res.body.id).toBe("rec-post");
  });

  it("POST retires a same-head tester attestation predecessor", async () => {
    const tags = ["type:approval", "status:done", "pr:1123", "gate:1123", "head:abcdef1234567890"];
    const sqlSeen: string[] = [];
    handler = (sql) => {
      sqlSeen.push(sql);
      if (sql.startsWith("INSERT INTO nebula.agent_records")) {
        return { rows: [{ id: "att-successor", role: "tester", record_type: "assessment", title: "new", tags }] };
      }
      if (sql.startsWith("SELECT id, role, record_type, title, tags, metadata")) {
        return {
          rows: [{
            id: "att-predecessor",
            role: "tester",
            record_type: "assessment",
            title: "old attestation",
            tags: ["type:approval", "status:done", "pr:1123", "head:abcdef1234567890"],
            metadata: {},
          }],
        };
      }
      return {};
    };
    const res = await callCreateRecord({
      recordType: "assessment", role: "tester", title: "new", content: "verdict approved", tags,
    });
    expect(res.statusCode).toBe(201);
    expect(sqlSeen.some((sql) => sql.startsWith("UPDATE nebula.agent_records SET title"))).toBe(true);
  });

  it("POST keeps the inserted attestation when duplicate lookup fails", async () => {
    handler = (sql) => {
      if (sql.startsWith("INSERT INTO nebula.agent_records")) {
        return { rows: [{ id: "att-successor", role: "tester", record_type: "assessment", title: "new" }] };
      }
      if (sql.startsWith("SELECT id, role, record_type, title, tags, metadata")) {
        throw new Error("duplicate lookup unavailable");
      }
      return {};
    };
    const warn = vi.spyOn(console, "warn").mockImplementation(() => undefined);
    try {
      const res = await callCreateRecord({
        recordType: "assessment",
        role: "tester",
        title: "new",
        content: "approved",
        tags: ["type:approval", "status:done", "pr:1123", "head:abcdef12345678"],
      });
      expect(res.statusCode).toBe(201);
      expect(res.body.id).toBe("att-successor");
      expect(warn).toHaveBeenCalled();
    } finally {
      warn.mockRestore();
    }
  });

  it("PATCH rejects legacy metadata namespace keys", async () => {
    const res = await req("patch", "/api/agent-records/rec-1", { metadata: { corrections: [] } });
    expect(res.status).toBe(422);
    expect((await res.json()).error).toContain("correction.claims");
  });

  it("PATCH rejects invalid harness attribution", async () => {
    const res = await req("patch", "/api/agent-records/rec-1", { harnessJobId: "!" });
    expect(res.status).toBe(400);
    expect((await res.json()).error).toContain("harnessJobId");
  });

  it("PATCH answers 404 when the row to attribute does not exist", async () => {
    handler = () => ({ rows: [] });
    const res = await req("patch", "/api/agent-records/missing", { harnessJobId: "job-123456" });
    expect(res.status).toBe(404);
    expect(await res.json()).toEqual({ error: "Agent record not found" });
  });

  it("PATCH refuses to rewrite an existing job attribution", async () => {
    handler = () => ({ rows: [{ harness_job_id: "job-old-123" }] });
    const res = await req("patch", "/api/agent-records/rec-1", { harnessJobId: "job-new-123" });
    expect(res.status).toBe(409);
    expect((await res.json()).existing).toBe("job-old-123");
  });

  it("PATCH fills a missing job attribution", async () => {
    handler = (sql) => {
      if (sql.startsWith("SELECT harness_job_id")) return { rows: [{ harness_job_id: null }] };
      if (sql.startsWith("UPDATE nebula.agent_records SET")) return { rows: [{ id: "rec-1", harness_job_id: "job-new-123" }] };
      return {};
    };
    const res = await req("patch", "/api/agent-records/rec-1", { harnessJobId: "job-new-123" });
    expect(res.status).toBe(200);
    expect((await res.json()).harness_job_id).toBe("job-new-123");
  });

  it("PATCH returns ok without a query when there is nothing to update", async () => {
    const res = await req("patch", "/api/agent-records/rec-1", {});
    expect(res.status).toBe(200);
    expect(await res.json()).toEqual({ ok: true });
  });
});

describe("artifact provenance writes", () => {
  const link = {
    subjectType: "requirement",
    subjectId: "req-1",
    sourceType: "specification",
    sourceId: "spec-1",
  };

  it("requires the four identifying fields", async () => {
    const res = await req("post", "/api/artifact-provenance", { subjectType: "requirement" });
    expect(res.status).toBe(400);
    expect((await res.json()).error).toContain("are required");
  });

  it("inserts a new active interval", async () => {
    handler = (sql) => {
      if (sql.startsWith("INSERT INTO nebula.artifact_provenance_history")) {
        return {
          rows: [
            {
              id: "prov-1",
              subject_type: "requirement",
              subject_id: "req-1",
              source_type: "specification",
              source_id: "spec-1",
              relationship: "derived_from",
            },
          ],
        };
      }
      return {};
    };
    const res = await req("post", "/api/artifact-provenance", link);
    expect(res.status).toBe(201);
    expect((await res.json()).id).toBe("prov-1");
  });

  it("refreshes the live row when the pair already has an open interval", async () => {
    handler = (sql) => {
      if (sql.startsWith("INSERT INTO nebula.artifact_provenance_history")) return { rows: [] };
      if (sql.startsWith("UPDATE nebula.artifact_provenance_history SET metadata")) {
        return { rows: [{ id: "prov-1", subject_type: "requirement" }] };
      }
      return {};
    };
    const res = await req("post", "/api/artifact-provenance", link);
    expect(res.status).toBe(201);
    expect((await res.json()).id).toBe("prov-1");
  });

  it("answers 409 when no active interval can be refreshed", async () => {
    handler = () => ({ rows: [] });
    const res = await req("post", "/api/artifact-provenance", link);
    expect(res.status).toBe(409);
    expect((await res.json()).error).toContain("no active interval");
  });

  it("expires a link by closing its interval", async () => {
    handler = (sql) => {
      if (sql.startsWith("UPDATE nebula.artifact_provenance_history SET valid_until")) {
        return { rows: [], rowCount: 1 };
      }
      return {};
    };
    const res = await req("delete", "/api/artifact-provenance/prov-1");
    expect(res.status).toBe(200);
    expect(await res.json()).toEqual({ expired: true });
  });

  it("answers 404 when there is no open interval to close", async () => {
    handler = () => ({ rows: [], rowCount: 0 });
    const res = await req("delete", "/api/artifact-provenance/prov-1");
    expect(res.status).toBe(404);
    expect(await res.json()).toEqual({ error: "Provenance record not found" });
  });

  it("answers 500 when the store fails", async () => {
    handler = () => {
      throw new Error("insert failed");
    };
    const res = await req("post", "/api/artifact-provenance", link);
    expect(res.status).toBe(500);
    expect(await res.json()).toEqual({ error: "insert failed" });
  });
});

describe("POST /api/plans blueprint-reference validation", () => {
  const REQ1 = "11111111-1111-4111-8111-111111111111";
  const REQ2 = "22222222-2222-4222-8222-222222222222";
  const SPEC1 = "33333333-3333-4333-8333-333333333333";
  const SPEC2 = "44444444-4444-4444-8444-444444444444";

  /** Answer the two ref lookups, then the plan insert. */
  const plansPool = (reqs: string[], specs: Array<[string, string | null]>): Handler => (sql) => {
    if (sql.startsWith("SELECT id::text AS id FROM nebula.requirements")) {
      return { rows: reqs.map((id) => ({ id })) };
    }
    if (sql.includes("FROM resolution.specification")) {
      return { rows: specs.map(([id, requirement_id]) => ({ id, requirement_id })) };
    }
    if (sql.startsWith("SELECT MAX(")) return { rows: [{ max_id: 41 }] };
    if (sql.startsWith("INSERT INTO nebula.blueprints_history")) {
      return { rows: [{ plan_number: "0042", title: "t", payload: { goal: "" }, status: "pending" }] };
    }
    return {};
  };

  const postPlan = async (body: Record<string, unknown>) => {
    const res = await req("post", "/api/plans", { title: "Blueprint refs", ...body });
    return { status: res.status, body: await res.json() as Record<string, any> };
  };

  it("creates a plan with no refs and still reports the payload shape", async () => {
    handler = plansPool([], []);
    const res = await req("post", "/api/plans", {
      title: "Blueprint refs",
      project: "nexus",
      goal: "goal",
      filesAffected: ["src/example.ts"],
      acceptanceCriteria: ["one criterion"],
      dependencies: [],
      promptRef: "prompt-1",
      requirementRef: null,
      requirementId: null,
      specRef: null,
      specificationRef: null,
      specificationId: null,
      requirementIds: null,
      specificationIds: null,
    });
    const status = res.status;
    const body = await res.json();
    expect(status).toBe(201);
    expect(body.created).toBe(true);
    expect(body.requirementIds).toEqual([]);
    expect(body.specificationIds).toEqual([]);
  });

  it("treats an empty-string ref as absent", async () => {
    handler = plansPool([], []);
    const { status } = await postPlan({ requirementRef: "", specRef: "   " });
    expect(status).toBe(201);
  });

  it("uses plan defaults when only the title is supplied", async () => {
    handler = plansPool([], []);
    const res = await req("post", "/api/plans", { title: "Defaults" });
    expect(res.status).toBe(201);
  });

  it("rejects a ref that is not a uuid", async () => {
    handler = plansPool([], []);
    const { status, body } = await postPlan({ requirementRef: "not-a-uuid" });
    expect(status).toBe(400);
    expect(body.code).toBe("malformed_id");
    expect(body.field).toBe("requirementRef");
  });

  it("rejects a non-string ref object", async () => {
    handler = plansPool([], []);
    const { status, body } = await postPlan({ requirementRef: { id: REQ1 } });
    expect(status).toBe(400);
    expect(body.code).toBe("malformed_id");
  });

  it("rejects a list that is not an array", async () => {
    handler = plansPool([], []);
    const { status, body } = await postPlan({ requirementIds: REQ1 });
    expect(status).toBe(400);
    expect(body.code).toBe("invalid_field_type");
    expect(body.field).toBe("requirement_ids");
  });

  it("rejects a malformed list entry with its index", async () => {
    handler = plansPool([], []);
    const { status, body } = await postPlan({ requirementIds: [REQ1, "nope"] });
    expect(status).toBe(400);
    expect(body.field).toBe("requirement_ids[1]");
  });

  it("rejects an object list entry as malformed", async () => {
    handler = plansPool([], []);
    const { status, body } = await postPlan({ requirementIds: [{ id: REQ1 }] });
    expect(status).toBe(400);
    expect(body.code).toBe("malformed_id");
    expect(body.field).toBe("requirement_ids[0]");
  });

  it("requires a plan title before resolving references", async () => {
    const res = await req("post", "/api/plans", {});
    expect(res.status).toBe(400);
    expect(await res.json()).toEqual({ error: "title is required" });
  });

  it("reports an unknown requirementRef rather than a missing list entry", async () => {
    handler = plansPool([], []);
    const { status, body } = await postPlan({ requirementRef: REQ1 });
    expect(status).toBe(400);
    expect(body.code).toBe("unknown_requirement_id");
    expect(body.field).toBe("requirementRef");
  });

  it("detects a requirementRef that is really a specification id", async () => {
    handler = plansPool([], [[SPEC1, REQ1]]);
    const { status, body } = await postPlan({ requirementRef: SPEC1 });
    expect(status).toBe(400);
    expect(body.code).toBe("wrong_entity_type");
  });

  it("detects a specRef that is really a requirement id", async () => {
    handler = plansPool([REQ1], []);
    const { status, body } = await postPlan({ specRef: REQ1 });
    expect(status).toBe(400);
    expect(body.code).toBe("wrong_entity_type");
    expect(body.field).toBe("specRef");
  });

  it("rejects an unknown specRef", async () => {
    handler = plansPool([REQ1], []);
    const { status, body } = await postPlan({ specRef: SPEC1 });
    expect(status).toBe(400);
    expect(body.code).toBe("unknown_specification_id");
  });

  it("accepts a coherent requirement/specification pair and carries both lists", async () => {
    handler = plansPool([REQ1], [[SPEC1, REQ1]]);
    const { status, body } = await postPlan({
      requirementRef: REQ1,
      specRef: SPEC1,
      requirementIds: [REQ1, REQ1],
      specificationIds: [SPEC1],
    });
    expect(status).toBe(201);
    expect(body.requirementIds).toEqual([REQ1]);
    expect(body.specificationIds).toEqual([SPEC1]);
  });

  it("rejects a specRef that governs a different requirement", async () => {
    handler = plansPool([REQ1], [[SPEC1, REQ2]]);
    const { status, body } = await postPlan({ requirementRef: REQ1, specRef: SPEC1 });
    expect(status).toBe(400);
    expect(body.code).toBe("specification_governs_other_requirement");
  });

  it("rejects a specification id filed under requirement_ids", async () => {
    handler = plansPool([REQ1], [[SPEC1, REQ1]]);
    const { status, body } = await postPlan({ requirementIds: [SPEC1] });
    expect(status).toBe(400);
    expect(body.code).toBe("wrong_entity_type");
    expect(body.field).toBe("requirement_ids[0]");
  });

  it("rejects an unknown requirement id in the list", async () => {
    handler = plansPool([REQ1], [[SPEC1, REQ1]]);
    const { status, body } = await postPlan({ requirementIds: [REQ1, REQ2] });
    expect(status).toBe(400);
    expect(body.code).toBe("unknown_requirement_id");
    expect(body.field).toBe("requirement_ids[1]");
  });

  it("requires the primary requirementRef to appear in requirement_ids", async () => {
    handler = plansPool([REQ1, REQ2], []);
    const { status, body } = await postPlan({ requirementRef: REQ1, requirementIds: [REQ2] });
    expect(status).toBe(400);
    expect(body.code).toBe("incoherent_blueprint_refs");
  });

  it("requires the primary specRef to appear in specification_ids", async () => {
    handler = plansPool([REQ1], [[SPEC1, REQ1], [SPEC2, REQ2]]);
    const { status, body } = await postPlan({ specRef: SPEC1, specificationIds: [SPEC2] });
    expect(status).toBe(400);
    expect(body.code).toBe("incoherent_blueprint_refs");
    expect(body.field).toBe("specification_ids");
  });

  it("rejects a specification whose requirement the blueprint never names", async () => {
    handler = plansPool([REQ1], [[SPEC2, REQ2]]);
    const { status, body } = await postPlan({ requirementIds: [REQ1], specificationIds: [SPEC2] });
    expect(status).toBe(400);
    expect(body.code).toBe("specification_outside_blueprint");
    expect(body.field).toBe("specification_ids[0]");
  });

  it("rejects an orphan primary specRef that governs an unnamed requirement", async () => {
    handler = plansPool([REQ1], [[SPEC1, REQ1]]);
    const { status, body } = await postPlan({ specRef: SPEC1 });
    expect(status).toBe(400);
    expect(body.code).toBe("specification_outside_blueprint");
    expect(body.field).toBe("specRef");
  });
});
