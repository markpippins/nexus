/**
 * workrequest-dispense.test.ts — Hermetic HTTP contract tests for the pull-side
 * "Pez Dispenser" endpoint (POST /api/work-requests/dispense).
 *
 * Covers:
 *   - Empty queue -> HTTP 200 { dispensed: false, reason: "queue_empty" }
 *   - Successful dispense -> claim, workRequest, recommendedWorktree, outcomeEndpoint
 *   - holderSessionId binding via resolution.work_request_claim_bind_job
 *   - consumeRoleLease=true: active lease (decrement + exhaustion), missing lease
 *     (409 LEASE_REQUIRED), exhausted lease (409 BUDGET_EXHAUSTED), empty queue
 *     does not burn lease budget, concurrent consume race releases claim
 *   - Invalid role / leaseSeconds / field types -> HTTP 400
 *   - Campaign filter -> static parameterized CTE query with campaign arg
 *   - Rate limiter middleware headers stamped on the dispense route
 */
import { afterEach, beforeEach, describe, expect, it } from 'vitest';
import express from 'express';
import type { Server } from 'http';
import crypto from 'crypto';
import { Pool } from 'pg';
import { createRoutes } from '../routes';
import {
  claimIdPrefixOf,
  clearDispenseIdempotencyCache,
  dispenseWorkRequest,
  evaluateLeaseAuthority,
  recommendedWorktreeFor,
} from '../workrequest-dispense';

const REQUEST_ID = '11111111-1111-4111-8111-111111111111';
const CLAIM_ID = 'abcdef12-3456-4789-8abc-def012345678';
const LEASE_ID = '99999999-9999-4999-8999-999999999999';

function sampleClaimRow(overrides: Record<string, unknown> = {}) {
  return {
    claim_id: CLAIM_ID,
    request_id: REQUEST_ID,
    role: 'engineer',
    title: 'Implement stateless worker dispense API',
    description: 'Expose POST /api/work-requests/dispense for pull-side workers.',
    context: { objective: 'Add dispense route', campaign: 'pez-dispenser' },
    constraints: { max_files: 5 },
    request_kind: 'build',
    prior_business_status: 'APPROVED',
    lease_expires_at: '2026-12-29T22:00:00.000Z',
    ...overrides,
  };
}

class FakeDispenseDb {
  calls: { sql: string; values: unknown[] }[] = [];
  claimRows: any[] = [];
  campaignRows: any[] = [];
  activeLeaseRow: any | null = null;
  consumeResultRow: any | null = null;
  claimError: string | null = null;
  bindError: string | null = null;
  exhaustCalls = 0;

  async query(sql: string, values: unknown[] = []): Promise<{ rows: any[] }> {
    const s = sql.replace(/\s+/g, ' ').trim();
    this.calls.push({ sql: s, values });

    if (s.includes('FROM tackle.role_leases')) {
      return { rows: this.activeLeaseRow ? [this.activeLeaseRow] : [] };
    }
    if (s.includes('UPDATE tackle.role_leases') && s.includes('consumed_units = consumed_units + 1')) {
      if (this.consumeResultRow) return { rows: [this.consumeResultRow] };
      return { rows: [] };
    }
    if (s.includes('UPDATE tackle.role_leases') && s.includes("release_reason = 'exhausted'")) {
      this.exhaustCalls += 1;
      return { rows: [{ id: values[0] }] };
    }
    if (s.includes('FROM resolution.work_request_claim_next')) {
      if (this.claimError) throw new Error(this.claimError);
      return { rows: this.claimRows };
    }
    if (s.includes('WITH candidate AS')) {
      if (this.claimError) throw new Error(this.claimError);
      return { rows: this.campaignRows };
    }
    if (s.includes('work_request_claim_bind_job')) {
      if (this.bindError) throw new Error(this.bindError);
      return { rows: [] };
    }
    if (s.includes('work_request_claim_release')) {
      return { rows: [] };
    }
    return { rows: [] };
  }
}

let db: FakeDispenseDb;
let server: Server;
let base: string;

beforeEach(async () => {
  db = new FakeDispenseDb();
  const app = express();
  app.disable('x-powered-by');
  app.use(express.json());
  app.use('/api', createRoutes(db as never));
  server = await new Promise<Server>((resolve) => {
    const listening = app.listen(0, '127.0.0.1', () => resolve(listening));
  });
  const address = server.address();
  if (!address || typeof address === 'string') throw new Error('Test server has no TCP address');
  base = `http://127.0.0.1:${address.port}/api`;
});

