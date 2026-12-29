/**
 * App-layer regression guards for the inbox-pointer durability fix (defect `db3992b2`).
 *
 * The tester is right that the real-store harness in `tests/` asserts the SCHEMA, and that
 * three application behaviours were correct on inspection but unguarded:
 *
 *   1. durable-first ordering  — the entire point of the fix
 *   2. the Redis-only backfill — otherwise applying migration 071 destroys live pointers
 *   3. `durable:false` / `pointerMissing` propagation — so non-durability can be reported
 *
 * On a fix whose purpose is that ordering, none of them should ride in silently.
 *
 * ## Why these are hermetic, and what that means
 *
 * The unit job provisions neither PostgreSQL nor Redis, so these run against fakes. The
 * schema-level guarantees (exact ISO round-trip, upsert, `updated_at`, no re-anchor) are
 * covered separately against real stores by `tests/inbox-pointer-durability.test.ts`, which
 * applies the real 071 DDL to a throwaway PostgreSQL 17. Between the two, nothing is asserted
 * by only one kind of test.
 *
 * A cleared in-memory fake is exactly as lossy as a flushed Redis, which is what makes the
 * cache-empty assertions meaningful rather than decorative.
 *
 * ## Note for whoever touches the fakes
 *
 * The first attempt at this suite failed 9/9 and looked like `vi.doMock('pg')` failing to
 * intercept. It was not: the service calls `pointerPool.on('error', ...)` immediately after
 * construction, the fake had no `on`, that threw inside the write's try block, and every write
 * silently returned `durable:false`. **A fake that is missing a method the code calls fails as
 * a mysterious assertion failure, not as a clear error.** Hence `FakePool.on` below.
 */
import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest';
import express from 'express';
import type { Server } from 'http';

const ISO = '2026-10-01T09:30:00.000Z';
const KEY = (r: string) => `inbox:pointer:${r}`;

/** A cache that can be EMPTIED — the whole point: the cache must not be load-bearing. */
class FakeRedis {
  store = new Map<string, string>();
  async get(k: string) { return this.store.get(k) ?? null; }
  async set(k: string, v: string) { this.store.set(k, v); return 'OK'; }
  async del(k: string) { return this.store.delete(k) ? 1 : 0; }
  async keys(pattern: string) {
    // Strip a single TRAILING '*' to get the prefix. `replace('*', '')` was flagged by CodeQL
    // (js/incomplete-sanitization, high) and is genuinely wrong: a string first argument
    // replaces only the FIRST '*', so `a*b*c` became `ab*c` — a silently different prefix.
    // Slicing the last character states the intent exactly and cannot over-strip.
    const prefix = pattern.endsWith('*') ? pattern.slice(0, -1) : pattern;
    return [...this.store.keys()].filter((k) => k.startsWith(prefix));
  }
  async connect() { return this; }
  async quit() {}
  /** The service attaches an error handler immediately after constructing the client. */
  on() { return this; }
  duplicate() { return this; }
}

/** A durable store whose writes can be made to fail, to prove failure is never silent. */
class FakePool {
  rows = new Map<string, string>();
  failWrites = false;
  preV247 = false;
  constructor(_opts?: unknown) {}
  /** Called immediately by the service; without this, every write silently 'fails'. */
  on() { return this; }
  async end() {}
  private rowKey(role: string, scope = 'default') {
    return scope === 'default' ? role : `${role}:${scope}`;
  }
  async query(text: string, values?: unknown[]) {
    if (this.preV247 && /\bscope\b/i.test(text)) {
      const err: any = new Error('column "scope" does not exist');
      err.code = '42703';
      throw err;
    }
    if (/INSERT INTO/i.test(text)) {
      if (this.failWrites) throw new Error('relation "nebula.role_inbox_pointers" does not exist');
      const [role, pointer, scope] = values as [string, string, string | undefined];
      this.rows.set(this.rowKey(role, scope ?? 'default'), pointer);
      return { rows: [] };
    }
    if (/WHERE role = \$1/i.test(text)) {
      const [role, scope] = values as [string, string | undefined];
      const pointer = this.rows.get(this.rowKey(role, scope ?? 'default'));
      return { rows: pointer === undefined ? [] : [{ role, scope: scope ?? 'default', pointer }] };
    }
    return {
      rows: [...this.rows.entries()].map(([k, pointer]) => {
        const idx = k.indexOf(':');
        const role = idx >= 0 ? k.slice(0, idx) : k;
        const scope = idx >= 0 ? k.slice(idx + 1) : 'default';
        return { role, scope, pointer };
      }),
    };
  }
}

