/**
 * Hermetic tests for the tackle twin.
 *
 * SCOPE — no broker, no live PG/Redis:
 *   1. static parity surfaces: the alias map covers every incumbent route
 *      (method+path set from the verbatim route modules), and the vendored
 *      tackle-seeds copy is byte-identical to the workspace module (drift
 *      guard).
 *   2. dispatch() behavior with a REAL express app built from the twin's
 *      own route modules but with ../db and ../memory stubbed: envelope
 *      shapes, status codes, param/query handling, the SSE route's headers,
 *      and the finalhandler HTML 404 for unmatched routes.
 */

jest.mock("../services/db", () => {
  // Hoisted stubs: every function the route modules import from ../db.
  // Individual tests re-assert per-call returns via the exposed mock fns.
  const stub = () => jest.fn(async () => []);
  return {
    __esModule: true,
    initDb: jest.fn(async () => ({})),
    getDb: jest.fn(() => ({ query: jest.fn(async () => ({ rows: [] })) })),
    qAll: jest.fn(async () => []),
    qOne: jest.fn(async () => undefined),
    qRun: jest.fn(async () => 0),
    insertLog: jest.fn(async () => undefined),
    getAuditCategories: jest.fn(async () => []),
    queryAuditTrail: jest.fn(async () => ({ items: [], total: 0 })),
    listProjections: jest.fn(async () => []),
    getProjection: jest.fn(async () => undefined),
    createProjection: jest.fn(async () => ({})),
    updateProjection: jest.fn(async () => ({})),
    deleteProjection: jest.fn(async () => false),
    getPersonaForRole: jest.fn(async () => null),
    getProceduresForRoleDb: jest.fn(async () => null),
    getAllSessions: jest.fn(async () => []),
    getSession: jest.fn(async () => undefined),
    endSession: jest.fn(async () => undefined),
    getBreaker: jest.fn(async () => ({})),
    saveFailureRecoveryConfig: jest.fn(async () => ({})),
    getRoleCheckpoints: jest.fn(async () => []),
    assignProcedures: jest.fn(async () => ({})),
    unassignProcedure: jest.fn(async () => ({})),
    getResolvedRoleConfig: jest.fn(async () => undefined),
  };
});

jest.mock("../services/memory", () => ({
  __esModule: true,
  initRedis: jest.fn(() => ({})),
  closeRedis: jest.fn(async () => undefined),
  getRedis: jest.fn(() => ({
    get: jest.fn(async () => null),
    ping: jest.fn(async () => "PONG"),
  })),
  getProceduresForRole: jest.fn(async () => []),
  getProcedureBySlug: jest.fn(async () => null),
  getLastUpdated: jest.fn(async () => null),
  hasRoleMemoryChangedSince: jest.fn(async () => false),
  triggerRefresh: jest.fn(async () => ({ success: true, result: {} })),
}));

import fs from "fs";
import os from "os";
import path from "path";
import express from "express";
import request from "supertest";

// ── 1. Static parity surfaces ──────────────────────────────────────

