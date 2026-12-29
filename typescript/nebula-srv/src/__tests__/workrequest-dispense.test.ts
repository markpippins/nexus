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
import { createRoutes } from '../routes';
import { claimIdPrefixOf, recommendedWorktreeFor } from '../workrequest-dispense';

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
});