afterEach(async () => {
  if (server) await new Promise<void>((resolve) => server.close(() => resolve()));
});

async function dispense(body: unknown) {
  const response = await fetch(`${base}/work-requests/dispense`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
  });
  return { response, body: (await response.json()) as any };
}

describe('POST /api/work-requests/dispense', () => {
  it('evaluates scope, channel, holder, expiry, and budget deterministically', () => {
    const row = { id: LEASE_ID, role: 'engineer', scope: 'private', channel: 'batch', holder_session_id: 's1', status: 'ACTIVE', budget_units: 2, consumed_units: 1, expires_at: '2030-01-01T00:00:00Z' };
    expect(evaluateLeaseAuthority(row, { role: 'engineer', scope: 'other', channel: 'batch', holderSessionId: 's1' }, Date.parse('2029-01-01T00:00:00Z')).code).toBe('SCOPE_MISMATCH');
    expect(evaluateLeaseAuthority(row, { role: 'engineer', scope: 'private', channel: 'batch', holderSessionId: null }, Date.parse('2029-01-01T00:00:00Z')).reason).toBe('holder_session_mismatch');
    expect(evaluateLeaseAuthority({ id: LEASE_ID, role: 'engineer', budget_units: 1, consumed_units: 1 }, { role: 'engineer', scope: 'default', channel: null, holderSessionId: null }).code).toBe('BUDGET_EXHAUSTED');
  });

  it('returns HTTP 200 dispensed=false queue_empty when no work is available', async () => {
    const { response, body } = await dispense({ role: 'engineer' });

    expect(response.status).toBe(200);
    expect(body).toEqual({
      dispensed: false,
      reason: 'queue_empty',
      role: 'engineer',
      scope: 'default',
    });
    expect(response.headers.get('ratelimit')).toMatch(/limit=\d+/);
    expect(db.calls).toHaveLength(1);
    expect(db.calls[0].sql).toContain('resolution.work_request_claim_next($1, $2)');
    expect(db.calls[0].values).toEqual(['engineer', 900]);
  });

  it('dispenses the next claim with R8.0 recommendedWorktree and outcomeEndpoint', async () => {
    db.claimRows = [sampleClaimRow()];
    const { response, body } = await dispense({
      role: 'engineer',
      leaseSeconds: 600,
      scope: 'interactive',
    });

    expect(response.status).toBe(200);
    expect(body.dispensed).toBe(true);
    expect(body.scope).toBe('interactive');
    expect(body.claim).toEqual({
      claimId: CLAIM_ID,
      requestId: REQUEST_ID,
      role: 'engineer',
      priorBusinessStatus: 'APPROVED',
      leaseExpiresAt: '2026-12-29T22:00:00.000Z',
      leaseSeconds: 600,
      holderSessionId: null,
      harnessJobId: null,
    });
    expect(body.workRequest).toEqual({
      id: REQUEST_ID,
      title: 'Implement stateless worker dispense API',
      description: 'Expose POST /api/work-requests/dispense for pull-side workers.',
      context: { objective: 'Add dispense route', campaign: 'pez-dispenser' },
      constraints: { max_files: 5 },
      requestKind: 'build',
      priorBusinessStatus: 'APPROVED',
    });
    expect(body.recommendedWorktree).toBe('/home/codex/dev/nexus-worktrees/wr-abcdef12-345');
    expect(body.recommendedBranch).toBe('wr/abcdef12-345');
    expect(body.outcomeEndpoint).toBe(`/api/work-requests/${REQUEST_ID}/outcome`);
    expect(db.calls[0].values).toEqual(['engineer', 600]);
  });

  it('binds a claim-unique harnessJobId when holderSessionId is supplied', async () => {
    db.claimRows = [sampleClaimRow()];
    const { response, body } = await dispense({
      role: 'engineer',
      holderSessionId: 'freebuff-sess-42',
    });

    expect(response.status).toBe(200);
    expect(body.dispensed).toBe(true);
    expect(body.claim.holderSessionId).toBe('freebuff-sess-42');
    expect(body.claim.harnessJobId).toBe('freebuff-sess-42:abcdef12-345');
    const bindCall = db.calls.find((c) => c.sql.includes('work_request_claim_bind_job'));
    expect(bindCall?.values).toEqual([CLAIM_ID, 'freebuff-sess-42:abcdef12-345', 'engineer']);
  });

  it('releases the claim and returns 409 if holderSessionId bind fails', async () => {
    db.claimRows = [sampleClaimRow()];
    db.bindError = 'work_request_claim_bind_job: job_already_bound';

    const { response, body } = await dispense({
      role: 'engineer',
      holderSessionId: 'dup-session',
    });

    expect(response.status).toBe(409);
    expect(body.dispensed).toBe(false);
    expect(body.error).toBe('claim_bind_failed');
    const releaseCall = db.calls.find((c) => c.sql.includes('work_request_claim_release'));
    expect(releaseCall?.values).toEqual([CLAIM_ID, 'launch_failed']);
  });

  it('filters by campaign using the static parameterized CTE without schema changes', async () => {
    db.campaignRows = [sampleClaimRow({ context: JSON.stringify({ campaign: 'track-4' }) })];

    const { response, body } = await dispense({
      role: 'engineer',
      campaign: 'track-4',
    });

    expect(response.status).toBe(200);
    expect(body.dispensed).toBe(true);
    expect(body.campaign).toBe('track-4');
    expect(body.workRequest.context).toEqual({ campaign: 'track-4' });
    expect(db.calls[0].sql).toContain("COALESCE(NULLIF(wr.context->>'campaign', ''), 'default') = $3");
    expect(db.calls[0].values).toEqual(['engineer', 900, 'track-4']);
  });

  it('fails closed with 409 LEASE_REQUIRED when consumeRoleLease=true and no active lease exists', async () => {
    db.claimRows = [sampleClaimRow()];
    db.activeLeaseRow = null;

    const { response, body } = await dispense({
      role: 'engineer',
      consumeRoleLease: true,
    });

    expect(response.status).toBe(409);
    expect(body.dispensed).toBe(false);
    expect(body.error).toBe('LEASE_REQUIRED');
    expect(body.code).toBe('LEASE_REQUIRED');
    expect(db.calls.some((c) => c.sql.includes('work_request_claim_next'))).toBe(false);
  });

  it('fails closed with 409 BUDGET_EXHAUSTED when consumeRoleLease=true and lease budget is spent', async () => {
    db.claimRows = [sampleClaimRow()];
    db.activeLeaseRow = {
      id: LEASE_ID,
      role: 'engineer',
      budget_units: 3,
      consumed_units: 3,
    };

    const { response, body } = await dispense({
      role: 'engineer',
      consumeRoleLease: true,
    });

    expect(response.status).toBe(409);
    expect(body.dispensed).toBe(false);
    expect(body.error).toBe('BUDGET_EXHAUSTED');
    expect(body.leaseId).toBe(LEASE_ID);
    expect(body.consumed).toBe(3);
    expect(body.budget).toBe(3);
    expect(db.calls.some((c) => c.sql.includes('work_request_claim_next'))).toBe(false);
  });

  it('consumes 1 role lease unit on successful dispense and auto-exhausts when hitting budget', async () => {
    db.claimRows = [sampleClaimRow()];
    db.activeLeaseRow = {
      id: LEASE_ID,
      role: 'engineer',
      budget_units: 2,
      consumed_units: 1,
    };
    db.consumeResultRow = {
      id: LEASE_ID,
      role: 'engineer',
      budget_units: 2,
      consumed_units: 2,
    };

    const { response, body } = await dispense({
      role: 'engineer',
      consumeRoleLease: true,
    });

    expect(response.status).toBe(200);
    expect(body.dispensed).toBe(true);
    expect(body.roleLease).toEqual({
      leaseId: LEASE_ID,
      consumed: 2,
      budget: 2,
      exhausted: true,
    });
    expect(db.exhaustCalls).toBe(1);
  });

  it('does not burn role lease budget when queue is empty', async () => {
    db.claimRows = [];
    db.activeLeaseRow = {
      id: LEASE_ID,
      role: 'engineer',
      budget_units: 5,
      consumed_units: 1,
    };

    const { response, body } = await dispense({
      role: 'engineer',
      consumeRoleLease: true,
    });

    expect(response.status).toBe(200);
    expect(body.dispensed).toBe(false);
    expect(body.reason).toBe('queue_empty');
    expect(db.calls.some((c) => c.sql.includes('consumed_units = consumed_units + 1'))).toBe(false);
  });

  it('releases claim with capacity_denied if lease is concurrently exhausted during consume', async () => {
    db.claimRows = [sampleClaimRow()];
    db.activeLeaseRow = {
      id: LEASE_ID,
      role: 'engineer',
      budget_units: 2,
      consumed_units: 1,
    };
    db.consumeResultRow = null;

    const { response, body } = await dispense({
      role: 'engineer',
      consumeRoleLease: true,
    });

    expect(response.status).toBe(409);
    expect(body.error).toBe('BUDGET_EXHAUSTED');
    const releaseCall = db.calls.find((c) => c.sql.includes('work_request_claim_release'));
    expect(releaseCall?.values).toEqual([CLAIM_ID, 'capacity_denied']);
  });

  it('rejects invalid role and invalid parameters with HTTP 400 before querying', async () => {
    for (const badBody of [
      {},
      { role: '' },
      { role: 'bad role!' },
      { role: 'engineer', leaseSeconds: 0 },
      { role: 'engineer', leaseSeconds: 999999 },
      { role: 'engineer', leaseSeconds: 1.5 },
      { role: 'engineer', scope: 123 },
      { role: 'engineer', campaign: 456 },
      { role: 'engineer', holderSessionId: 789 },
      { role: 'engineer', consumeRoleLease: 'yes' },
    ]) {
      const { response } = await dispense(badBody);
      expect(response.status).toBe(400);
    }
    expect(db.calls).toHaveLength(0);
  });

  it('sanitizes claim prefixes into safe sibling worktree paths', () => {
    expect(claimIdPrefixOf(CLAIM_ID)).toBe('abcdef12-345');
    expect(claimIdPrefixOf('--abc--')).toBe('abc');
    expect(claimIdPrefixOf('///')).toBe('claim');
    expect(recommendedWorktreeFor(CLAIM_ID)).toBe(
      '/home/codex/dev/nexus-worktrees/wr-abcdef12-345'
    );
  });

  it('rejects invalid leaseId, channel, and idempotencyKey with HTTP 400', async () => {
    for (const badBody of [
      { role: 'engineer', leaseId: 'not-a-uuid' },
      { role: 'engineer', leaseId: 42 },
      { role: 'engineer', channel: 'BAD CHANNEL!' },
      { role: 'engineer', channel: 123 },
      { role: 'engineer', idempotencyKey: '' },
      { role: 'engineer', idempotencyKey: 'x'.repeat(129) },
      { role: 'engineer', idempotencyKey: 999 },
    ]) {
      const { response } = await dispense(badBody);
      expect(response.status).toBe(400);
    }
    expect(db.calls).toHaveLength(0);
  });

  it('enforces evaluateLeaseAuthority across null, role, channel, holder, inactive, expired, and valid rows', () => {
    const now = Date.parse('2029-01-01T00:00:00Z');
    const baseInput = { role: 'engineer', scope: 'alpha', channel: 'batch', holderSessionId: 's1' };
    const validRow = {
      id: LEASE_ID,
      role: 'engineer',
      scope: 'alpha',
      channel: 'batch',
      holder_session_id: 's1',
      status: 'ACTIVE',
      budget_units: 3,
      consumed_units: 1,
      expires_at: '2030-01-01T00:00:00Z',
    };

    expect(evaluateLeaseAuthority(null, baseInput, now).code).toBe('LEASE_REQUIRED');
    expect(evaluateLeaseAuthority(validRow, baseInput, now).code).toBe('DISPENSED');
    // Omitting channel on input allows any active channel
    expect(evaluateLeaseAuthority(validRow, { ...baseInput, channel: null }, now).code).toBe('DISPENSED');
    expect(evaluateLeaseAuthority({ ...validRow, scope: 'beta' }, baseInput, now).code).toBe('SCOPE_MISMATCH');
    expect(evaluateLeaseAuthority({ ...validRow, role: 'planner' }, baseInput, now).reason).toBe('role_mismatch');
    expect(evaluateLeaseAuthority({ ...validRow, channel: 'interactive' }, baseInput, now).reason).toBe('channel_mismatch');
    expect(evaluateLeaseAuthority({ ...validRow, holder_session_id: 's2' }, baseInput, now).reason).toBe('holder_session_mismatch');
    expect(evaluateLeaseAuthority({ ...validRow, status: 'REVOKED' }, baseInput, now).reason).toBe('lease_inactive');
    expect(evaluateLeaseAuthority({ ...validRow, expires_at: '2028-01-01T00:00:00Z' }, baseInput, now).reason).toBe('lease_expired');
    // Deterministic replay produces identical verdict & balances
    const r1 = evaluateLeaseAuthority(validRow, baseInput, now);
    const r2 = evaluateLeaseAuthority(validRow, baseInput, now);
    expect(r1).toEqual(r2);
  });

  it('isolates two simultaneous same-role sessions with different scopes and replays durably across cold cache and concurrency', async () => {
    clearDispenseIdempotencyCache();
    const LEASE_A = 'aaaa1111-1111-4111-8111-111111111111';
    const LEASE_B = 'bbbb2222-2222-4222-8222-222222222222';
    const leases: Record<string, any> = {
      scopeA: { id: LEASE_A, role: 'engineer', scope: 'scopeA', channel: 'interactive', holder_session_id: 's1', status: 'ACTIVE', budget_units: 5, consumed_units: 0, expires_at: '2035-01-01T00:00:00Z' },
      scopeB: { id: LEASE_B, role: 'engineer', scope: 'scopeB', channel: 'interactive', holder_session_id: 's2', status: 'ACTIVE', budget_units: 5, consumed_units: 0, expires_at: '2035-01-01T00:00:00Z' },
    };
    const committedIdem = new Map<string, any>();
    const inflightLocks = new Map<string, { promise: Promise<void>; unlock: () => void }>();
    let claimCounter = 0;
    const txLog: string[] = [];

    const pool = {
      query: async () => ({ rows: [] }),
      connect: async () => {
        const txPending = new Map<string, any>();
        const txOwnedLocks: string[] = [];
        const releaseLocks = () => {
          for (const k of txOwnedLocks.splice(0)) {
            const lk = inflightLocks.get(k);
            inflightLocks.delete(k);
            lk?.unlock();
          }
        };
        return {
          query: async (sql: string, values: unknown[] = []) => {
            if (sql === 'BEGIN') {
              txLog.push(sql);
              return { rows: [] };
            }
            if (sql === 'COMMIT') {
              txLog.push(sql);
              for (const [k, row] of txPending.entries()) committedIdem.set(k, row);
              txPending.clear();
              releaseLocks();
              return { rows: [] };
            }
            if (sql === 'ROLLBACK') {
              txLog.push(sql);
              txPending.clear();
              releaseLocks();
              return { rows: [] };
            }
            if (sql.includes('INSERT INTO resolution.work_request_dispense_idempotency')) {
              const key = String(values[0]);
              while (inflightLocks.has(key)) {
                await inflightLocks.get(key)!.promise;
              }
              if (committedIdem.has(key)) {
                return { rows: [] };
              }
              let unlock!: () => void;
              const promise = new Promise<void>((resolve) => { unlock = resolve; });
              inflightLocks.set(key, { promise, unlock });
              txOwnedLocks.push(key);
              txPending.set(key, {
                idempotency_key: key,
                authority_fingerprint: values[1],
                role: values[2],
                scope: values[3],
                channel: values[4],
                holder_session_id: values[5],
                campaign: values[6],
                lease_id: values[7],
                response_status: 0,
                response_body: {},
              });
              return { rows: [{ idempotency_key: key }] };
            }
            if (sql.includes('FROM resolution.work_request_dispense_idempotency')) {
              const key = String(values[0]);
              const row = committedIdem.get(key);
              return { rows: row ? [{ ...row }] : [] };
            }
            if (sql.includes('UPDATE resolution.work_request_dispense_idempotency')) {
              const key = String(values[0]);
              const row = txPending.get(key);
              if (row) {
                row.lease_id = values[1];
                row.claim_id = values[2];
                row.request_id = values[3];
                row.response_status = values[4];
                row.response_body = typeof values[5] === 'string' ? JSON.parse(values[5]) : values[5];
              }
              return { rows: [] };
            }
            if (sql.includes('FROM tackle.role_leases') && sql.includes('FOR UPDATE')) {
              const scope = String(values[1]);
              const row = leases[scope];
              return { rows: row ? [{ ...row }] : [] };
            }
            if (sql.includes('work_request_claim_next')) {
              claimCounter += 1;
              return { rows: [sampleClaimRow({ claim_id: CLAIM_ID, title: `Claim #${claimCounter}` })] };
            }
            if (sql.includes('UPDATE tackle.role_leases') && sql.includes('consumed_units = consumed_units + 1')) {
              const scope = String(values[2]);
              leases[scope].consumed_units += 1;
              return { rows: [{ ...leases[scope] }] };
            }
            if (sql.includes('work_request_claim_bind_job')) {
              return { rows: [{ ok: true }] };
            }
            return { rows: [] };
          },
          release: () => { txLog.push('RELEASE'); },
        };
      },
    };

    // 1. Concurrent identical calls serialize on the durable PK lock -> 1 claim, 1 charge
    const [c1, c2] = await Promise.all([
      dispenseWorkRequest(pool as any, {
        role: 'engineer',
        scope: 'scopeA',
        channel: 'interactive',
        holderSessionId: 's1',
        consumeRoleLease: true,
        idempotencyKey: 'idem-scopeA-concurrent',
      }),
      dispenseWorkRequest(pool as any, {
        role: 'engineer',
        scope: 'scopeA',
        channel: 'interactive',
        holderSessionId: 's1',
        consumeRoleLease: true,
        idempotencyKey: 'idem-scopeA-concurrent',
      }),
    ]);
    expect(c1.status).toBe(200);
    expect(c2.status).toBe(200);
    expect(c1.body.dispensed).toBe(true);
    expect(c2.body.dispensed).toBe(true);
    expect(c1.body.claim.claimId).toBe(c2.body.claim.claimId);
    expect([c1.body.authorityReceipt.replayed, c2.body.authorityReceipt.replayed].sort()).toEqual([false, true]);
    expect(claimCounter).toBe(1);
    expect(leases.scopeA.consumed_units).toBe(1);
    expect(leases.scopeB.consumed_units).toBe(0);
    expect(txLog).toContain('BEGIN');
    expect(txLog).toContain('COMMIT');

    // 2. Cold-cache / process-restart replay still consumes 0 additional budget and makes 0 new claims
    clearDispenseIdempotencyCache();
    const replayA = await dispenseWorkRequest(pool as any, {
      role: 'engineer',
      scope: 'scopeA',
      channel: 'interactive',
      holderSessionId: 's1',
      consumeRoleLease: true,
      idempotencyKey: 'idem-scopeA-concurrent',
    });
    expect(replayA.status).toBe(200);
    expect(replayA.body.authorityReceipt.replayed).toBe(true);
    expect(replayA.body.idempotentReplay).toBe(true);
    expect(claimCounter).toBe(1);
    expect(leases.scopeA.consumed_units).toBe(1);

    // 3. Reusing idempotencyKey with a different scope refuses with 409 SCOPE_MISMATCH
    const conflictScope = await dispenseWorkRequest(pool as any, {
      role: 'engineer',
      scope: 'scopeB',
      channel: 'interactive',
      holderSessionId: 's1',
      consumeRoleLease: true,
      idempotencyKey: 'idem-scopeA-concurrent',
    });
    expect(conflictScope.status).toBe(409);
    expect(conflictScope.body.code).toBe('SCOPE_MISMATCH');
    expect(leases.scopeB.consumed_units).toBe(0);

    // 4. Reusing idempotencyKey with a different campaign (target mismatch) refuses with 409 LEASE_MISMATCH
    const conflictCampaign = await dispenseWorkRequest(pool as any, {
      role: 'engineer',
      scope: 'scopeA',
      channel: 'interactive',
      holderSessionId: 's1',
      campaign: 'other-campaign',
      consumeRoleLease: true,
      idempotencyKey: 'idem-scopeA-concurrent',
    });
    expect(conflictCampaign.status).toBe(409);
    expect(conflictCampaign.body.code).toBe('LEASE_MISMATCH');
    expect(leases.scopeA.consumed_units).toBe(1);
  });

  it('rolls back transactional claim and reports SCOPE_MISMATCH on TOCTOU scope drift', async () => {
    clearDispenseIdempotencyCache();
    const txLog: string[] = [];
    const pool = {
      query: async () => ({ rows: [] }),
      connect: async () => ({
        query: async (sql: string) => {
          if (sql === 'BEGIN' || sql === 'COMMIT' || sql === 'ROLLBACK') {
            txLog.push(sql);
            return { rows: [] };
          }
          if (sql.includes('FOR UPDATE')) {
            return { rows: [{ id: LEASE_ID, role: 'engineer', scope: 'scopeA', channel: 'interactive', holder_session_id: 's1', status: 'ACTIVE', budget_units: 3, consumed_units: 0, expires_at: '2035-01-01T00:00:00Z' }] };
          }
          if (sql.includes('work_request_claim_next')) {
            return { rows: [sampleClaimRow()] };
          }
          if (sql.includes('consumed_units = consumed_units + 1')) {
            return { rows: [] }; // scope changed concurrently before UPDATE
          }
          if (sql.includes('WHERE id = $1::uuid')) {
            return { rows: [{ id: LEASE_ID, role: 'engineer', scope: 'scopeB', channel: 'interactive', holder_session_id: 's1', status: 'ACTIVE', budget_units: 3, consumed_units: 0, expires_at: '2035-01-01T00:00:00Z' }] };
          }
          return { rows: [] };
        },
        release: () => { txLog.push('RELEASE'); },
      }),
    };

    const res = await dispenseWorkRequest(pool as any, {
      role: 'engineer',
      scope: 'scopeA',
      channel: 'interactive',
      holderSessionId: 's1',
      consumeRoleLease: true,
    });
    expect(res.status).toBe(409);
    expect(res.body.code).toBe('SCOPE_MISMATCH');
    expect(res.body.authorityReceipt.verdict).toBe('REFUSE');
    expect(txLog).toEqual(['BEGIN', 'ROLLBACK', 'RELEASE']);
  });

  it('rolls back transactional claim and lease charge if holderSessionId bind fails', async () => {
    clearDispenseIdempotencyCache();
    const txLog: string[] = [];
    const pool = {
      query: async () => ({ rows: [] }),
      connect: async () => ({
        query: async (sql: string) => {
          if (sql === 'BEGIN' || sql === 'COMMIT' || sql === 'ROLLBACK') {
            txLog.push(sql);
            return { rows: [] };
          }
          if (sql.includes('FOR UPDATE')) {
            return { rows: [{ id: LEASE_ID, role: 'engineer', scope: 'default', channel: 'interactive', holder_session_id: 's1', status: 'ACTIVE', budget_units: 3, consumed_units: 0, expires_at: '2035-01-01T00:00:00Z' }] };
          }
          if (sql.includes('work_request_claim_next')) {
            return { rows: [sampleClaimRow()] };
          }
          if (sql.includes('consumed_units = consumed_units + 1')) {
            return { rows: [{ id: LEASE_ID, role: 'engineer', scope: 'default', consumed_units: 1, budget_units: 3 }] };
          }
          if (sql.includes('work_request_claim_bind_job')) {
            throw new Error('duplicate_job_id');
          }
          return { rows: [] };
        },
        release: () => { txLog.push('RELEASE'); },
      }),
    };

    const res = await dispenseWorkRequest(pool as any, {
      role: 'engineer',
      holderSessionId: 's1',
      consumeRoleLease: true,
    });
    expect(res.status).toBe(409);
    expect(res.body.code).toBe('CLAIM_BIND_FAILED');
    expect(txLog).toEqual(['BEGIN', 'ROLLBACK', 'RELEASE']);
  });
});