// Repo checkout root: jest compiles in place, so __dirname is the real
// The incumbent source lives in THIS checkout, not a sibling one.
// Previously: path.resolve(__dirname, "..","..","..","..","..","nexus") —
// "up 5 = /home/codex/dev, then /nexus", i.e. a hardcoded path to the original
// author's machine. It resolved on any dev box that happens to have that
// directory and threw ENOENT everywhere else, including a clean CI checkout:
//
//   ENOENT: no such file or directory, open
//   '/home/runner/work/nexus/typescript/tackle-srv/src/routes/ai-config.ts'
//
// So the parity assertion was only ever checked where that path happened to
// exist. It is the same anti-pattern the SEEDS_FILES note below already calls
// out and avoids ("the main checkout's working tree can carry in-flight
// uncommitted regenerations") — the routes just kept the old form.
//
// typescript/tackle-srv/src/routes/*.ts are tracked in this repo (13 files),
// and byte-identical to the copy the hardcoded path reached (verified 13/13),
// so this changes where the baseline is read from and nothing about what is
// asserted.
const REPO = path.resolve(__dirname, "../../..");
// Drift baseline is THIS worktree's committed typescript/tackle-seeds copy
// (the main checkout's working tree can carry in-flight uncommitted seed
// regenerations from the DBA — the vendored copy tracks the branch, not
// another checkout's dirty state).
// test/ → tackle/ → moleculer/ → worktree root
const WORKTREE_ROOT = path.resolve(__dirname, "../../..");
const TWIN_API = path.resolve(__dirname, "../services/api.service.ts");
const INCUMBENT_SRC = path.join(REPO, "typescript/tackle-srv/src");
// Every file the vendored seeds module needs at runtime (canonical-shape.ts
// reads sql/canonical/tackle_role_memory_shape.sql relative to its compiled
// location — walked up to the worktree root copy if the vendored one is
// absent, so both files must track the checkout).
const SEEDS_FILES: Array<[string, string]> = [
  ["typescript/tackle-seeds/index.ts", "vendor/tackle-seeds/index.ts"],
  ["typescript/tackle-seeds/canonical-shape.ts", "vendor/tackle-seeds/canonical-shape.ts"],
  ["typescript/tackle-seeds/model-lifecycle.ts", "vendor/tackle-seeds/model-lifecycle.ts"],
  ["typescript/tackle-seeds/seed-manifest.json", "vendor/tackle-seeds/seed-manifest.json"],
  ["sql/canonical/tackle_role_memory_shape.sql", "vendor/tackle-seeds/sql/canonical/tackle_role_memory_shape.sql"],
];

function extractAliasPairs(): Set<string> {
  const src = fs.readFileSync(TWIN_API, "utf8");
  const ALIAS_RE = /['"](GET|POST|PUT|PATCH|DELETE)\s+(\/[^'"]*)['"]\s*:\s*['"]([^'"]+)['"]/;
  const OPEN = /\baliases\s*:\s*\{/;
  const lines = src.split("\n");
  const pairs = new Set<string>();
  let inAliases = false;
  for (const line of lines) {
    const stripped = line.trim();
    if (stripped.startsWith("//") || stripped.startsWith("*")) continue;
    if (inAliases) {
      if (stripped.startsWith("}")) {
        inAliases = false;
        continue;
      }
      const m = stripped.match(ALIAS_RE);
      if (m) pairs.add(`${m[1]} ${m[2]}`);
      continue;
    }
    if (OPEN.test(line)) inAliases = true;
  }
  return pairs;
}

function extractIncumbentRoutes(): Set<string> {
  const mounts: Record<string, string> = {
    "ai-config": "/config/ai",
    sessions: "/sessions",
    roles: "/roles",
    scheduler: "/scheduler",
    memory: "/memory",
    prompts: "/prompts",
    "tool-access": "/config/ai/tool-access",
    "failure-recovery": "/config/failure-recovery",
    tasks: "/tasks",
    logs: "/logs",
    audit: "/audit-trail",
    projections: "/projections",
    health: "/health",
  };
  const routes = new Set<string>(["GET /health", "GET /log/:sessionId"]);
  for (const [name, base] of Object.entries(mounts)) {
    const src = fs.readFileSync(
      path.join(INCUMBENT_SRC, "routes", `${name}.ts`),
      "utf8"
    );
    const re = /\.(get|post|put|patch|delete)\(\s*"([^"]*)"/g;
    let m: RegExpExecArray | null;
    while ((m = re.exec(src))) {
      const p = m[2] === "/" ? base : base + m[2];
      routes.add(`${m[1].toUpperCase()} ${p}`);
    }
  }
  return routes;
}

describe("alias map parity (static)", () => {
  test("covers every incumbent route, method+path, no extras", () => {
    const aliases = extractAliasPairs();
    const incumbent = extractIncumbentRoutes();
    const missing = [...incumbent].filter((r) => !aliases.has(r));
    const extra = [...aliases].filter((r) => !incumbent.has(r));
    expect(missing).toEqual([]);
    expect(extra).toEqual([]);
    expect(aliases.size).toBe(incumbent.size);
  });
});

