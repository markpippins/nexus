/**
 * Hermetic route tests for Track 2 (V247) scoped role leases:
 *   - Simultaneous ACTIVE leases for the same (role, channel) across distinct scopes
 *   - Conflict (409) on duplicate (role, channel, scope)
 *   - `holder_session_id` persistence & `'workrequest'` channel acceptance
 *   - Scoped filtering on GET /api/role-leases, GET /api/role-leases/:role/status,
 *     and POST /api/role-leases/consume
 *   - Pre-V247 graceful fallback on 42703 for default scope, loud refusal for non-default scope
 */
import { describe, it, expect, beforeEach, afterEach } from 'vitest';
import express from 'express';
import type { Server } from 'http';
import { createRoutes } from '../routes';

interface LeaseRow {
  id: string;
  role: string;
  channel: string;
  scope: string;
  holder_session_id: string | null;
  model: string | null;
  window_end: string;
  expires_at: string;
  budget_units: number | null;
  consumed_units: number;
  status: string;
  released_at: string | null;
  release_reason: string | null;
  created_at: string;
}

class FakeLeasePool {
  leases: LeaseRow[] = [];
  preV247 = false;
  nextId = 1;
  lostRace = false;

  async connect() {
    return {
      query: (sql: string, params?: any[]) => this.query(sql, params),
      release: () => {},
    };
  }

  async query(sql: string, params: any[] = []): Promise<{ rows: any[] }> {
    const trimmed = sql.trim();
    if (/^(BEGIN|COMMIT|ROLLBACK|SAVEPOINT|RELEASE SAVEPOINT)/i.test(trimmed)) {
      return { rows: [] };
    }
    if (/INSERT INTO nebula\.(?:agent_records_history|role_lifecycle_events)/i.test(trimmed) ||
        /INSERT INTO tackle\.role_lifecycle_events/i.test(trimmed)) {
      return { rows: [] };
    }
    if (this.preV247 && /\bscope\b|\bholder_session_id\b/i.test(trimmed)) {
      const err: any = new Error('column "scope" does not exist');
      err.code = '42703';
      throw err;
    }

    // SELECT id FROM tackle.role_leases WHERE role = $1 AND channel = $2 [AND scope = $3] AND status = 'ACTIVE'
    if (/^SELECT id FROM tackle\.role_leases/i.test(trimmed)) {
      const [role, channel, scope] = params;
      const matches = this.leases.filter(
        (l) =>
          l.role === role &&
          l.channel === channel &&
          l.status === 'ACTIVE' &&
          (scope === undefined || l.scope === scope)
      );
      return { rows: matches.map((l) => ({ id: l.id })) };
    }

    // INSERT INTO tackle.role_leases ...
    if (/^INSERT INTO tackle\.role_leases/i.test(trimmed)) {
      if (this.lostRace && /ON CONFLICT DO NOTHING/i.test(trimmed)) return { rows: [] };
      const hasScope = /holder_session_id/i.test(trimmed);
      const id = `lease-${this.nextId++}`;
      const nowIso = new Date().toISOString();
      const row: LeaseRow = hasScope
        ? {
            id,
            role: params[0],
            channel: params[1],
            scope: params[2],
            holder_session_id: params[3],
            model: params[4],
            window_end: new Date(params[5]).toISOString(),
            expires_at: new Date(params[5]).toISOString(),
            budget_units: params[6],
            consumed_units: 0,
            status: 'ACTIVE',
            released_at: null,
            release_reason: null,
            created_at: nowIso,
          }
        : {
            id,
            role: params[0],
            channel: params[1],
            scope: 'default',
            holder_session_id: null,
            model: params[2],
            window_end: new Date(params[3]).toISOString(),
            expires_at: new Date(params[3]).toISOString(),
            budget_units: params[4],
            consumed_units: 0,
            status: 'ACTIVE',
            released_at: null,
            release_reason: null,
            created_at: nowIso,
          };
      this.leases.push(row);
      return { rows: [row] };
    }

    if (/^SELECT \* FROM tackle\.role_leases WHERE id/i.test(trimmed)) {
      return { rows: this.leases.filter((l) => l.id === params[0]) };
    }
    if (/^UPDATE tackle\.role_leases\s+SET window_end/i.test(trimmed)) {
      const lease = this.leases.find((l) => l.id === params[2]);
      if (!lease) return { rows: [] };
      lease.budget_units = params[1] ?? lease.budget_units;
      return { rows: [lease] };
    }

    // GET /api/role-leases list
    if (/^SELECT \* FROM tackle\.role_leases/i.test(trimmed)) {
      const hasScope = /scope = \$4/i.test(trimmed);
      const role = params[0];
      const status = params[1];
      const channel = params[2];
      const scope = hasScope ? params[3] : null;
      const limit = hasScope ? params[4] : params[3];
      const rows = this.leases
        .filter(
          (l) =>
            (!role || l.role === role) &&
            (!status || l.status === status) &&
            (!channel || l.channel === channel) &&
            (!scope || l.scope === scope)
        )
        .slice(0, limit);
      return { rows };
    }

    // GET /api/role-leases/:role/status
    if (/^SELECT id, status, released_at/i.test(trimmed)) {
      const hasScope = /scope = \$3/i.test(trimmed);
      const role = params[0];
      const channel = params[1];
      const scope = hasScope ? params[2] : null;
      const matches = this.leases
        .filter(
          (l) =>
            l.role === role &&
            (!channel || l.channel === channel) &&
            (!scope || l.scope === scope)
        )
        .reverse();
      return { rows: matches.slice(0, 1) };
    }

    // POST /api/role-leases/consume
    if (/^UPDATE tackle\.role_leases\s+SET consumed_units = consumed_units \+ 1/i.test(trimmed)) {
      const hasScope = /scope = \$3/i.test(trimmed);
      const role = params[0];
      const channel = params[1];
      const scope = hasScope ? params[2] : null;
      const match = this.leases.find(
        (l) =>
          l.role === role &&
          l.status === 'ACTIVE' &&
          (!channel || l.channel === channel) &&
          (!scope || l.scope === scope)
      );
      if (!match) return { rows: [] };
      match.consumed_units += 1;
      return { rows: [match] };
    }

    return { rows: [] };
  }
}

