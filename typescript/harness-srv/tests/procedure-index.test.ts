/**
 * Unit test: procedure-index.ts — Redis-first procedure card index with PG
 * read-through and best-effort Redis re-warm (plan 8261684, Slice A).
 *
 * Usage: npx tsx tests/procedure-index.test.ts
 */

import { readFileSync } from "fs";
import path from "path";
import {
  loadProcedureIndex,
  PROCEDURE_INDEX_KEY,
  PROCEDURE_INDEX_SQL,
  type ProcedureIndexDeps,
} from "../src/procedure-index";

let passed = 0;
let failed = 0;

function assert(cond: boolean, label: string): void {
  if (cond) {
    passed++;
    console.log(`  ✓ ${label}`);
  } else {
    failed++;
    console.error(`  ✗ ${label}`);
  }
}

interface Harness {
  deps: ProcedureIndexDeps;
  store: Map<string, string>;
  pgCalls: Array<{ sql: string; params: unknown[] }>;
  sets: Array<[string, string]>;
  warnings: string[];
}

function makeHarness(opts: {
  cached?: Record<string, string>;
  pgRows?: any[];
  redisGetThrows?: boolean;
  redisSetThrows?: boolean;
  pgThrows?: boolean;
} = {}): Harness {
  const store = new Map<string, string>(Object.entries(opts.cached ?? {}));
  const pgCalls: Harness["pgCalls"] = [];
  const sets: Harness["sets"] = [];
  const warnings: string[] = [];
  const deps: ProcedureIndexDeps = {
    async redisGet(key) {
      if (opts.redisGetThrows) throw new Error("ECONNRESET");
      return store.get(key) ?? null;
    },
    async redisSet(key, value) {
      if (opts.redisSetThrows) throw new Error("READONLY");
      sets.push([key, value]);
      store.set(key, value);
      return "OK";
    },
    async pgQuery(sql, params) {
      pgCalls.push({ sql, params });
      if (opts.pgThrows) throw new Error("PG down");
      return { rows: opts.pgRows ?? [] };
    },
    warn(message) {
      warnings.push(message);
    },
  };
  return { deps, store, pgCalls, sets, warnings };
}

async function main(): Promise<void> {
  console.log("procedure-index");

  {
    const cached = [{ slug: "pr-protocol", summary: "PR rules", tags: ["r8"] }];
    const h = makeHarness({ cached: { "mem:idx:engineer": JSON.stringify(cached) } });
    const out = await loadProcedureIndex("engineer", h.deps);
    assert(JSON.stringify(out) === JSON.stringify(cached), "cache hit returns cached index");
    assert(h.pgCalls.length === 0, "cache hit does not query PG");
  }

  {
    const h = makeHarness({
      pgRows: [
        { slug: "pr-protocol", summary: "PR rules", tags: ["r8"] },
        { slug: "worktrees", summary: "Sibling worktrees", tags: null },
      ],
    });
    const out = await loadProcedureIndex("engineer", h.deps);
    assert(out.length === 2, "cache miss reads through to PG");
    assert(out[1].tags.length === 0, "null tags normalise to []");
    assert(h.pgCalls[0].sql === PROCEDURE_INDEX_SQL, "uses the canonical index SQL");
    assert(JSON.stringify(h.pgCalls[0].params) === JSON.stringify(["engineer"]), "binds the role parameter");
    assert(h.sets.length === 1 && h.sets[0][0] === "mem:idx:engineer", "re-warms Redis after read-through");
    const again = await loadProcedureIndex("engineer", h.deps);
    assert(again.length === 2 && h.pgCalls.length === 1, "second call is served from the re-warmed cache");
  }

  {
    const h = makeHarness({ pgRows: [] });
    const out = await loadProcedureIndex("nobody", h.deps);
    assert(out.length === 0, "role with no cards returns []");
    assert(h.sets.length === 0, "empty result is never negative-cached");
  }

  {
    const h = makeHarness({ cached: { "mem:idx:engineer": "{not json" }, pgRows: [{ slug: "a", summary: "b", tags: [] }] });
    const out = await loadProcedureIndex("engineer", h.deps);
    assert(out.length === 1 && h.pgCalls.length === 1, "unparseable cache entry falls back to PG");
  }

  {
    const h = makeHarness({ cached: { "mem:idx:engineer": JSON.stringify({ not: "an array" }) }, pgRows: [] });
    await loadProcedureIndex("engineer", h.deps);
    assert(h.pgCalls.length === 1, "non-array cache entry falls back to PG");
  }

  {
    const h = makeHarness({ redisGetThrows: true, redisSetThrows: true, pgRows: [{ slug: "a", summary: "b", tags: ["t"] }] });
    const out = await loadProcedureIndex("architect", h.deps);
    assert(out.length === 1, "Redis get/set failures still return PG cards");
    assert(h.warnings.length === 2, "Redis get and re-warm failures are warned");
  }

  {
    const h = makeHarness({ pgThrows: true });
    const out = await loadProcedureIndex("architect", h.deps);
    assert(out.length === 0, "total outage degrades to [] without throwing");
    assert(h.warnings.length === 1, "PG failure is warned");
  }

  {
    const h = makeHarness({ pgRows: [] });
    h.deps.warn = undefined;
    h.deps.redisGet = async () => {
      throw new Error("boom");
    };
    const out = await loadProcedureIndex("x", h.deps);
    assert(out.length === 0, "missing warn callback is tolerated");
  }

  assert(PROCEDURE_INDEX_KEY("planner") === "mem:idx:planner", "key helper matches role-memory-srv scheme");

  {
    const here = path.resolve(__dirname, "..", "src", "procedure-index.ts");
    const twin = path.resolve(__dirname, "..", "..", "..", "moleculer", "harness", "services", "procedure-index.ts");
    assert(readFileSync(here, "utf8") === readFileSync(twin, "utf8"), "moleculer/harness twin is byte-identical");
  }

  console.log(`\n${passed} passed, ${failed} failed`);
  if (failed > 0) process.exit(1);
}

main().catch((err) => {
  console.error(err);
  process.exit(1);
});
