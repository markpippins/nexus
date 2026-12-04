import { describe, it, expect, beforeAll, beforeEach, vi } from "vitest";

// Hermetic pg: the suite asserts the masking db.ts performs, so the query
// layer is stubbed and the real mapping code runs. No database is touched.
const pg = vi.hoisted(() => {
  const state = {
    providers: [] as Array<Record<string, any>>,
    stored: [] as Array<{ id: string; api_key: string | null }>,
    calls: [] as Array<{ text: string; values: any[] }>,
  };
  const query = vi.fn(async (text: string, values: any[] = []) => {
    state.calls.push({ text, values });
    if (/COALESCE\(MAX\(version\)/.test(text)) {
      // Pretend every migration is already applied — this suite is about
      // masking, not schema.
      return { rows: [{ current_version: 99999 }], rowCount: 1 };
    }
    if (/^SELECT id, api_key FROM providers/.test(text.trim())) {
      return { rows: state.stored, rowCount: state.stored.length };
    }
    if (/FROM providers/.test(text)) {
      if (/WHERE id/.test(text)) {
        const hit = state.providers.filter((p) => p.id === values[0]);
        return { rows: hit, rowCount: hit.length };
      }
      return { rows: state.providers, rowCount: state.providers.length };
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
  Pool: pg.Pool,
  types: { setTypeParser: () => {}, builtins: { TIMESTAMPTZ: 1184, TIMESTAMP: 1114 } },
}));

import express from "express";
import request from "supertest";
import {
  initDb,
  getAIProviders,
  getAIProvider,
  upsertAIProvider,
  importAIConfig,
  MASKED_API_KEY,
} from "../db";
import { createProvidersRouter } from "../routes/providers";

const LIVE_KEY = "nvapi-live-secret-0123456789abcdef";

const app = express();
app.use(express.json());
app.use(createProvidersRouter());

function row(overrides: Record<string, any> = {}) {
  return {
    id: "prov-nvidia",
    name: "Nvidia",
    type: "openai",
    endpoint_url: null,
    api_key: LIVE_KEY,
    config_json: "{}",
    created_at: "2026-01-01T00:00:00Z",
    updated_at: "2026-01-01T00:00:00Z",
    ...overrides,
  };
}

beforeAll(async () => {
  await initDb();
});

beforeEach(() => {
  pg.state.calls.length = 0;
  pg.state.stored = [];
  pg.state.providers = [row(), row({ id: "prov-ollama", name: "Ollama", type: "ollama", api_key: null })];
});

describe("masked provider reads (db mapping)", () => {
  it("masks every stored key in the provider list", async () => {
    const providers = await getAIProviders();

    expect(providers).toHaveLength(2);
    expect(providers[0].api_key).toBe(MASKED_API_KEY);
    // A provider with no key stays keyless rather than gaining a mask.
    expect(providers[1].api_key).toBeNull();
  });

  it("masks a single provider read", async () => {
    const provider = await getAIProvider("prov-nvidia");

    expect(provider?.api_key).toBe(MASKED_API_KEY);
    expect(provider?.api_key).not.toBe(LIVE_KEY);
  });

  it("still returns undefined for an unknown provider id", async () => {
    expect(await getAIProvider("missing")).toBeUndefined();
  });
});

describe("masked provider routes", () => {
  it("GET /config/ai/providers returns rows with masked keys only", async () => {
    const res = await request(app).get("/config/ai/providers");

    expect(res.status).toBe(200);
    expect(res.body).toHaveLength(2);
    expect(res.body[0].api_key).toBe(MASKED_API_KEY);
    expect(res.text).not.toContain(LIVE_KEY);
  });

  it("GET /config/ai/provider/:id returns the mask, never the key", async () => {
    const res = await request(app).get("/config/ai/provider/prov-nvidia");

    expect(res.status).toBe(200);
    expect(res.body.api_key).toBe(MASKED_API_KEY);
    expect(res.text).not.toContain(LIVE_KEY);
  });

  it("GET /config/ai/provider/:id 404s for an unknown id", async () => {
    const res = await request(app).get("/config/ai/provider/missing");

    expect(res.status).toBe(404);
    expect(res.body.error).toBe("Provider not found");
  });
});

describe("writes cannot persist or resurrect the mask", () => {
  it("treats a round-tripped mask as 'leave the stored key alone'", async () => {
    await upsertAIProvider({
      id: "prov-nvidia",
      name: "Nvidia",
      type: "openai",
      api_key: MASKED_API_KEY,
    });

    const insert = pg.state.calls.filter((c) => /INSERT INTO providers/.test(c.text)).pop();
    expect(insert).toBeDefined();
    expect(insert!.text).toContain("CASE WHEN");
    // values: id, name, type, endpoint_url, api_key, config_json, created_at, updated_at, masked
    expect(insert!.values[4]).toBeNull();
    expect(insert!.values[insert!.values.length - 1]).toBe(true);
  });

  it("still writes a genuinely new key", async () => {
    await upsertAIProvider({
      id: "prov-nvidia",
      name: "Nvidia",
      type: "openai",
      api_key: "sk-new-key-000000000000",
    });

    const insert = pg.state.calls.filter((c) => /INSERT INTO providers/.test(c.text)).pop();
    expect(insert!.values[4]).toBe("sk-new-key-000000000000");
    expect(insert!.values[insert!.values.length - 1]).toBe(false);
  });

  it("reinstates stored keys when an export (masked) is re-imported", async () => {
    pg.state.stored = [{ id: "prov-nvidia", api_key: LIVE_KEY }];

    await importAIConfig({
      providers: [row({ api_key: MASKED_API_KEY })],
      harnesses: [],
      models: [],
      roles: [],
      bundles: [],
    } as any);

    const insert = pg.state.calls.filter((c) => /INSERT INTO providers/.test(c.text)).pop();
    expect(insert).toBeDefined();
    expect(insert!.values).toContain(LIVE_KEY);
    expect(insert!.values).not.toContain(MASKED_API_KEY);
  });
});