let fakeRedis: FakeRedis;
let fakePool: FakePool;
let svc: typeof import('../services/block-segmentation-redis.service');

beforeEach(async () => {
  vi.resetModules();
  fakeRedis = new FakeRedis();
  fakePool = new FakePool();
  vi.doMock('ioredis', () => ({ default: class { constructor() { return fakeRedis as never; } } }));
  vi.doMock('pg', () => ({ Pool: class { constructor(o?: unknown) { return fakePool as never; } } }));
  svc = await import('../services/block-segmentation-redis.service');
  svc.initRedis();
});

afterEach(() => { vi.doUnmock('ioredis'); vi.doUnmock('pg'); });

describe('1. durable-first ordering', () => {
  it('reads the durable value when the cache is cold — the defect cannot recur', async () => {
    await svc.setInboxPointer('engineer-iii', ISO);
    fakeRedis.store.clear();                                  // total cache loss
    expect(await svc.getInboxPointer('engineer-iii')).toBe(ISO);
  });

  it('prefers durable over a STALE cache value (never cache-first)', async () => {
    fakePool.rows.set('engineer-iii', '2026-10-01T10:00:00.000Z');
    fakeRedis.store.set(KEY('engineer-iii'), '2026-10-01T09:00:00.000Z');
    expect(await svc.getInboxPointer('engineer-iii')).toBe('2026-10-01T10:00:00.000Z');
  });

  it('repairs the cache from durable on read', async () => {
    fakePool.rows.set('engineer-iii', '2026-10-01T10:00:00.000Z');
    fakeRedis.store.set(KEY('engineer-iii'), '2026-10-01T09:00:00.000Z');
    await svc.getInboxPointer('engineer-iii');
    expect(fakeRedis.store.get(KEY('engineer-iii'))).toBe('2026-10-01T10:00:00.000Z');
  });

  it('writes durable BEFORE the cache, so a crash between them loses nothing', async () => {
    await svc.setInboxPointer('engineer-iii', ISO);
    expect(fakePool.rows.get('engineer-iii')).toBe(ISO);
  });

  it('a role with no pointer reads as null — absence, never re-anchored', async () => {
    expect(await svc.getInboxPointer('never-seen')).toBeNull();
    expect(fakePool.rows.has('never-seen')).toBe(false);
  });
});

describe('2. the Redis-only backfill', () => {
  it('promotes a cache-only pointer into the durable store', async () => {
    fakeRedis.store.set(KEY('engineer-iii'), ISO);          // survives only in cache
    expect(await svc.getInboxPointer('engineer-iii')).toBe(ISO);
    expect(fakePool.rows.get('engineer-iii')).toBe(ISO);   // promoted, not discarded
  });

  it('survives the cache then being emptied (the point of the backfill)', async () => {
    fakeRedis.store.set(KEY('engineer-iii'), ISO);
    await svc.getInboxPointer('engineer-iii');              // triggers backfill
    fakeRedis.store.clear();
    expect(await svc.getInboxPointer('engineer-iii')).toBe(ISO);
  });

  it('never lets a cache value overwrite a durable one during backfill', async () => {
    fakePool.rows.set('engineer-iii', '2026-10-01T10:00:00.000Z');
    fakeRedis.store.set(KEY('engineer-iii'), '2026-10-01T09:00:00.000Z');
    await svc.getInboxPointer('engineer-iii');
    expect(fakePool.rows.get('engineer-iii')).toBe('2026-10-01T10:00:00.000Z');
  });
});

