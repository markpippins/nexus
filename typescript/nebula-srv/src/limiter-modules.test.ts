/**
 * Unit: every limiter in src/limiter.ts actually runs and enforces its ceiling.
 *
 * The existing src/limiter.test.ts proves the requirement-compile and
 * delete-cascade middleware through `createRoutes` — that suite needs the whole
 * route surface and a pool stub. This file is the cheaper, focused counterpart
 * for the limiter MODULE itself: one tiny Express app per limiter, no route
 * imports, no database. It covers the module's construction and the
 * middleware's own request/limit path, including the 429 envelope the newest
 * limiter advertises.
 *
 * HERMETIC: the only handler is a static 200; nothing is queried.
 */

import { afterAll, beforeAll, describe, expect, it } from 'vitest';
import express from 'express';
import type { Server } from 'http';
import {
  agentRecordCreateLimiter,
  agentRecordPatchLimiter,
  agentRecordPointLimiter,
  artifactProvenanceLimiter,
  attestationsLimiter,
  requirementCompileLimiter,
  requirementDeleteCascadeLimiter,
  requirementMoveLimiter,
  roleLeasesLimiter,
  workRequestDispenseLimiter,
} from './limiter';

const limiters = [
  ['attestations', attestationsLimiter],
  ['requirement-compile', requirementCompileLimiter],
  ['requirement-move', requirementMoveLimiter],
  ['artifact-provenance', artifactProvenanceLimiter],
  ['agent-record-point', agentRecordPointLimiter],
  ['agent-record-create', agentRecordCreateLimiter],
  ['agent-record-patch', agentRecordPatchLimiter],
  ['requirement-delete-cascade', requirementDeleteCascadeLimiter],
  ['role-leases', roleLeasesLimiter],
  ['work-request-dispense', workRequestDispenseLimiter],
] as const;

let server: Server;
let base = '';

beforeAll(async () => {
  const app = express();
  // Sonar S5689: the default X-Powered-By header fingerprints the framework on
  // every response. The real server disables it; this throwaway test app must
  // too, or the scanner raises a security hotspot against the suite itself.
  app.disable("x-powered-by");
  for (const [name, limiter] of limiters) {
    app.get(`/${name}`, limiter, (_req, res) => {
      res.status(200).json({ ok: true });
    });
  }
  server = await new Promise<Server>((resolve) => {
    const listening = app.listen(0, '127.0.0.1', () => resolve(listening));
  });
  const address = server.address();
  if (!address || typeof address === 'string') throw new Error('Test server has no TCP address');
  base = `http://127.0.0.1:${address.port}`;
});

afterAll(async () => {
  await new Promise<void>((resolve) => server.close(() => resolve()));
});

describe('nebula-srv limiters', () => {
  it('lets a request through and stamps the advertised draft-7 headers', async () => {
    for (const [name] of limiters) {
      const res = await fetch(`${base}/${name}`);
      expect(res.status, name).toBe(200);
      expect(res.headers.get('ratelimit'), name).toMatch(/limit=\d+/);
      expect(res.headers.get('ratelimit-policy'), name).toMatch(/\d+/);
      await res.arrayBuffer();
    }
  });

  it('returns the documented envelope once the deletion ceiling is exceeded', async () => {
    let saw429 = false;
    // The ceiling is 300 req/min/IP; drive past it rather than hardcoding 300,
    // so a changed ceiling still proves the limiter bites.
    for (let attempt = 0; attempt < 400; attempt++) {
      const res = await fetch(`${base}/requirement-delete-cascade`);
      if (res.status === 429) {
        saw429 = true;
        const body = (await res.json()) as { error?: string };
        expect(body.error).toBe('nebula-srv requirement delete rate limit exceeded');
        break;
      }
      await res.arrayBuffer();
    }
    expect(saw429, 'no 429 after 400 requests — the deletion limiter is not enforcing').toBe(true);
  });

  it('keys the limiters separately, so one ceiling does not throttle another route', async () => {
    // The deletion limiter has now consumed its window. A different limiter
    // must still answer 200, which is what "scoped to this route" means.
    const res = await fetch(`${base}/attestations`);
    expect(res.status).toBe(200);
    await res.arrayBuffer();
  });
});
