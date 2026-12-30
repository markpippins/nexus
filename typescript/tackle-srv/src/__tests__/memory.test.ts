import { describe, it, expect, vi, beforeEach } from "vitest";
import type { Pool } from "pg";

const store = new Map<string, string>();
const mockRedis = {
  get: vi.fn(async (key: string) => store.get(key) ?? null),
  set: vi.fn(async (key: string, val: string) => {
    store.set(key, val);
    return "OK";
  }),
  quit: vi.fn(async () => "OK"),
  on: vi.fn(),
};

vi.mock("ioredis", () => ({
  default: vi.fn(function MockRedis() {
    return mockRedis;
  }),
}));

const mockDb = {
  query: vi.fn(),
};
let dbInitialized = true;

vi.mock("../db", () => ({
  getDb: vi.fn(() => {
    if (!dbInitialized) throw new Error("DB not initialized. Call initDb() first.");
    return mockDb;
  }),
}));

import {
  initRedis,
  getProceduresForRole,
  getProcedureBySlug,
  getLastUpdated,
  hasRoleMemoryChangedSince,
} from "../memory";

describe("memory.ts PG read-through & Redis re-warm", () => {
  beforeEach(() => {
    store.clear();
    vi.clearAllMocks();
    dbInitialized = true;
    mockRedis.get.mockImplementation(async (key: string) => store.get(key) ?? null);
    mockRedis.set.mockImplementation(async (key: string, val: string) => {
      store.set(key, val);
      return "OK";
    });
    initRedis();
  });

  it("returns cached procedure index from Redis without querying PG", async () => {
    const cached = [{ slug: "pr-protocol", summary: "PR rules", tags: ["r8"] }];
    store.set("mem:idx:engineer", JSON.stringify(cached));

    const result = await getProceduresForRole("engineer");

    expect(result).toEqual(cached);
    expect(mockDb.query).not.toHaveBeenCalled();
  });

  it("falls back to PG on Redis miss (post D-009 R4 invalidation) and re-warms Redis", async () => {
    mockDb.query.mockResolvedValueOnce({
      rows: [
        { slug: "pr-protocol", summary: "PR rules", tags: ["r8", "git"] },
        { slug: "worktree-discipline", summary: "Sibling worktrees", tags: null },
      ],
    });

    const first = await getProceduresForRole("engineer");

    expect(first).toEqual([
      { slug: "pr-protocol", summary: "PR rules", tags: ["r8", "git"] },
      { slug: "worktree-discipline", summary: "Sibling worktrees", tags: [] },
    ]);
    expect(mockDb.query).toHaveBeenCalledTimes(1);
    expect(mockDb.query.mock.calls[0][1]).toEqual(["engineer"]);
    expect(mockRedis.set).toHaveBeenCalledWith(
      "mem:idx:engineer",
      JSON.stringify(first)
    );

    // Subsequent call hits the re-warmed Redis cache without touching PG again
    const second = await getProceduresForRole("engineer");
    expect(second).toEqual(first);
    expect(mockDb.query).toHaveBeenCalledTimes(1);
  });

  it("returns empty array without negative-caching when PG has no cards for role", async () => {
    mockDb.query.mockResolvedValueOnce({ rows: [] });

    const result = await getProceduresForRole("nobody");

    expect(result).toEqual([]);
    expect(mockRedis.set).not.toHaveBeenCalled();
    expect(store.has("mem:idx:nobody")).toBe(false);
  });

  it("returns empty array gracefully on Redis miss when DB is not initialized", async () => {
    dbInitialized = false;

    const result = await getProceduresForRole("engineer");

    expect(result).toEqual([]);
    expect(mockDb.query).not.toHaveBeenCalled();
  });

  it("falls back to PG when Redis read throws and ignores Redis re-warm failures", async () => {
    mockRedis.get.mockRejectedValueOnce(new Error("ECONNRESET"));
    mockRedis.set.mockRejectedValueOnce(new Error("READONLY"));
    mockDb.query.mockResolvedValueOnce({
      rows: [{ slug: "role-lease", summary: "Lease rules", tags: ["r13"] }],
    });

    const result = await getProceduresForRole("architect");

    expect(result).toEqual([
      { slug: "role-lease", summary: "Lease rules", tags: ["r13"] },
    ]);
  });

  it("reads procedure card by slug from Redis on hit", async () => {
    const card = {
      slug: "pr-protocol",
      title: "PR Protocol",
      summary: "PR rules",
      body_md: "# PR",
      tags: ["r8"],
      triggers: ["pr"],
      mcp_tools: [],
      roles: ["engineer"],
      updated_at: "2026-12-30T00:00:00.000Z",
    };
    store.set("mem:proc:pr-protocol", JSON.stringify(card));

    const result = await getProcedureBySlug("pr-protocol");

    expect(result).toEqual(card);
    expect(mockDb.query).not.toHaveBeenCalled();
  });

  it("falls back to PG for procedure card on Redis miss and re-warms Redis", async () => {
    mockDb.query.mockResolvedValueOnce({
      rows: [
        {
          slug: "pr-protocol",
          title: "PR Protocol",
          summary: "PR rules",
          body_md: "# PR",
          tags: ["r8"],
          triggers: ["pr"],
          mcp_tools: ["nebula_create_agent_record"],
          roles: ["architect", "engineer"],
          updated_at: new Date("2026-12-30T01:02:03.000Z"),
        },
      ],
    });

    const first = await getProcedureBySlug("pr-protocol");

    expect(first).toEqual({
      slug: "pr-protocol",
      title: "PR Protocol",
      summary: "PR rules",
      body_md: "# PR",
      tags: ["r8"],
      triggers: ["pr"],
      mcp_tools: ["nebula_create_agent_record"],
      roles: ["architect", "engineer"],
      updated_at: "2026-12-30T01:02:03.000Z",
    });
    expect(mockRedis.set).toHaveBeenCalledWith(
      "mem:proc:pr-protocol",
      JSON.stringify(first)
    );

    const second = await getProcedureBySlug("pr-protocol");
    expect(second).toEqual(first);
    expect(mockDb.query).toHaveBeenCalledTimes(1);
  });

  it("returns null without negative-caching when procedure slug does not exist in PG", async () => {
    mockDb.query.mockResolvedValueOnce({ rows: [] });

    const result = await getProcedureBySlug("does-not-exist");

    expect(result).toBeNull();
    expect(mockRedis.set).not.toHaveBeenCalled();
  });

  it("falls back to PG when Redis read fails in getProcedureBySlug and accepts explicit pool override", async () => {
    mockRedis.get.mockRejectedValueOnce(new Error("Connection is closed"));
    const customPool = {
      query: vi.fn().mockResolvedValueOnce({
        rows: [
          {
            slug: "custom-card",
            title: "Custom",
            summary: "Sum",
            body_md: "Body",
            tags: null,
            triggers: null,
            mcp_tools: null,
            roles: null,
            updated_at: "2026-12-30T05:00:00Z",
          },
        ],
      }),
    } as unknown as Pool;

    const card = await getProcedureBySlug("custom-card", customPool);
    expect(card).toEqual({
      slug: "custom-card",
      title: "Custom",
      summary: "Sum",
      body_md: "Body",
      tags: [],
      triggers: [],
      mcp_tools: [],
      roles: [],
      updated_at: "2026-12-30T05:00:00Z",
    });
    expect(mockDb.query).not.toHaveBeenCalled();
  });

  it("reads last_updated and checks hasRoleMemoryChangedSince", async () => {
    store.set("mem:meta:last_updated", "2026-12-30T05:00:00Z");
    expect(await getLastUpdated()).toBe("2026-12-30T05:00:00Z");

    const pool = {
      query: vi.fn().mockResolvedValueOnce({ rowCount: 1, rows: [{ "?column?": 1 }] }),
    } as unknown as Pool;
    expect(
      await hasRoleMemoryChangedSince(pool, "engineer", "2026-12-29T00:00:00Z")
    ).toBe(true);
  });
});