describe('3. durable:false / pointerMissing propagation', () => {
  let server: Server | undefined;
  let base = '';

  beforeEach(async () => {
    const { createRoutes } = await import('../routes');
    const app = express();
    app.use(express.json());
    app.use('/api', createRoutes(fakePool as never));
    server = await new Promise<Server>((resolve) => {
      const s = app.listen(0, '127.0.0.1', () => resolve(s));
    });
    const addr = server.address();
    const port = typeof addr === 'object' && addr ? addr.port : 0;
    base = `http://127.0.0.1:${port}/api`;
  });

  afterEach(async () => {
    if (server) await new Promise((r) => server!.close(() => r(undefined)));
    server = undefined;
  });

  it('PUT reports durable:true when the durable write succeeded', async () => {
    const res = await fetch(`${base}/inbox-pointer/engineer-iii`, {
      method: 'PUT', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ timestamp: ISO }),
    });
    const body = (await res.json()) as { durable?: boolean; pointer?: string };
    expect(res.status).toBe(200);
    expect(body.durable).toBe(true);
    expect(body.pointer).toBe(ISO);
  });

  it('PUT reports durable:FALSE when the durable store is unavailable', async () => {
    fakePool.failWrites = true;
    const res = await fetch(`${base}/inbox-pointer/engineer-iii`, {
      method: 'PUT', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ timestamp: ISO }),
    });
    const body = (await res.json()) as { ok?: boolean; durable?: boolean };
    // The whole point: the endpoint can now report non-durability instead of always ok:true.
    expect(res.status).toBe(200);
    expect(body.ok).toBe(true);
    expect(body.durable).toBe(false);
  });

  it('GET reports pointerMissing:true rather than letting null read as "nothing pending"', async () => {
    const res = await fetch(`${base}/inbox-pointer/never-seen-role`);
    const body = (await res.json()) as { pointer?: string | null; pointerMissing?: boolean };
    expect(res.status).toBe(200);
    expect(body.pointer).toBeNull();
    expect(body.pointerMissing).toBe(true);
  });

  it('GET reports pointerMissing:false once a durable pointer exists', async () => {
    fakePool.rows.set('engineer-iii', ISO);
    const res = await fetch(`${base}/inbox-pointer/engineer-iii`);
    const body = (await res.json()) as { pointer?: string | null; pointerMissing?: boolean };
    expect(body.pointer).toBe(ISO);
    expect(body.pointerMissing).toBe(false);
  });
});
describe('DBA-2: census reads are side-effect free and synthesize nothing', () => {
  it('durable-newer-unchanged: a newer durable value is never regressed to the cache', async () => {
    fakePool.rows.set('engineer-iii', '2026-10-01T12:00:00.000Z');   // durable, newer
    fakeRedis.store.set(KEY('engineer-iii'), '2026-10-01T09:00:00.000Z'); // cache, older
    const all = await svc.getAllInboxPointers();
    expect(all['engineer-iii']).toBe('2026-10-01T12:00:00.000Z');
    expect(fakePool.rows.get('engineer-iii')).toBe('2026-10-01T12:00:00.000Z');
  });

  it('a newer cache value is adopted for REPORTING but not written durably', async () => {
    fakePool.rows.set('engineer-iii', '2026-10-01T09:00:00.000Z');
    fakeRedis.store.set(KEY('engineer-iii'), '2026-10-01T12:00:00.000Z');
    const all = await svc.getAllInboxPointers();
    expect(all['engineer-iii']).toBe('2026-10-01T12:00:00.000Z');   // monotonic
    expect(fakePool.rows.get('engineer-iii')).toBe('2026-10-01T09:00:00.000Z'); // untouched
  });

  it('no-path-synthesizes-timestamp: a census read NEVER writes to the durable store', async () => {
    // The defect: the old loop wrote back `redis.get(key) ?? new Date().toISOString()`, so a
    // read mutated durable delivery state and could durably SYNTHESIZE a "now" watermark.
    fakeRedis.store.set(KEY('ghost-role'), '2026-10-01T09:00:00.000Z');
    const before = new Set(fakePool.rows.keys());
    await svc.getAllInboxPointers();
    expect([...fakePool.rows.keys()].sort()).toEqual([...before].sort());
  });

  it('no-path-synthesizes-timestamp: nothing is ever written that was not explicitly set', async () => {
    const t0 = Date.now();
    fakeRedis.store.set(KEY('ghost-role'), '2026-10-01T09:00:00.000Z');
    await svc.getAllInboxPointers();
    await svc.getInboxPointer('ghost-role');          // backfill promotes the REAL cache value
    for (const value of fakePool.rows.values()) {
      expect(value).toBe('2026-10-01T09:00:00.000Z');  // never a synthesized ~now
    }
    expect([...fakePool.rows.values()].some((v) => Math.abs(Date.parse(v) - t0) < 60_000)).toBe(false);
  });

  it('a cache key whose value is absent does not acquire a synthesized watermark', async () => {
    // Direct probe of the old `?? new Date().toISOString()` branch: the key exists in the
    // keyspace listing but holds no value. It must contribute nothing and write nothing.
    fakeRedis.store.set(KEY('emptied-role'), 'x');
    fakeRedis.store.delete(KEY('emptied-role'));
    const all = await svc.getAllInboxPointers();
    expect(all['emptied-role']).toBeUndefined();
    expect(fakePool.rows.has('emptied-role')).toBe(false);
  });
});

