import express from 'express';
import type { Pool } from 'pg';
import type { Server } from 'node:http';
import { afterAll, beforeAll, beforeEach, describe, expect, it, vi } from 'vitest';
import { createRoutes } from './routes';
import { nativeWorkRequestLimiter } from './limiter';

const id = '02c2e399-b3d2-4b4c-8d2a-9c855ea743bd';
const list = '/api/resolution/work-requests';
const feed = '/api/feed?kind=relic-wr-reducer-board';
const query = vi.fn();
let server: Server;
let origin: string;

beforeAll(async () => {
  const app = express();
  app.disable('x-powered-by');
  app.use('/api', createRoutes({ query } as unknown as Pool));
  await new Promise<void>((resolve, reject) => {
    server = app.listen(0, '127.0.0.1', () => resolve());
    server.once('error', reject);
  });
  const address = server.address();
  if (!address || typeof address === 'string') throw new Error('No test listener');
  origin = 'http://127.0.0.1:' + address.port;
});
afterAll(() => { server.close(); });
beforeEach(() => { query.mockReset(); });

async function get(path: string, status = 200): Promise<any> {
  const response = await fetch(origin + path);
  expect(response.status).toBe(status);
  if (status === 200) expect(response.headers.get('cache-control')).toBe('no-store');
  return response.json();
}

describe('native WorkRequest reads', () => {
  it('uses the same page and lookahead for a bounded feed and native list', async () => {
    const first = { id, title: 'Subject', businessStatus: 'DRAFT', eligibleRoles: ['planner'] };
    query.mockResolvedValue({ rows: [first, { id: 'lookahead' }] });
    expect(await get(list + '?limit=1&offset=2')).toEqual({
      items: [first], limit: 1, offset: 2, hasMore: true,
    });
    const page = await get(feed + '&limit=1&offset=2');
    expect(page.items[0].requests).toEqual([
      { id, title: 'Subject', status: 'pending', currentStep: 'planner', steps: [] },
    ]);
    expect(page.items[0].title).toContain('offset 2');
    expect(query.mock.calls[0][1]).toEqual([null, 2, 2]);
    expect(query.mock.calls[1]).toEqual(query.mock.calls[0]);
    const sql = query.mock.calls[0][0];
    expect(sql).toContain('w.legacy_id IS NULL');
    expect(sql).toContain('w.created_at DESC, w.id DESC');
    expect(sql).toContain('resolution.work_request_waiting_for_help');
    expect(sql).not.toContain('nebula.work_requests');
  });

  it('keeps empty live data distinct from a read failure', async () => {
    query.mockResolvedValue({ rows: [] });
    const result = await get(feed);
    expect(result).toMatchObject({
      envelope: 'live', kind: 'relic-wr-reducer-board', hasMore: false,
      items: [{ envelope: 'live', selection: null, title: 'WorkRequests', requests: [] }],
    });
    expect(new Date(result.fetchedAt).toISOString()).toEqual(result.fetchedAt);
    await get(list + '/' + id, 404);
  });

  it('uses dependency truth and settlement independently from the latest job exit', async () => {
    const rows = [
      { businessStatus: 'APPROVED', waitingForHelp: true, hasOpenBlocker: false },
      { businessStatus: 'APPROVED', hasOpenBlocker: true },
      { businessStatus: 'APPROVED', outcomeType: 'blocked', eligibleRoles: [] },
      { businessStatus: 'DISPATCHED', claimRole: 'reviewer' },
      { businessStatus: 'COMPLETED', jobState: 'timed_out' },
      { businessStatus: 'CANCELLED' },
    ].map((state, i) => ({ id: String(i), title: 'Subject', ...state, jobId: 'internal' }));
    query.mockResolvedValue({ rows });
    const { items: [{ requests }] } = await get(feed);
    expect(requests.map((r: { status: string }) => r.status)).toEqual([
      'blocked', 'blocked', 'pending', 'in_progress', 'completed', 'failed',
    ]);
    expect(requests[0].currentStep).toBe('awaiting assistance');
    expect(requests[0]).not.toHaveProperty('jobId');
    expect(requests[4].progress).toBe(1);
    expect(requests[5].errorState).toBe('CANCELLED');
  });

  it('returns linked dispositions and truncates both histories explicitly', async () => {
    const attempt = { claimId: 'c', disposition: 'resolved', jobState: 'timed_out' };
    const link = { type: 'blocked_by', resolved: true };
    query.mockResolvedValue({ rows: [{ id, attempts: Array(101).fill(attempt), links: [link] }] });
    const row = await get(list + '/' + id);
    expect(row).toMatchObject({ id, links: [link], moreLinks: false, moreAttempts: true });
    expect(row.attempts).toHaveLength(100);
    expect(row.attempts[0]).toEqual(attempt);
    expect(query).toHaveBeenCalledOnce();
    expect(query.mock.calls[0][1]).toEqual([id, 1, 0]);
    expect(query.mock.calls[0][0]).toContain('resolution.work_request_assistance_answer');
    expect(query.mock.calls[0][0]).not.toMatch(/stdout|stderr|prompt_file/);
  });

  it.each(['?offset=-1', '?offset=2147483648', '?limit=0', '?limit=101', '?limit=2x',
    '?limit=1&limit=2', '/bad-uuid'])('rejects %s before querying', async suffix => {
    await get(list + suffix, 400);
    expect(query).not.toHaveBeenCalled();
  });

  it('rejects unknown kinds without querying', async () => {
    expect(await get('/api/feed?kind=other', 400)).toHaveProperty('code', 'UNKNOWN_FEED_KIND');
    expect(query).not.toHaveBeenCalled();
  });

  it.each([list, feed, list + '/' + id])('fails closed on %s without leaking DB details', async path => {
    query.mockRejectedValue(new Error('private database failure'));
    expect(await get(path, 503)).toEqual({ error: 'WorkRequest read unavailable' });
  });
});

it('shares a read budget across list, detail and feed before reaching the pool', async () => {
  nativeWorkRequestLimiter.resetKey('127.0.0.1');
  try {
    query.mockResolvedValue({ rows: [] });
    for (let i = 0; i < 300; i++) {
      await get(i % 2 === 0 ? feed : list);
    }
    for (const path of [list + '/' + id, feed, list]) {
      expect(await get(path, 429)).toEqual({ error: 'WorkRequest read rate limit exceeded' });
    }
    expect(query).toHaveBeenCalledTimes(300);
  } finally {
    nativeWorkRequestLimiter.resetKey('127.0.0.1');
  }
}, 20000);
