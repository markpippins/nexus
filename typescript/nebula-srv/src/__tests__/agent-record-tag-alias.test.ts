/**
 * Hermetic HTTP tests for the `tags` alias on GET /api/agent-records
 * (plan 8261683).
 *
 * Why: the handler read only the singular `tag` query param. Role docs
 * (.opencode/agents/engineer.md, planner health check) and MCP clients send
 * the plural `tags=`, which was silently ignored — the unfiltered table
 * (20183 rows live) came back instead of the tagged subset. These tests pin
 * the alias through the HTTP surface with a scripted Pool: the captured bind
 * params must carry the requested tags for both spellings, and `tag` +
 * `tags` together must AND.
 */

import { afterAll, beforeAll, beforeEach, describe, expect, it } from "vitest";
import express from "express";
import type { Server } from "node:http";
import { createRoutes } from "../routes";

type Row = Record<string, any>;
type Scripted = { rows?: Row[]; rowCount?: number | null };
type Handler = (sql: string, params?: any[]) => Scripted;

const norm = (sql: string) => sql.replace(/\s+/g, " ").trim();

const seen: { sql: string; params?: any[] }[] = [];

function scriptedPool(handler: Handler) {
  const client = () => ({
    query: async (sql: string, params?: any[]) => {
      const n = norm(sql);
      seen.push({ sql: n, params });
      const out = handler(n, params);
      return { rows: out.rows ?? [], rowCount: out.rowCount ?? null };
    },
    release: () => undefined,
  });
  return {
    connect: async () => client(),
    query: (sql: string, params?: any[]) => client().query(sql, params),
  } as any;
}

/** Agent-record list plumbing: data query returns one row, count query its total. */
function listPlumbing(over: { data?: Scripted; count?: Scripted } = {}): Handler {
  return (sql) => {
    if (sql.includes("COUNT(*)::int AS total")) {
      return over.count ?? { rows: [{ total: 22 }] };
    }
    if (sql.includes("FROM nebula.agent_records")) {
      return (
        over.data ?? {
          rows: [
            {
              id: "0b000000-0000-0000-0000-000000000001",
              record_type: "engineering_log",
              role: "engineer",
              model: null,
              title: "t",
              source_path: null,
              tags: ["type:blocker"],
              metadata: null,
              content_length: 3,
              system_id: null,
              subsystem_id: null,
              feature_id: null,
              plan_ref: null,
              created_at: new Date("2026-12-30T00:00:00Z"),
              recorded_on_dt: null,
              level: 2,
              visibility_scope: "all",
            },
          ],
        }
      );
    }
    return { rows: [] };
  };
}

let server: Server;
let base = "";
let handler: Handler;

beforeAll(async () => {
  const pool = scriptedPool((sql, params) => handler(sql, params));
  const app = express();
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
    server.close((err) => (err ? reject(err) : resolve()))
  );
});

beforeEach(() => {
  handler = listPlumbing();
  seen.length = 0;
});

const get = async (path: string) => {
  const response = await fetch(`${base}${path}`);
  return { status: response.status, json: async (): Promise<any> => response.json() };
};

/** Bind params of the data query (first agent_records SELECT), flattened. */
const dataParams = () =>
  seen
    .filter((s) => s.sql.includes("FROM nebula.agent_records") && !s.sql.includes("COUNT"))
    .flatMap((s) => s.params ?? []);

describe("GET /api/agent-records tags alias (plan 8261683)", () => {
  it("filters on the plural tags= spelling like the documented clients send", async () => {
    const res = await get("/api/agent-records?tags=type:blocker&limit=5");
    expect(res.status).toBe(200);
    const body = await res.json();
    expect(body.total).toBe(22);
    expect(body.items).toHaveLength(1);
    expect(dataParams()).toContain("type:blocker");
  });

  it("treats tags= with two values as AND, same as repeated tag=", async () => {
    const res = await get("/api/agent-records?tags=type:change,status:flagged&limit=5");
    expect(res.status).toBe(200);
    const params = dataParams();
    expect(params).toContain("type:change");
    expect(params).toContain("status:flagged");
  });

  it("merges tag= and tags= into one AND set when both are sent", async () => {
    const res = await get("/api/agent-records?tag=to:engineer&tags=type:blocker&limit=5");
    expect(res.status).toBe(200);
    const params = dataParams();
    expect(params).toContain("to:engineer");
    expect(params).toContain("type:blocker");
  });

  it("still filters on the singular tag= spelling", async () => {
    const res = await get("/api/agent-records?tag=type:blocker&limit=5");
    expect(res.status).toBe(200);
    expect(dataParams()).toContain("type:blocker");
  });

  it("applies no tag clause when neither spelling is sent", async () => {
    const res = await get("/api/agent-records?limit=5");
    expect(res.status).toBe(200);
    const dataSql = seen.find(
      (s) => s.sql.includes("FROM nebula.agent_records") && !s.sql.includes("COUNT")
    )?.sql;
    expect(dataSql).not.toContain("unnest(tags)");
  });
});