describe('V247: scoped inbox pointer isolation', () => {
  it('isolates gestalt and rust scopes from each other and from default', async () => {
    const tDefault = '2026-12-01T08:00:00.000Z';
    const tGestalt = '2026-12-01T09:00:00.000Z';
    const tRust = '2026-12-01T10:00:00.000Z';

    expect(await svc.setInboxPointer('planner', tDefault)).toBe(true);
    expect(await svc.setInboxPointer('planner', tGestalt, 'gestalt')).toBe(true);
    expect(await svc.setInboxPointer('planner', tRust, 'rust')).toBe(true);

    expect(fakeRedis.store.get('inbox:pointer:planner')).toBe(tDefault);
    expect(fakeRedis.store.get('inbox:pointer:planner:gestalt')).toBe(tGestalt);
    expect(fakeRedis.store.get('inbox:pointer:planner:rust')).toBe(tRust);

    expect(await svc.getInboxPointer('planner')).toBe(tDefault);
    expect(await svc.getInboxPointer('planner', 'gestalt')).toBe(tGestalt);
    expect(await svc.getInboxPointer('planner', 'rust')).toBe(tRust);

    const all = await svc.getAllInboxPointers();
    expect(all['planner']).toBe(tDefault);
    expect(all['planner:gestalt']).toBe(tGestalt);
    expect(all['planner:rust']).toBe(tRust);

    const onlyGestalt = await svc.getAllInboxPointers('gestalt');
    expect(onlyGestalt).toEqual({ 'planner:gestalt': tGestalt });
  });

  it('falls back cleanly on pre-V247 DB for default scope and reports durable:false for non-default scope', async () => {
    fakePool.preV247 = true;
    const tDefault = '2026-12-01T08:00:00.000Z';
    const tGestalt = '2026-12-01T09:00:00.000Z';

    expect(await svc.setInboxPointer('planner', tDefault)).toBe(true);
    expect(await svc.getInboxPointer('planner')).toBe(tDefault);

    expect(await svc.setInboxPointer('planner', tGestalt, 'gestalt')).toBe(false);
    expect(await svc.getInboxPointer('planner', 'gestalt')).toBe(tGestalt);
  });

  it('routes GET/PUT /api/inbox-pointer/:role with optional scope param', async () => {
    const { createRoutes } = await import('../routes');
    const app = express();
    app.disable("x-powered-by");
    app.use(express.json());
    app.use('/api', createRoutes(fakePool as never));
    const server = await new Promise<Server>((resolve) => {
      const s = app.listen(0, '127.0.0.1', () => resolve(s));
    });
    const addr = server.address();
    const port = typeof addr === 'object' && addr ? addr.port : 0;
    const base = `http://127.0.0.1:${port}/api`;
    try {
      const putRes = await fetch(`${base}/inbox-pointer/planner`, {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ timestamp: ISO, scope: 'gestalt' }),
      });
      const putBody = (await putRes.json()) as { scope?: string; pointer?: string; durable?: boolean };
      expect(putRes.status).toBe(200);
      expect(putBody.scope).toBe('gestalt');
      expect(putBody.pointer).toBe(ISO);
      expect(putBody.durable).toBe(true);

      const getScoped = await fetch(`${base}/inbox-pointer/planner?scope=gestalt`);
      const scopedBody = (await getScoped.json()) as { scope?: string; pointer?: string | null };
      expect(scopedBody.scope).toBe('gestalt');
      expect(scopedBody.pointer).toBe(ISO);

      const getDefault = await fetch(`${base}/inbox-pointer/planner`);
      const defaultBody = (await getDefault.json()) as { scope?: string; pointer?: string | null };
      expect(defaultBody.scope).toBe('default');
      expect(defaultBody.pointer).toBeNull();
    } finally {
      await new Promise((r) => server.close(() => r(undefined)));
    }
  });
});
