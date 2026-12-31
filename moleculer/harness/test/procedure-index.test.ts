import { loadProcedureIndex, type ProcedureIndexDeps } from "../services/procedure-index";

function deps(overrides: Partial<ProcedureIndexDeps> = {}) {
  const store = new Map<string, string>();
  const base: ProcedureIndexDeps = {
    redisGet: jest.fn(async (key: string) => store.get(key) ?? null),
    redisSet: jest.fn(async (key: string, value: string) => {
      store.set(key, value);
      return "OK";
    }),
    pgQuery: jest.fn(async () => ({ rows: [] as any[] })),
    warn: jest.fn(),
  };
  return { d: { ...base, ...overrides }, store };
}

describe("moleculer/harness procedure-index (plan 8261684)", () => {
  test("cache miss reads through to PG and re-warms Redis", async () => {
    const { d, store } = deps({
      pgQuery: jest.fn(async () => ({ rows: [{ slug: "pr-protocol", summary: "PR rules", tags: ["r8"] }] })),
    });
    const out = await loadProcedureIndex("engineer", d);
    expect(out).toEqual([{ slug: "pr-protocol", summary: "PR rules", tags: ["r8"] }]);
    expect(store.get("mem:idx:engineer")).toBe(JSON.stringify(out));
  });

  test("cache hit skips PG", async () => {
    const { d, store } = deps();
    store.set("mem:idx:planner", JSON.stringify([{ slug: "a", summary: "b", tags: [] }]));
    await loadProcedureIndex("planner", d);
    expect(d.pgQuery).not.toHaveBeenCalled();
  });

  test("empty PG result is not negative-cached", async () => {
    const { d } = deps();
    expect(await loadProcedureIndex("nobody", d)).toEqual([]);
    expect(d.redisSet).not.toHaveBeenCalled();
  });

  test("Redis and PG failures degrade to [] without throwing", async () => {
    const { d } = deps({
      redisGet: jest.fn(async () => {
        throw new Error("ECONNRESET");
      }),
      pgQuery: jest.fn(async () => {
        throw new Error("PG down");
      }),
    });
    expect(await loadProcedureIndex("architect", d)).toEqual([]);
    expect(d.warn).toHaveBeenCalledTimes(2);
  });
});