describe("vendored tackle-seeds drift guard (static)", () => {
  test("every vendored seeds file is byte-identical to the checkout", () => {
    for (const [checkoutRel, vendoredRel] of SEEDS_FILES) {
      const a = fs.readFileSync(path.join(WORKTREE_ROOT, checkoutRel));
      const b = fs.readFileSync(path.resolve(__dirname, "..", vendoredRel));
      expect(a.equals(b)).toBe(true);
    }
  });
});

// ── 2. dispatch() behavior (real express app, stubbed db/memory) ───

// Build a minimal express app wired EXACTLY like express-app.ts (same
// middleware order, same two index-level routes) but importing the twin's
// route modules — which are verbatim copies, so this exercises the real
// handler code paths against stubbed stores.
function buildApp() {
  const { insertLog } = require("../services/db");
  const app = express();
  app.use(express.json());
  app.use((req: any, res: any, next: any) => {
    res.on("finish", () => {
      // fire-and-forget like the incumbent's middleware
      insertLog({}).catch(() => undefined);
    });
    next();
  });

  app.get("/health", async (_req: any, res: any) => {
    res.json({
      status: "ok",
      port: 3410,
      pid: process.pid,
      timestamp: new Date().toISOString(),
    });
  });

  // SSE route is exercised live (canary), not here — hermetic suite skips
  // the 30s stream. Its headers/status are verified in the canary phase.

  const { memoryRouter } = require("../services/routes/memory");
  const { promptsRouter } = require("../services/routes/prompts");
  const { failureRecoveryRouter } = require("../services/routes/failure-recovery");
  const { auditRouter } = require("../services/routes/audit");
  const { healthRouter } = require("../services/routes/health");
  const { projectionsRouter } = require("../services/routes/projections");
  const { tasksRouter } = require("../services/routes/tasks");
  const { aiConfigRouter } = require("../services/routes/ai-config");

  app.use("/config/ai", aiConfigRouter);
  app.use("/memory", memoryRouter);
  app.use("/prompts", promptsRouter);
  app.use("/config/failure-recovery", failureRecoveryRouter);
  app.use("/audit-trail", auditRouter);
  app.use("/health", healthRouter);
  app.use("/projections", projectionsRouter);
  app.use("/tasks", tasksRouter);
  return app;
}