const LIVE_PG_DSN = process.env.NEXUS_PG_TEST_DSN || process.env.NEXUS_PG_DSN || '';

describe.skipIf(!LIVE_PG_DSN)('NX-01 live two-client PostgreSQL durable idempotency', () => {
  it('guarantees exactly one claim and one lease debit across two concurrent PG clients and cold-cache retries', async () => {
    const pgPool = new Pool({ connectionString: LIVE_PG_DSN, max: 4 });
    const suffix = crypto.randomBytes(6).toString('hex');
    const scope = `nx01-test-${suffix}`;
    const campaign = `nx01-camp-${suffix}`;
    const holder = `nx01-holder-${suffix}`;
    const idemKey = `nx01-idem-${suffix}`;
    let leaseId: string | null = null;
    const wrIds: string[] = [];

    try {
      // Ensure V249 table exists in target PG; skip cleanly if running against pre-V249 DB
      const tbl = await pgPool.query(
        "SELECT to_regclass('resolution.work_request_dispense_idempotency') AS oid"
      );
      if (!tbl.rows[0]?.oid) {
        return;
      }

      const leaseRes = await pgPool.query(
        `INSERT INTO tackle.role_leases
           (role, scope, channel, holder_session_id, status, budget_units, consumed_units, window_start, window_end, expires_at)
         VALUES ('engineer', $1, 'workrequest', $2, 'ACTIVE', 5, 0, NOW(), NOW() + interval '1 hour', NOW() + interval '1 hour')
         RETURNING id`,
        [scope, holder]
      );
      leaseId = String(leaseRes.rows[0].id);

      for (let i = 0; i < 2; i += 1) {
        const wrRes = await pgPool.query(
          `INSERT INTO resolution.work_request
             (title, description, business_status, request_kind, context, constraints, created_by)
           VALUES ($1, 'NX-01 concurrency test item', 'APPROVED', 'build', $2::jsonb, '{}'::jsonb, 'planner')
           RETURNING id`,
          [`NX-01 test item ${i} (${suffix})`, JSON.stringify({ campaign })]
        );
        const wrId = String(wrRes.rows[0].id);
        wrIds.push(wrId);
        await pgPool.query(
          `INSERT INTO resolution.request_role_eligibility (request_id, role)
           VALUES ($1::uuid, 'engineer')`,
          [wrId]
        );
      }

      // Two concurrent clients racing on the exact same idempotencyKey against 2 available WorkRequests
      const callInput = {
        role: 'engineer',
        scope,
        channel: 'workrequest',
        holderSessionId: holder,
        campaign,
        leaseId,
        consumeRoleLease: true,
        idempotencyKey: idemKey,
      };
      const [r1, r2] = await Promise.all([
        dispenseWorkRequest(pgPool, callInput),
        dispenseWorkRequest(pgPool, callInput),
      ]);

      expect(r1.status).toBe(200);
      expect(r2.status).toBe(200);
      expect(r1.body.dispensed).toBe(true);
      expect(r2.body.dispensed).toBe(true);
      expect(r1.body.claim.claimId).toBe(r2.body.claim.claimId);
      expect(r1.body.workRequest.id).toBe(r2.body.workRequest.id);
      expect([r1.body.authorityReceipt.replayed, r2.body.authorityReceipt.replayed].sort()).toEqual([false, true]);

      // Cold-cache / post-restart retry replays committed response without second claim or debit
      clearDispenseIdempotencyCache();
      const r3 = await dispenseWorkRequest(pgPool, callInput);
      expect(r3.status).toBe(200);
      expect(r3.body.claim.claimId).toBe(r1.body.claim.claimId);
      expect(r3.body.authorityReceipt.replayed).toBe(true);

      // Reusing same key with different scope refuses with 409 SCOPE_MISMATCH
      const rConflict = await dispenseWorkRequest(pgPool, { ...callInput, scope: `${scope}-other` });
      expect(rConflict.status).toBe(409);
      expect(rConflict.body.code).toBe('SCOPE_MISMATCH');

      // Verify DB ground truth: exactly 1 claim and consumed_units = 1
      const claimCount = await pgPool.query(
        'SELECT count(*)::int AS cnt FROM resolution.work_request_claim WHERE request_id = ANY($1::uuid[])',
        [wrIds]
      );
      const leaseCheck = await pgPool.query(
        'SELECT consumed_units FROM tackle.role_leases WHERE id = $1::uuid',
        [leaseId]
      );
      expect(claimCount.rows[0].cnt).toBe(1);
      expect(Number(leaseCheck.rows[0].consumed_units)).toBe(1);
    } finally {
      await pgPool.query(
        'DELETE FROM resolution.work_request_dispense_idempotency WHERE idempotency_key = $1',
        [idemKey]
      ).catch(() => {});
      if (wrIds.length > 0) {
        await pgPool.query(
          'DELETE FROM resolution.work_request_claim WHERE request_id = ANY($1::uuid[])',
          [wrIds]
        ).catch(() => {});
        await pgPool.query(
          'DELETE FROM resolution.request_role_eligibility WHERE request_id = ANY($1::uuid[])',
          [wrIds]
        ).catch(() => {});
        await pgPool.query(
          'DELETE FROM resolution.work_request WHERE id = ANY($1::uuid[])',
          [wrIds]
        ).catch(() => {});
      }
      if (leaseId) {
        await pgPool.query('DELETE FROM tackle.role_leases WHERE id = $1::uuid', [leaseId]).catch(() => {});
      }
      await pgPool.end();
    }
  });
});