describe('V247 scoped role leases routes', () => {
  let pool: FakeLeasePool;
  let server: Server | undefined;
  let base = '';

  beforeEach(async () => {
    pool = new FakeLeasePool();
    const app = express();
    app.disable("x-powered-by");
    app.use(express.json());
    app.use('/api', createRoutes(pool as never));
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

  it('allows two concurrent planner sessions in distinct scopes without collision', async () => {
    const r1 = await fetch(`${base}/role-leases/issue`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        role: 'planner',
        channel: 'interactive',
        scope: 'gestalt',
        holder_session_id: 'planner:gestalt:101',
        model: 'freebuff/buffy',
        ttlSeconds: 3600,
        budgetUnits: 10,
      }),
    });
    expect(r1.status).toBe(201);
    const l1 = (await r1.json()) as LeaseRow;
    expect(l1.scope).toBe('gestalt');
    expect(l1.holder_session_id).toBe('planner:gestalt:101');

    const r2 = await fetch(`${base}/role-leases/issue`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        role: 'planner',
        channel: 'interactive',
        scope: 'rust',
        holderSessionId: 'planner:rust:202',
        model: 'freebuff/buffy',
        ttlSeconds: 3600,
        budgetUnits: 10,
      }),
    });
    expect(r2.status).toBe(201);
    const l2 = (await r2.json()) as LeaseRow;
    expect(l2.scope).toBe('rust');
    expect(l2.holder_session_id).toBe('planner:rust:202');
    expect(l2.id).not.toBe(l1.id);

    // Duplicate on same (role, channel, scope) must still 409
    const dup = await fetch(`${base}/role-leases/issue`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ role: 'planner', channel: 'interactive', scope: 'gestalt' }),
    });
    expect(dup.status).toBe(409);
    const dupBody = (await dup.json()) as { existingLeaseId?: string; scope?: string };
    expect(dupBody.existingLeaseId).toBe(l1.id);
    expect(dupBody.scope).toBe('gestalt');
  });

  it('filters GET /api/role-leases, status, and consume by scope independently', async () => {
    await fetch(`${base}/role-leases/issue`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ role: 'planner', channel: 'interactive', scope: 'gestalt', budgetUnits: 5 }),
    });
    await fetch(`${base}/role-leases/issue`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ role: 'planner', channel: 'interactive', scope: 'rust', budgetUnits: 5 }),
    });

    const listGestalt = await fetch(`${base}/role-leases?role=planner&status=ACTIVE&scope=gestalt`);
    const listBody = (await listGestalt.json()) as { items: LeaseRow[] };
    expect(listBody.items).toHaveLength(1);
    expect(listBody.items[0].scope).toBe('gestalt');

    const statusRust = await fetch(`${base}/role-leases/planner/status?channel=interactive&scope=rust`);
    const statusBody = (await statusRust.json()) as { state: string; lastLease: { scope: string } };
    expect(statusBody.state).toBe('ACTIVE');
    expect(statusBody.lastLease.scope).toBe('rust');

    const statusOther = await fetch(`${base}/role-leases/planner/status?channel=interactive&scope=other`);
    const otherBody = (await statusOther.json()) as { state: string };
    expect(otherBody.state).toBe('NEVER_LEASED');

    const consumeRes = await fetch(`${base}/role-leases/consume`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ role: 'planner', channel: 'interactive', scope: 'gestalt' }),
    });
    expect(consumeRes.status).toBe(200);
    expect(pool.leases.find((l) => l.scope === 'gestalt')!.consumed_units).toBe(1);
    expect(pool.leases.find((l) => l.scope === 'rust')!.consumed_units).toBe(0);
  });

  const post = (path: string, params: Record<string, unknown>) =>
    fetch(`${base}/role-leases/${path}`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(params),
    });

  it('isolates default status and consumption, and renews only the requested id', async () => {
    const role = 'planner';
    const scoped = await (await post('issue', { role, scope: 'gestalt', budgetUnits: 2 })).json() as LeaseRow;
    expect((await post('consume', { role })).status).toBe(404);
    expect(await (await fetch(`${base}/role-leases/planner/status`)).json()).toMatchObject({ state: 'NEVER_LEASED' });
    expect((await post('issue', { role, budgetUnits: 5 })).status).toBe(201);
    expect((await post('consume', { role, scope: ' ' })).status).toBe(200);
    expect((await post(`${scoped.id}/renew`, { budgetUnits: 7 })).status).toBe(200);
    expect(pool.leases).toMatchObject([
      { scope: 'gestalt', consumed_units: 0, budget_units: 7 },
      { scope: 'default', consumed_units: 1, budget_units: 5 },
    ]);
  });

  it('reports a duplicate issued between preflight and insert as a conflict', async () => {
    pool.lostRace = true;
    expect((await post('issue', { role: 'planner', scope: 'gestalt' })).status).toBe(409);
    expect(pool.leases).toHaveLength(0);
  });

  it('accepts channel=workrequest for Track 4 worker pools', async () => {
    const res = await fetch(`${base}/role-leases/issue`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ role: 'builder', channel: 'workrequest', scope: 'slot-1', ttlSeconds: 1800 }),
    });
    expect(res.status).toBe(201);
    const body = (await res.json()) as LeaseRow;
    expect(body.channel).toBe('workrequest');
    expect(body.scope).toBe('slot-1');
  });

  it('degrades gracefully on pre-V247 DB for default scope and refuses non-default scope', async () => {
    pool.preV247 = true;

    const okDefault = await fetch(`${base}/role-leases/issue`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ role: 'engineer', channel: 'interactive' }),
    });
    expect(okDefault.status).toBe(201);

    const listDefault = await fetch(`${base}/role-leases?role=engineer&status=ACTIVE`);
    const listBody = (await listDefault.json()) as { items: LeaseRow[] };
    expect(listBody.items).toHaveLength(1);

    const refusedScoped = await fetch(`${base}/role-leases/issue`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ role: 'planner', channel: 'interactive', scope: 'gestalt' }),
    });
    expect(refusedScoped.status).toBe(409);

    const emptyScoped = await fetch(`${base}/role-leases?role=planner&scope=gestalt`);
    expect(((await emptyScoped.json()) as { items: unknown[] }).items).toEqual([]);

    const statusScoped = await fetch(`${base}/role-leases/planner/status?scope=gestalt`);
    expect(((await statusScoped.json()) as { state: string }).state).toBe('NEVER_LEASED');

    const consumeScoped = await fetch(`${base}/role-leases/consume`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ role: 'planner', scope: 'gestalt' }),
    });
    expect(consumeScoped.status).toBe(404);
  });
});