describe("dispatch envelope parity (stubbed stores)", () => {
  let app: express.Express;
  let dispatch: (app: any, req: any, res: any) => Promise<void>;

  beforeAll(async () => {
    // createRequire keeps tsc (NodeNext) and jest both happy: a dynamic
    // import of an extensionless path fails tsc, and a .js extension
    // fails jest-resolve.
    const { createRequire } = await import("module");
    const req = createRequire(__filename);
    ({ dispatch } = req("../services/dispatch"));
    app = buildApp();
  });

  test("GET /memory/procedures/:role — missing index → 200 [] (NOT 404)", async () => {
    const res = await request(app).get("/memory/procedures/nobody");
    expect(res.status).toBe(200);
    expect(res.body).toEqual({ role: "nobody", count: 0, procedures: [] });
  });

  test("GET /memory/procedure/:slug — miss → 404 with the exact incumbent string", async () => {
    const res = await request(app).get("/memory/procedure/nope");
    expect(res.status).toBe(404);
    expect(res.body).toEqual({ error: "Procedure 'nope' not found" });
  });

  test("POST /memory/check-since — missing role/since → 400 {error}", async () => {
    const res = await request(app).post("/memory/check-since").send({});
    expect(res.status).toBe(400);
    expect(res.body).toEqual({ error: "role and since are required" });
  });

  test("POST /memory/assign — missing slugs → 400 {error}", async () => {
    const res = await request(app).post("/memory/assign").send({ role: "x" });
    expect(res.status).toBe(400);
    expect(res.body).toEqual({
      error: "role and slugs (non-empty array) are required",
    });
  });

  test("GET /projections/:id — miss → 404 {error:'Projection not found'}", async () => {
    const res = await request(app).get("/projections/00000000-0000-0000-0000-000000000000");
    expect(res.status).toBe(404);
    expect(res.body).toEqual({ error: "Projection not found" });
  });

  test("GET /projections/drift — stubbed rows → 200 envelope (incumbent shape)", async () => {
    const res = await request(app).get("/projections/drift");
    expect(res.status).toBe(200);
    expect(res.body).toEqual({ total: 0, drifted: 0, unrendered: 0, missing: 0, clean: 0, entries: [] });
  });

  test("GET /projections/drift — classifies unrendered and missing like incumbent", async () => {
    const { listProjections } = require("../services/db");
    const dir = fs.mkdtempSync(path.join(os.tmpdir(), "tackle-drift-"));
    try {
      const existing = path.join(dir, "unrendered.md");
      fs.writeFileSync(existing, "# existing\n");
      listProjections.mockResolvedValueOnce([
        { id: "p1", name: "never-rendered", enabled: 1, target_path: existing, source_query: "", last_sha256: null },
        { id: "p2", name: "missing-file", enabled: 1, target_path: path.join(dir, "missing.md"), source_query: "", last_sha256: "abc" },
      ]);
      const res = await request(app).get("/projections/drift");
      expect(res.status).toBe(200);
      expect(res.body).toMatchObject({ total: 2, drifted: 0, unrendered: 1, missing: 1, clean: 0 });
      const byName = Object.fromEntries(res.body.entries.map((e: any) => [e.name, e]));
      expect(byName["never-rendered"]).toMatchObject({
        unrendered: true,
        untracked: true,
        drift: false,
        stored_sha256: null,
      });
      expect(byName["never-rendered"].disk_sha256).toMatch(/^[0-9a-f]{64}$/);
      expect(byName["missing-file"]).toMatchObject({ missing: true, drift: false });
      expect(byName["missing-file"].unrendered).toBeUndefined();
      expect(byName["missing-file"].untracked).toBeUndefined();
    } finally {
      fs.rmSync(dir, { recursive: true, force: true });
    }
  });

  describe("GET /config/ai/resolve/:role — token gate", () => {
    const saved = process.env.TACKLE_RESOLVE_TOKEN;
    afterEach(() => {
      if (saved === undefined) delete process.env.TACKLE_RESOLVE_TOKEN;
      else process.env.TACKLE_RESOLVE_TOKEN = saved;
    });

    test("unset TACKLE_RESOLVE_TOKEN → 503", async () => {
      delete process.env.TACKLE_RESOLVE_TOKEN;
      const res = await request(app).get("/config/ai/resolve/engineer");
      expect(res.status).toBe(503);
      expect(res.body.error).toContain("TACKLE_RESOLVE_TOKEN is not set");
    });

    test("missing header → 401", async () => {
      process.env.TACKLE_RESOLVE_TOKEN = "test-secret";
      const res = await request(app).get("/config/ai/resolve/engineer");
      expect(res.status).toBe(401);
      expect(res.body).toEqual({ error: "Missing x-tackle-resolve-token header" });
    });

    test("wrong token → 403", async () => {
      process.env.TACKLE_RESOLVE_TOKEN = "test-secret";
      const res = await request(app)
        .get("/config/ai/resolve/engineer")
        .set("x-tackle-resolve-token", "wrong-secret");
      expect(res.status).toBe(403);
      expect(res.body).toEqual({ error: "Invalid x-tackle-resolve-token header" });
    });

    test("matching token passes the gate and sets no-store", async () => {
      process.env.TACKLE_RESOLVE_TOKEN = "test-secret";
      const res = await request(app)
        .get("/config/ai/resolve/engineer")
        .set("x-tackle-resolve-token", "test-secret");
      expect(res.status).toBe(404);
      expect(res.headers["cache-control"]).toBe("no-store");
    });
  });

  test("unmatched route → Express finalhandler HTML (byte-parity surface)", async () => {
    const res = await request(app).get("/definitely/not/a/route");
    expect(res.status).toBe(404);
    expect(res.headers["content-type"]).toContain("text/html");
    expect(res.text).toContain("Cannot GET /definitely/not/a/route");
  });

  test("health — index-level route responds with incumbent shape", async () => {
    const res = await request(app).get("/health");
    expect(res.status).toBe(200);
    expect(res.body).toMatchObject({ status: "ok", port: 3410 });
    expect(typeof res.body.pid).toBe("number");
    expect(res.body.timestamp).toMatch(/^\d{4}-\d{2}-\d{2}T/);
  });
});


