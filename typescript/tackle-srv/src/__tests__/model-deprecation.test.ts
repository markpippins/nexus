import { describe, it, expect, beforeAll, beforeEach, vi } from "vitest";
import express from "express";
import request from "supertest";

/**
 * Hermetic test suite for V245 model lifecycle & deprecation API/DB contract.
 * Exercises the real aiConfigRouter + real db.ts query/mapping logic against
 * an in-memory PG Pool mock (no live PostgreSQL required).
 */
const pgMock = vi.hoisted(() => {
  interface ModelRec {
    id: string;
    name: string;
    harness_id: string;
    provider_id: string | null;
    model_identifier: string;
    verified: boolean;
    lifecycle_status: "active" | "deprecated";
    deprecated_at: string | null;
    deprecated_reason: string | null;
    deprecated_source: string | null;
    replacement_model_id: string | null;
    model_type: string;
    catalog_source: string;
    metadata_json: Record<string, any>;
    created_at: string;
    updated_at: string;
  }

  interface BundleRec {
    id: string;
    name: string;
    role: string;
    model_id: string;
    provider_id: string | null;
    harness_id: string | null;
    priority: number;
    invocation_mode: string;
    is_active: number;
    metadata: string;
    created_at: string;
    updated_at: string;
  }

  const state = {
    models: [] as ModelRec[],
    bundles: [] as BundleRec[],
    providers: [
      { id: "prov-opencode", name: "OpenCode", type: "opencode", endpoint_url: null, api_key: "sk-test", config_json: "{}", created_at: "2026-01-01T00:00:00Z", updated_at: "2026-01-01T00:00:00Z" },
    ],
    harnesses: [
      { id: "harn-opencode", name: "OpenCode", invocation_semantics: '{"binary":"opencode"}', created_at: "2026-01-01T00:00:00Z", updated_at: "2026-01-01T00:00:00Z" },
    ],
    calls: [] as Array<{ text: string; values: any[] }>,
    deleteReferencedError: false,
  };

  const query = vi.fn(async (text: string, values: any[] = []) => {
    state.calls.push({ text, values });
    const sql = text.replace(/\s+/g, " ").trim();

    if (/^(BEGIN|COMMIT|ROLLBACK|SET search_path|SELECT pg_advisory)/i.test(sql)) {
      return { rows: [], rowCount: 0 };
    }
    if (/COALESCE\(MAX\(version\)/.test(sql)) {
      return { rows: [{ current_version: 99999 }], rowCount: 1 };
    }

    // SELECT * FROM models ...
    if (/^SELECT \* FROM models\b/i.test(sql)) {
      if (/WHERE id = \$1/i.test(sql)) {
        const hit = state.models.filter((m) => m.id === values[0]);
        return { rows: hit, rowCount: hit.length };
      }
      let rows = [...state.models];
      if (/lifecycle_status = 'active'/i.test(sql)) {
        rows = rows.filter((m) => m.lifecycle_status === "active");
      }
      // Parameterized filters in order they appear in SQL
      const paramOrder = [...sql.matchAll(/(lifecycle_status|model_type|provider_id|harness_id) = \$(\d+)/gi)];
      for (const match of paramOrder) {
        const col = match[1] as keyof ModelRec;
        const idx = Number(match[2]) - 1;
        rows = rows.filter((m) => m[col] === values[idx]);
      }
      rows.sort((a, b) => a.name.localeCompare(b.name));
      return { rows, rowCount: rows.length };
    }

    // SELECT id FROM models WHERE id = $1
    if (/^SELECT id FROM models WHERE id = \$1$/i.test(sql)) {
      const hit = state.models.filter((m) => m.id === values[0]);
      return { rows: hit.map((m) => ({ id: m.id })), rowCount: hit.length };
    }

    // SELECT lifecycle_status FROM models WHERE id = $1
    if (/^SELECT lifecycle_status FROM models WHERE id = \$1$/i.test(sql)) {
      const hit = state.models.filter((m) => m.id === values[0]);
      return { rows: hit.map((m) => ({ lifecycle_status: m.lifecycle_status })), rowCount: hit.length };
    }

    // SELECT id FROM models WHERE id = ANY($1) AND lifecycle_status = 'deprecated'
    if (/SELECT id FROM models WHERE id = ANY\(\$1\) AND lifecycle_status = 'deprecated'/i.test(sql)) {
      const ids: string[] = values[0] || [];
      const hit = state.models.filter((m) => ids.includes(m.id) && m.lifecycle_status === "deprecated");
      return { rows: hit.map((m) => ({ id: m.id })), rowCount: hit.length };
    }

    // SELECT id FROM models WHERE id = ANY($1) AND verified IS TRUE ...
    if (/SELECT id FROM models WHERE id = ANY\(\$1\) AND verified IS TRUE/i.test(sql)) {
      const ids: string[] = values[0] || [];
      const hit = state.models.filter(
        (m) => ids.includes(m.id) && m.verified && m.lifecycle_status !== "deprecated"
      );
      return { rows: hit.map((m) => ({ id: m.id })), rowCount: hit.length };
    }

    // SELECT verified, lifecycle_status FROM models WHERE id = $1
    if (/SELECT verified, lifecycle_status FROM models WHERE id = \$1/i.test(sql)) {
      const hit = state.models.filter((m) => m.id === values[0]);
      return {
        rows: hit.map((m) => ({ verified: m.verified, lifecycle_status: m.lifecycle_status })),
        rowCount: hit.length,
      };
    }

    // UPDATE models SET lifecycle_status = 'deprecated' ... RETURNING ...
    if (/^UPDATE models SET lifecycle_status = 'deprecated'/i.test(sql)) {
      const [id, now, source, hasReason, reason, hasReplacement, replacement] = values;
      const m = state.models.find((x) => x.id === id);
      if (!m) return { rows: [], rowCount: 0 };
      m.lifecycle_status = "deprecated";
      m.deprecated_at = m.deprecated_at ?? now;
      m.deprecated_source = source;
      if (hasReason) m.deprecated_reason = reason;
      if (hasReplacement) m.replacement_model_id = replacement;
      m.updated_at = now;
      return { rows: [m], rowCount: 1 };
    }

    // UPDATE models SET lifecycle_status = 'active' ... RETURNING id
    if (/^UPDATE models SET lifecycle_status = 'active'/i.test(sql)) {
      const [updatedAt, id] = values;
      const m = state.models.find((x) => x.id === id);
      if (!m) return { rows: [], rowCount: 0 };
      m.lifecycle_status = "active";
      m.deprecated_at = null;
      m.deprecated_reason = null;
      m.deprecated_source = null;
      m.updated_at = updatedAt;
      return { rows: [{ id: m.id }], rowCount: 1 };
    }

    // DELETE FROM models WHERE id = $1
    if (/^DELETE FROM models WHERE id = \$1$/i.test(sql)) {
      if (state.deleteReferencedError) {
        const err: any = new Error(
          'Cannot delete model: referenced by tackle.config_bundle'
        );
        err.code = "P0001";
        throw err;
      }
      const before = state.models.length;
      state.models = state.models.filter((m) => m.id !== values[0]);
      return { rows: [], rowCount: before - state.models.length };
    }

    // SELECT id FROM config_bundle WHERE model_id = $1 AND is_active = 1 AND invocation_mode <> 'INTERACTIVE'
    if (/SELECT id FROM config_bundle WHERE model_id = \$1 AND is_active = 1 AND invocation_mode <> 'INTERACTIVE'/i.test(sql)) {
      const hit = state.bundles.filter(
        (b) => b.model_id === values[0] && b.is_active === 1 && b.invocation_mode !== "INTERACTIVE"
      );
      return { rows: hit.map((b) => ({ id: b.id })), rowCount: hit.length };
    }

    // UPDATE config_bundle SET is_active = 0 ... WHERE model_id = $1 AND is_active = 1 AND invocation_mode <> 'INTERACTIVE'
    if (/UPDATE config_bundle SET is_active = 0, updated_at = \$2::timestamptz WHERE model_id = \$1 AND is_active = 1 AND invocation_mode <> 'INTERACTIVE'/i.test(sql)) {
      const [modelId, now] = values;
      let count = 0;
      for (const b of state.bundles) {
        if (b.model_id === modelId && b.is_active === 1 && b.invocation_mode !== "INTERACTIVE") {
          b.is_active = 0;
          b.updated_at = now;
          count++;
        }
      }
      return { rows: [], rowCount: count };
    }

    // rearmBundlesForModel: UPDATE config_bundle cb SET is_active = 1 ... FROM models m ...
    if (/UPDATE config_bundle cb SET is_active = 1/i.test(sql)) {
      const [now, modelId] = values;
      const m = state.models.find((x) => x.id === modelId);
      if (!m || m.lifecycle_status === "deprecated") return { rows: [], rowCount: 0 };
      let count = 0;
      for (const b of state.bundles) {
        if (b.model_id === modelId && b.is_active === 0) {
          b.is_active = 1;
          b.updated_at = now;
          count++;
        }
      }
      return { rows: [], rowCount: count };
    }

    // deactivateBundlesForDeprecatedModels query
    if (/SELECT cb\.id, cb\.role, cb\.model_id FROM config_bundle cb JOIN models m ON m\.id = cb\.model_id WHERE cb\.is_active = 1 AND cb\.invocation_mode <> 'INTERACTIVE' AND m\.lifecycle_status = 'deprecated'/i.test(sql)) {
      const hit = state.bundles.filter((b) => {
        const m = state.models.find((x) => x.id === b.model_id);
        return b.is_active === 1 && b.invocation_mode !== "INTERACTIVE" && m?.lifecycle_status === "deprecated";
      });
      return { rows: hit.map((b) => ({ id: b.id, role: b.role, model_id: b.model_id })), rowCount: hit.length };
    }

    // UPDATE config_bundle SET is_active = 0, updated_at = $1 WHERE id = $2 AND is_active = 1
    if (/UPDATE config_bundle SET is_active = 0, updated_at = \$1 WHERE id = \$2 AND is_active = 1/i.test(sql)) {
      const [now, id] = values;
      const b = state.bundles.find((x) => x.id === id && x.is_active === 1);
      if (!b) return { rows: [], rowCount: 0 };
      b.is_active = 0;
      b.updated_at = now;
      return { rows: [], rowCount: 1 };
    }

    // SELECT * FROM config_bundle WHERE id = $1
    if (/^SELECT \* FROM config_bundle WHERE id = \$1$/i.test(sql)) {
      const hit = state.bundles.filter((b) => b.id === values[0]);
      return { rows: hit, rowCount: hit.length };
    }

    // SELECT * FROM config_bundle ORDER BY role, priority ASC
    if (/^SELECT \* FROM config_bundle ORDER BY/i.test(sql)) {
      return { rows: state.bundles, rowCount: state.bundles.length };
    }

    // SELECT * FROM providers
    if (/^SELECT \* FROM providers/i.test(sql)) {
      return { rows: state.providers, rowCount: state.providers.length };
    }

    // SELECT * FROM harnesses
    if (/^SELECT \* FROM harnesses/i.test(sql)) {
      return { rows: state.harnesses, rowCount: state.harnesses.length };
    }

    // getResolvedRoleConfig primary + fallbacks
    if (/COALESCE\(m\.lifecycle_status, 'active'\) AS model_status/i.test(sql)) {
      const role = values[0];
      const activeBundles = state.bundles
        .filter((b) => b.role === role && b.is_active === 1)
        .sort((a, b) => a.priority - b.priority);
      const joined = activeBundles
        .map((b) => {
          const m = state.models.find((x) => x.id === b.model_id);
          if (!m) return null;
          const p = state.providers.find((x) => x.id === (b.provider_id || m.provider_id));
          const h = state.harnesses.find((x) => x.id === (b.harness_id || m.harness_id));
          return {
            bundle_id: b.id,
            role: b.role,
            priority: b.priority,
            model_identifier: m.model_identifier,
            model_status: m.lifecycle_status,
            provider_id: p?.id ?? "",
            provider_name: p?.name ?? "",
            provider_type: p?.type ?? "",
            api_key: p?.api_key ?? null,
            endpoint_url: p?.endpoint_url ?? null,
            harness_id: h?.id ?? "",
            harness_name: h?.name ?? "",
            invocation_semantics: h?.invocation_semantics ?? "{}",
            invocation_mode: b.invocation_mode,
            command: null,
            timeout_ms: null,
          };
        })
        .filter(Boolean);
      const limited = /LIMIT 1$/i.test(sql) ? joined.slice(0, 1) : joined;
      return { rows: limited, rowCount: limited.length };
    }

    return { rows: [], rowCount: 0 };
  });

  const client = { query, release: () => {} };
  class Pool {
    query = query;
    connect = async () => client;
  }

  return { state, query, Pool };
});

vi.mock("pg", () => ({
  Pool: pgMock.Pool,
  types: { setTypeParser: () => {}, builtins: { TIMESTAMPTZ: 1184, TIMESTAMP: 1114 } },
}));

import { initDb, rearmBundlesForModel } from "../db";
import { aiConfigRouter } from "../routes/ai-config";

const app = express();
app.use(express.json());
app.use("/config/ai", aiConfigRouter);

function makeModel(over: Partial<any> = {}) {
  return {
    id: "mod-active",
    name: "Active Chat",
    harness_id: "harn-opencode",
    provider_id: "prov-opencode",
    model_identifier: "nemotron-3.5-lightning-free",
    verified: true,
    lifecycle_status: "active" as const,
    deprecated_at: null,
    deprecated_reason: null,
    deprecated_source: null,
    replacement_model_id: null,
    model_type: "chat",
    catalog_source: "models.dev",
    metadata_json: {},
    created_at: "2026-01-01T00:00:00Z",
    updated_at: "2026-01-01T00:00:00Z",
    ...over,
  };
}

function makeBundle(over: Partial<any> = {}) {
  return {
    id: "cb-engineer-mod-active",
    name: "Engineer Active",
    role: "engineer",
    model_id: "mod-active",
    provider_id: "prov-opencode",
    harness_id: "harn-opencode",
    priority: 0,
    invocation_mode: "CLI",
    is_active: 1,
    metadata: "{}",
    created_at: "2026-01-01T00:00:00Z",
    updated_at: "2026-01-01T00:00:00Z",
    ...over,
  };
}

beforeAll(async () => {
  await initDb();
});

beforeEach(() => {
  pgMock.state.calls.length = 0;
  pgMock.state.deleteReferencedError = false;
  pgMock.state.models = [
    makeModel(),
    makeModel({
      id: "mod-deprecated",
      name: "Old Flash",
      model_identifier: "glm-5.3-flash-free",
      lifecycle_status: "deprecated",
      deprecated_at: "2026-12-20T00:00:00Z",
      deprecated_reason: "Removed from catalog",
      deprecated_source: "catalog_sync",
      replacement_model_id: "mod-active",
    }),
    makeModel({
      id: "mod-embed",
      name: "Embedder",
      model_identifier: "text-embedding-3-small",
      model_type: "embedding",
      provider_id: "prov-openai",
    }),
  ];
  pgMock.state.bundles = [
    makeBundle(),
    makeBundle({
      id: "cb-engineer-mod-deprecated",
      name: "Engineer Old",
      model_id: "mod-deprecated",
      priority: 1,
      invocation_mode: "CLI",
      is_active: 1,
    }),
    makeBundle({
      id: "cb-leased-interactive",
      name: "Leased Interactive",
      role: "leased-builder",
      model_id: "mod-deprecated",
      priority: 0,
      invocation_mode: "INTERACTIVE",
      is_active: 1,
    }),
  ];
});

describe("GET /config/ai/models filtering & derived fields", () => {
  it("defaults to active models only (include_deprecated=false)", async () => {
    const res = await request(app).get("/config/ai/models");
    expect(res.status).toBe(200);
    expect(res.body.map((m: any) => m.id)).toEqual(["mod-active", "mod-embed"]);
    expect(res.body.every((m: any) => m.deprecated === false && m.lifecycle_status === "active")).toBe(true);
  });

  it("includes deprecated models when include_deprecated=true", async () => {
    const res = await request(app).get("/config/ai/models?include_deprecated=true");
    expect(res.status).toBe(200);
    expect(res.body).toHaveLength(3);
    const dep = res.body.find((m: any) => m.id === "mod-deprecated");
    expect(dep).toMatchObject({
      lifecycle_status: "deprecated",
      deprecated: true,
      deprecated_reason: "Removed from catalog",
      deprecated_source: "catalog_sync",
      replacement_model_id: "mod-active",
    });
  });

  it("supports lifecycle_status, model_type, and provider_id filters", async () => {
    const depOnly = await request(app).get("/config/ai/models?lifecycle_status=deprecated");
    expect(depOnly.status).toBe(200);
    expect(depOnly.body.map((m: any) => m.id)).toEqual(["mod-deprecated"]);

    const embedOnly = await request(app).get("/config/ai/models?model_type=embedding&provider_id=prov-openai");
    expect(embedOnly.status).toBe(200);
    expect(embedOnly.body.map((m: any) => m.id)).toEqual(["mod-embed"]);

    const bad = await request(app).get("/config/ai/models?lifecycle_status=bogus");
    expect(bad.status).toBe(400);
  });

  it("GET /config/ai/model/:id and GET /config/ai always return deprecated models", async () => {
    const single = await request(app).get("/config/ai/model/mod-deprecated");
    expect(single.status).toBe(200);
    expect(single.body.deprecated).toBe(true);

    const snap = await request(app).get("/config/ai");
    expect(snap.status).toBe(200);
    expect(snap.body.models.some((m: any) => m.id === "mod-deprecated")).toBe(true);
  });
});

describe("POST /config/ai/model/:id/deprecate & undeprecate & purge-deprecated", () => {
  it("deprecates an active model and cascades non-INTERACTIVE bundles", async () => {
    const res = await request(app)
      .post("/config/ai/model/mod-active/deprecate")
      .send({ reason: "End of life", source: "manual", replacement_model_id: "mod-embed" });

    expect(res.status).toBe(200);
    expect(res.body).toMatchObject({
      id: "mod-active",
      lifecycle_status: "deprecated",
      deprecated: true,
      deprecated_reason: "End of life",
      deprecated_source: "manual",
      replacement_model_id: "mod-embed",
      deactivated_bundles: 1,
    });
    expect(res.body.deprecated_at).toBeTruthy();
    expect(pgMock.state.bundles.find((b) => b.id === "cb-engineer-mod-active")?.is_active).toBe(0);
  });

  it("rejects self-replacement and unknown models on deprecate", async () => {
    const selfRef = await request(app)
      .post("/config/ai/model/mod-active/deprecate")
      .send({ replacement_model_id: "mod-active" });
    expect(selfRef.status).toBe(400);

    const missing = await request(app)
      .post("/config/ai/model/mod-missing/deprecate")
      .send({});
    expect(missing.status).toBe(404);
  });

  it("undeprecates a model without auto-rearming inactive bundles", async () => {
    pgMock.state.bundles[1].is_active = 0;
    const res = await request(app).post("/config/ai/model/mod-deprecated/undeprecate");
    expect(res.status).toBe(200);
    expect(res.body).toEqual({
      id: "mod-deprecated",
      lifecycle_status: "active",
      deprecated: false,
    });
    // Bundle stays inactive (not auto-rearmed)
    expect(pgMock.state.bundles[1].is_active).toBe(0);
  });

  it("purges active non-INTERACTIVE bundles pointing at deprecated models while sparing INTERACTIVE", async () => {
    const res = await request(app).post("/config/ai/models/purge-deprecated");
    expect(res.status).toBe(200);
    expect(res.body).toEqual({
      purged: 1,
      roles: [{ role: "engineer", bundleIds: ["cb-engineer-mod-deprecated"] }],
    });
    expect(pgMock.state.bundles.find((b) => b.id === "cb-engineer-mod-deprecated")?.is_active).toBe(0);
    expect(pgMock.state.bundles.find((b) => b.id === "cb-leased-interactive")?.is_active).toBe(1);
  });
});

describe("MODEL_DEPRECATED bundle rejection & rearm guard & DELETE 409", () => {
  it("rejects POST /config/ai/bundle with 400 MODEL_DEPRECATED for CLI bundle targeting deprecated model", async () => {
    const res = await request(app)
      .post("/config/ai/bundle")
      .send({
        name: "New CLI Bundle",
        role: "engineer",
        model_id: "mod-deprecated",
        invocation_mode: "CLI",
        is_active: 1,
      });
    expect(res.status).toBe(400);
    expect(res.body.code).toBe("MODEL_DEPRECATED");
  });

  it("allows POST /config/ai/bundle for INTERACTIVE bundle targeting deprecated model", async () => {
    const res = await request(app)
      .post("/config/ai/bundle")
      .send({
        name: "Interactive Bundle",
        role: "leased-builder",
        model_id: "mod-deprecated",
        invocation_mode: "INTERACTIVE",
        is_active: 1,
      });
    expect(res.status).toBe(200);
    expect(res.body.saved).toBe(true);
  });

  it("allows deactivating an existing non-INTERACTIVE bundle referencing a deprecated model", async () => {
    const res = await request(app)
      .post("/config/ai/bundle")
      .send({
        id: "cb-engineer-mod-deprecated",
        name: "Engineer Old",
        role: "engineer",
        model_id: "mod-deprecated",
        invocation_mode: "CLI",
        is_active: 0,
      });
    expect(res.status).toBe(200);
    expect(res.body.saved).toBe(true);
  });

  it("rejects POST /config/ai/bundles/:role with 400 MODEL_DEPRECATED", async () => {
    const res = await request(app)
      .post("/config/ai/bundles/engineer")
      .send({
        bundles: [
          { model_id: "mod-active", priority: 0, invocation_mode: "CLI" },
          { model_id: "mod-deprecated", priority: 1, invocation_mode: "CLI" },
        ],
      });
    expect(res.status).toBe(400);
    expect(res.body.code).toBe("MODEL_DEPRECATED");
    expect(res.body.model_ids).toContain("mod-deprecated");
  });

  it("rejects POST /config/ai/role with 400 MODEL_DEPRECATED", async () => {
    const res = await request(app)
      .post("/config/ai/role")
      .send({
        id: "cb-engineer-mod-deprecated",
        role: "engineer",
        provider_id: "prov-opencode",
        harness_id: "harn-opencode",
        model_id: "mod-deprecated",
      });
    expect(res.status).toBe(400);
    expect(res.body.code).toBe("MODEL_DEPRECATED");
  });

  it("rearmBundlesForModel never re-arms bundles for deprecated models", async () => {
    pgMock.state.bundles[1].is_active = 0;
    const rearmed = await rearmBundlesForModel("mod-deprecated");
    expect(rearmed).toBe(0);
    expect(pgMock.state.bundles[1].is_active).toBe(0);
  });

  it("DELETE /config/ai/model/:id returns 409 recommending deprecate when referenced", async () => {
    pgMock.state.deleteReferencedError = true;
    const res = await request(app).delete("/config/ai/model/mod-active");
    expect(res.status).toBe(409);
    expect(res.body.code).toBe("MODEL_REFERENCED");
    expect(res.body.error).toContain("/config/ai/model/mod-active/deprecate");
  });

  it("GET /config/ai/resolve/:role includes model_status on primary and fallbacks", async () => {
    const prev = process.env.TACKLE_RESOLVE_TOKEN;
    process.env.TACKLE_RESOLVE_TOKEN = "unit-secret";
    try {
      const res = await request(app)
        .get("/config/ai/resolve/engineer")
        .set("x-tackle-resolve-token", "unit-secret");
      expect(res.status).toBe(200);
      expect(res.body.model_status).toBe("active");
      expect(res.body.fallback_models).toHaveLength(1);
      expect(res.body.fallback_models[0].model_status).toBe("deprecated");
    } finally {
      if (prev === undefined) delete process.env.TACKLE_RESOLVE_TOKEN;
      else process.env.TACKLE_RESOLVE_TOKEN = prev;
    }
  });
});
