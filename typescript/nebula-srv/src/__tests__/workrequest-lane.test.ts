/**
 * workrequest-lane.test.ts — HTTP contract for the WorkRequest lane's typed
 * outcome and one linked follow-up.
 *
 * The SQL authority is faked here; these tests pin the route shape, the exact
 * function arguments, and the status mapping the CLI and lane depend on.
 */
import { afterEach, beforeEach, describe, expect, it } from 'vitest';
import express from 'express';
import type { Server } from 'http';
import { createRoutes } from '../routes';

const REQUEST_ID = '11111111-1111-4111-8111-111111111111';
const CLAIM_ID = '22222222-2222-4222-8222-222222222222';
const OUTCOME_ID = '33333333-3333-4333-8333-333333333333';
const FOLLOWUP_ID = '44444444-4444-4444-8444-444444444444';

class FakeDb {
  calls: { sql: string; values: any[] }[] = [];
  outcomeResult: any = { rows: [{ outcome_id: OUTCOME_ID, followup_id: FOLLOWUP_ID }] };
  followupResult: any = { rows: [{ followup_id: FOLLOWUP_ID }] };
  outcomeError: string | null = null;
  followupError: string | null = null;

  async query(sql: string, values: any[] = []): Promise<any> {
    const s = sql.replace(/\s+/g, ' ').trim();
    this.calls.push({ sql: s, values });
    if (s.includes('work_request_outcome_record_with_followup')) {
      if (this.outcomeError) throw new Error(this.outcomeError);
      return this.outcomeResult;
    }
    if (s.includes('work_request_followup_create')) {
      if (this.followupError) throw new Error(this.followupError);
      return this.followupResult;
    }
    return { rows: [] };
  }
}

let db: FakeDb;
let server: Server;
let base: string;