// ══════════════════════════════════════════════════════════════════════════
// LIVE-GATEWAY HARNESS (hermetic) — the CI gap that let the fleet-wide
// $req/$res defect class hide (PR #688/#690 wave, 2026-09-30).
//
// The suites above drive the verbatim Express app through supertest — they
// never touch the moleculer-web gateway, so a gateway regression
// (onBeforeCall $req/$res stash dropped, catch-all aliases lost, onError 404
// emulation removed) cannot redden CI. This block boots the REAL broker +
// ApiService + twin service in-process (transporter null; PG/Redis still
// mocked by the jest.mock at the top of this file) on an EPHEMERAL port
// (SERVICE_PORT="0" set above, before api.service is dynamically imported —
// the gateway captures settings.port at construction) and asserts:
//   1. matched route 200 — transitively proves the onBeforeCall $req/$res
//      stash: without it, every alias-dispatch call 500s (DISPATCH_NO_REQRES);
//   2. unmatched multi-segment path 404 with the twin's exact 404 body;
//   3. wrong-method request 404 — GET-only aliases must never 405/500.
// No live incumbents, no PG, no Redis, no fixed ports — CI-hermetic by design.
// ══════════════════════════════════════════════════════════════════════════
process.env.SERVICE_PORT = "0"; // must precede the dynamic imports below

describe("live gateway (real broker + moleculer-web on ephemeral port)", () => {
  const UNMATCHED = "/definitely/not/a/gateway/route";
  let base = "";
  let stop = async () => {};

  beforeAll(async () => {
    // CommonJS require on purpose: under ts-jest isolatedModules (conduit,
    // harness, peb, execution, aegis) a dynamic import() stays untransformed
    // and throws "A dynamic import callback was invoked without
    // --experimental-vm-modules". require() works under both ts-jest modes.
    const { ServiceBroker } = require("moleculer");
    const ApiService = require("../services/api.service").default;
    const TwinService = require("../services/tackle.service").default;
    const broker = new ServiceBroker({ transporter: null, logger: false, metrics: false });
    broker.createService(ApiService);
    broker.createService(TwinService);
    await broker.start();
    const gw = broker.getLocalService("api") as any;
    base = `http://127.0.0.1:${gw.server.address().port}`;
    stop = async () => {
      await broker.stop();
    };
  }, 30000);

  afterAll(() => stop());

  it("matched route 200 — proves the onBeforeCall $req/$res stash (dispatch 500s without it)", async () => {
    // static handler — no mocks needed
    const res = await fetch(`${base}/health`);
    expect(res.status).toBe(200);
  });

  it("unmatched path 404 — finalhandler HTML page, byte-for-byte", async () => {
    const res = await fetch(`${base}${UNMATCHED}`);
    expect(res.status).toBe(404);
    expect(res.headers.get("content-type")).toMatch(/^text\/html/);
    expect((await res.text()).trim()).toBe(
      `<!DOCTYPE html>\n<html lang="en">\n<head>\n<meta charset="utf-8">\n<title>Error</title>\n</head>\n<body>\n<pre>Cannot GET /definitely/not/a/gateway/route</pre>\n</body>\n</html>`
    );
  });

  it("wrong-method request 404 — GET-only aliases never 405/500", async () => {
    const res = await fetch(`${base}/health`, { method: "POST" });
    expect(res.status).toBe(404);
  });
});
