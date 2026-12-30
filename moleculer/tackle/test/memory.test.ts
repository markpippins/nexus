import type { Pool } from "pg";

const store = new Map<string, string>();
const mockRedis = {
  get: jest.fn(async (key: string) => store.get(key) ?? null),
  set: jest.fn(async (key: string, val: string) => {
    store.set(key, val);
    return "OK";
  }),
  quit: jest.fn(async () => "OK"),
  on: jest.fn(),
};

jest.mock("ioredis", () => ({
  __esModule: true,
  default: jest.fn(() => mockRedis),
}));

const mockDb = {
  query: jest.fn(),
};
let dbInitialized = true;

jest.mock("../services/db", () => ({
  getDb: jest.fn(() => {
    if (!dbInitialized) throw new Error("DB not initialized. Call initDb() first.");
    return mockDb;
  }),
}));

import {
  initRedis,
  getProceduresForRole,
  getProcedureBySlug,
} from "../services/memory";

describe("moleculer/tackle memory.ts PG read-through & Redis re-warm", () => {
  beforeEach(() => {
    store.clear();
    jest.clearAllMocks();
    dbInitialized = true;
    mockRedis.get.mockImplementation(async (key: string) => store.get(key) ?? null);
    mockRedis.set.mockImplementation(async (key: string, val: string) => {
      store.set(key, val);
      return "OK";
    });
    initRedis();
  });

  test("re-hydrates mem:idx:<role> from PG on cache miss and re-warms Redis", async () => {
    mockDb.query.mockResolvedValueOnce({
      rows: [{ slug: "pr-protocol", summary: "PR rules", tags: ["r8"] }],
    });

    const first = await getProceduresForRole("engineer");
    expect(first).toEqual([{ slug: "pr-protocol", summary: "PR rules", tags: ["r8"] }]);
    expect(mockRedis.set).toHaveBeenCalledWith("mem:idx:engineer", JSON.stringify(first));

    const second = await getProceduresForRole("engineer");
    expect(second).toEqual(first);
    expect(mockDb.query).toHaveBeenCalledTimes(1);
  });

  test("re-hydrates mem:proc:<slug> from PG on cache miss and re-warms Redis", async () => {
    mockDb.query.mockResolvedValueOnce({
      rows: [
        {
          slug: "pr-protocol",
          title: "PR Protocol",
          summary: "PR rules",
          body_md: "# PR",
          tags: ["r8"],
          triggers: ["pr"],
          mcp_tools: [],
          roles: ["engineer"],
          updated_at: "2026-12-30T05:00:00Z",
        },
      ],
    });

    const card = await getProcedureBySlug("pr-protocol");
    expect(card?.slug).toBe("pr-protocol");
    expect(card?.roles).toEqual(["engineer"]);
    expect(mockRedis.set).toHaveBeenCalledWith("mem:proc:pr-protocol", JSON.stringify(card));
  });

  test("returns [] / null without negative caching when role or slug is absent", async () => {
    mockDb.query
      .mockResolvedValueOnce({ rows: [] })
      .mockResolvedValueOnce({ rows: [] });

    expect(await getProceduresForRole("nobody")).toEqual([]);
    expect(await getProcedureBySlug("nope")).toBeNull();
    expect(mockRedis.set).not.toHaveBeenCalled();
  });

  test("returns [] gracefully when DB is not initialized", async () => {
    dbInitialized = false;
    expect(await getProceduresForRole("engineer")).toEqual([]);
    expect(await getProcedureBySlug("pr-protocol")).toBeNull();
  });

  test("accepts explicit pool override on Redis failure", async () => {
    mockRedis.get.mockRejectedValueOnce(new Error("ECONNRESET"));
    const pool = {
      query: jest.fn().mockResolvedValueOnce({
        rows: [{ slug: "role-lease", summary: "Lease rules", tags: ["r13"] }],
      }),
    } as unknown as Pool;

    expect(await getProceduresForRole("architect", pool)).toEqual([
      { slug: "role-lease", summary: "Lease rules", tags: ["r13"] },
    ]);
  });
});