beforeEach(async () => {
  db = new FakeDb();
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

async function post(path: string, body: unknown) {
  const response = await fetch(`${base}${path}`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
  });
  return { response, body: (await response.json()) as any };
}

describe('POST /api/work-requests/:id/outcome', () => {
  it('records a typed outcome through the SQL authority', async () => {
    const { response, body } = await post(`/work-requests/${REQUEST_ID}/outcome`, {
      claim_id: CLAIM_ID,
      harness_job_id: 'job-abc',
      role: 'devops',
      outcome_type: 'completed',
      summary: 'Parity check completed: 0 mismatches.',
      evidence: { matched: 12, mismatched: 0 },
      suggested_role: 'devops',
    });

    expect(response.status).toBe(201);
    expect(body).toEqual({ outcome_id: OUTCOME_ID, followup_id: FOLLOWUP_ID });
    expect(db.calls).toHaveLength(1);
    expect(db.calls[0].sql).toContain('resolution.work_request_outcome_record_with_followup');
    expect(db.calls[0].values).toEqual([
      REQUEST_ID,
      CLAIM_ID,
      'job-abc',
      'devops',
      'completed',
      'Parity check completed: 0 mismatches.',
      { matched: 12, mismatched: 0 },
      'devops',
    ]);
  });

  it('passes suggested_role to the single atomic SQL operation', async () => {
    const { response, body } = await post(`/work-requests/${REQUEST_ID}/outcome`, {
      claim_id: CLAIM_ID,
      harness_job_id: 'job-abc',
      role: 'builder',
      outcome_type: 'completed',
      summary: 'Builder work finished.',
      suggested_role: 'reviewer',
    });

    expect(response.status).toBe(201);
    expect(body).toEqual({ outcome_id: OUTCOME_ID, followup_id: FOLLOWUP_ID });
    expect(db.calls).toHaveLength(1);
    expect(db.calls[0].sql).toContain('resolution.work_request_outcome_record_with_followup');
    expect(db.calls[0].values[3]).toBe('builder');
    expect(db.calls[0].values[7]).toBe('reviewer');
  });

  it('does not return a follow-up for a blocked outcome', async () => {
    db.outcomeResult = { rows: [{ outcome_id: OUTCOME_ID, followup_id: null }] };

    const { response, body } = await post(`/work-requests/${REQUEST_ID}/outcome`, {
      claim_id: CLAIM_ID,
      harness_job_id: 'job-abc',
      role: 'devops',
      outcome_type: 'blocked',
      summary: 'Waiting for a decision.',
      suggested_role: 'architect',
    });

    expect(response.status).toBe(201);
    expect(body).toEqual({ outcome_id: OUTCOME_ID });
    expect(db.calls).toHaveLength(1);
    expect(db.calls[0].sql).toContain('resolution.work_request_outcome_record_with_followup');
    expect(db.calls[0].values[4]).toBe('blocked');
  });

  it('does not return a follow-up for a failed outcome', async () => {
    db.outcomeResult = { rows: [{ outcome_id: OUTCOME_ID, followup_id: null }] };

    const { response, body } = await post(`/work-requests/${REQUEST_ID}/outcome`, {
      claim_id: CLAIM_ID,
      harness_job_id: 'job-abc',
      role: 'devops',
      outcome_type: 'failed',
      summary: 'Attempt failed.',
    });

    expect(response.status).toBe(201);
    expect(body).toEqual({ outcome_id: OUTCOME_ID });
    expect(db.calls).toHaveLength(1);
    expect(db.calls[0].values[4]).toBe('failed');
  });

  it('maps outcome_exists to 409', async () => {
    db.outcomeError = 'work_request_outcome_record: outcome_exists';

    const { response, body } = await post(`/work-requests/${REQUEST_ID}/outcome`, {
      claim_id: CLAIM_ID,
      harness_job_id: 'job-abc',
      role: 'devops',
      outcome_type: 'completed',
      summary: 'done',
    });

    expect(response.status).toBe(409);
    expect(body.code).toBe('outcome_exists');
  });

  it('maps a follow-up validation error from the atomic SQL operation to 422', async () => {
    db.outcomeError = 'work_request_followup_create: role_unknown';

    const { response, body } = await post(`/work-requests/${REQUEST_ID}/outcome`, {
      claim_id: CLAIM_ID,
      harness_job_id: 'job-abc',
      role: 'devops',
      outcome_type: 'completed',
      summary: 'done',
      suggested_role: 'not-a-role',
    });

    expect(response.status).toBe(422);
    expect(body.code).toBe('role_unknown');
  });

  it('maps a claim/job mismatch to 409', async () => {
    db.outcomeError = 'work_request_outcome_record: job_mismatch';

    const { response, body } = await post(`/work-requests/${REQUEST_ID}/outcome`, {
      claim_id: CLAIM_ID,
      harness_job_id: 'wrong-job',
      role: 'devops',
      outcome_type: 'completed',
      summary: 'done',
    });

    expect(response.status).toBe(409);
    expect(body.code).toBe('job_mismatch');
  });

  it('rejects a malformed request id before querying', async () => {
    const { response, body } = await post('/work-requests/not-a-uuid/outcome', {
      claim_id: CLAIM_ID,
      harness_job_id: 'job-abc',
      role: 'devops',
      outcome_type: 'completed',
      summary: 'done',
    });

    expect(response.status).toBe(422);
    expect(body.error).toBe('invalid_request_id');
    expect(db.calls).toHaveLength(0);
  });

  it('rejects a missing summary before querying', async () => {
    const { response, body } = await post(`/work-requests/${REQUEST_ID}/outcome`, {
      claim_id: CLAIM_ID,
      harness_job_id: 'job-abc',
      role: 'devops',
      outcome_type: 'completed',
    });

    expect(response.status).toBe(422);
    expect(body.error).toBe('summary is required');
    expect(db.calls).toHaveLength(0);
  });
});

describe('POST /api/work-requests/follow-ups', () => {
  it('creates one linked follow-up through the SQL authority', async () => {
    const { response, body } = await post('/work-requests/follow-ups', {
      outcome_id: OUTCOME_ID,
      title: 'Follow-up: fix the parity mismatch',
      description: 'Investigate the one mismatched payload.',
      role: 'devops',
      request_kind: 'attestation',
      acceptance_criteria: ['Name the mismatch', 'Record evidence'],
      created_by: 'workrequest-lane',
    });

    expect(response.status).toBe(201);
    expect(body).toEqual({ request_id: FOLLOWUP_ID, followup_id: FOLLOWUP_ID });
    expect(db.calls).toHaveLength(1);
    expect(db.calls[0].sql).toContain('resolution.work_request_followup_create');
    expect(db.calls[0].values).toEqual([
      OUTCOME_ID,
      'Follow-up: fix the parity mismatch',
      'Investigate the one mismatched payload.',
      'devops',
      'attestation',
      JSON.stringify(['Name the mismatch', 'Record evidence']),
      'workrequest-lane',
    ]);
  });

  it('maps a duplicate follow-up to 409 followup_exists', async () => {
    db.followupError = 'work_request_followup_create: followup_exists';

    const { response, body } = await post('/work-requests/follow-ups', {
      outcome_id: OUTCOME_ID,
      title: 'Follow-up',
      description: 'Description',
      role: 'devops',
      request_kind: 'attestation',
      created_by: 'workrequest-lane',
    });

    expect(response.status).toBe(409);
    expect(body.code).toBe('followup_exists');
  });

  it('maps an unsettled source to 409', async () => {
    db.followupError = 'work_request_followup_create: source_not_settled';

    const { response, body } = await post('/work-requests/follow-ups', {
      outcome_id: OUTCOME_ID,
      title: 'Follow-up',
      description: 'Description',
      role: 'devops',
      request_kind: 'attestation',
      created_by: 'workrequest-lane',
    });

    expect(response.status).toBe(409);
    expect(body.code).toBe('source_not_settled');
  });

  it('rejects non-array acceptance criteria before querying', async () => {
    const { response, body } = await post('/work-requests/follow-ups', {
      outcome_id: OUTCOME_ID,
      title: 'Follow-up',
      description: 'Description',
      role: 'devops',
      request_kind: 'attestation',
      acceptance_criteria: 'not-an-array',
      created_by: 'workrequest-lane',
    });

    expect(response.status).toBe(422);
    expect(body.error).toBe('invalid_acceptance_criteria');
    expect(db.calls).toHaveLength(0);
  });
});
