#!/usr/bin/env npx tsx
/**
 * Provenance lifecycle: create -> expire -> recreate, with an append-only
 * history.
 *
 * DELETE /api/artifact-provenance/:id expires the link; it does not remove the
 * row, and a later write must NOT revive that row. Each closed interval is
 * history: the re-create opens a NEW active row while the closed row keeps the
 * exact valid_from / valid_until it recorded at expiry.
 *
 * Observable outcome this test requires:
 *
 *   1. create:   one active row for the pair (valid_until at the sentinel),
 *                returned by the VIEW;
 *   2. expire:   DELETE returns {expired: true}; the same row is still there,
 *                valid_until closed, and the VIEW stops returning it;
 *   3. recreate: POSTing the same pair returns a DIFFERENT row id and the pair
 *                now holds TWO rows: the original, re-read after the recreate
 *                and still carrying the exact valid_from / valid_until it had
 *                right after the expiry, plus a new active row with a later
 *                valid_from. The VIEW exposes only the active one.
 *   4. post-while-active: a third POST refreshes the active row in place (no
 *                third row, same id).
 *
 * The pair is unique per run, so the test cannot collide with a real link.
 *
 * Runs in the service-test-gates workflow against the throwaway database and a
 * live nebula-srv, which applies the pending migrations (073 scopes the pair
 * uniqueness to active rows). Requires PG_DB_NAME to name that database:
 * pointed at the wrong database the assertions would be meaningless (and the
 * fixtures would touch real data), so it refuses to run without it.
 *
 * Usage:
 *   NEBULA_TEST_BASE=http://localhost:3199 \
 *   PG_HOST=127.0.0.1 PG_DB_NAME=<throwaway db> PG_USER=pguser PG_PASSWORD=... \
 *   npx tsx tests/provenance-expire-recreate.test.ts
 */

import * as http from 'http';
import { randomUUID } from 'crypto';
import { Pool } from 'pg';

const BASE = process.env.NEBULA_TEST_BASE || 'http://localhost:3101';
const DB_NAME = process.env.PG_DB_NAME || '';

const SENTINEL = Date.UTC(9999, 11, 31);
/** Epoch ms for a pg timestamptz (Date) or an ISO string; String(Date) drops ms. */
const ms = (v: unknown): number => (v instanceof Date ? v.getTime() : Date.parse(String(v)));

let failures = 0;
function check(cond: boolean, label: string, detail?: unknown): void {
  if (cond) {
    console.log(`ok - ${label}`);
  } else {
    failures += 1;
    console.error(`FAIL - ${label}${detail === undefined ? '' : `: ${JSON.stringify(detail)}`}`);
  }
}

function httpReq(method: string, reqPath: string, body?: unknown): Promise<{ status: number; body: any }> {
  return new Promise((resolve, reject) => {
    const url = new URL(reqPath, BASE);
    const payload = body === undefined ? undefined : JSON.stringify(body);
    const req = http.request(
      {
        hostname: url.hostname,
        port: url.port,
        path: url.pathname + url.search,
        method,
        headers: payload
          ? { 'Content-Type': 'application/json', 'Content-Length': String(Buffer.byteLength(payload)) }
          : {},
      },
      (res) => {
        let data = '';
        res.on('data', (chunk) => (data += chunk));
        res.on('end', () => {
          let parsed: any = null;
          try {
            parsed = data ? JSON.parse(data) : null;
          } catch {
            parsed = data;
          }
          resolve({ status: res.statusCode || 0, body: parsed });
        });
      },
    );
    req.on('error', reject);
    if (payload) req.write(payload);
    req.end();
  });
}

interface Interval {
  id: string;
  valid_from: Date;
  valid_until: Date;
}

async function main(): Promise<void> {
  if (!DB_NAME) {
    console.error('FAIL: set PG_DB_NAME to the throwaway database this server runs against (refusing to guess)');
    process.exit(2);
  }

  const pool = new Pool({
    host: process.env.PG_HOST || 'localhost',
    port: parseInt(process.env.PG_PORT || '5432', 10),
    user: process.env.PG_USER || 'pguser',
    password: process.env.PG_PASSWORD,
    database: DB_NAME,
    options: '-c search_path=nebula',
  });

  const pair = {
    subjectType: 'artifact',
    subjectId: randomUUID(),
    sourceType: 'artifact',
    sourceId: randomUUID(),
    relationship: 'derived_from',
    metadata: { probe: 'provenance-expire-recreate' },
  };

  const PAIR_WHERE = `subject_type = $1 AND subject_id = $2 AND source_type = $3
                      AND source_id = $4 AND relationship = $5`;
  const pairParams = [pair.subjectType, pair.subjectId, pair.sourceType, pair.sourceId, pair.relationship];

  const intervals = async (): Promise<Interval[]> =>
    (
      await pool.query(
        `select id, valid_from, valid_until from nebula.artifact_provenance_history
          where ${PAIR_WHERE} order by valid_from`,
        pairParams,
      )
    ).rows as Interval[];

  let activeId: string | undefined;

  try {
    // 1. create
    const created = await httpReq('POST', '/api/artifact-provenance', pair);
    activeId = created.body?.id;
    check(created.status === 201, 'create returns 201', created);

    const afterCreate = await intervals();
    check(afterCreate.length === 1, 'create leaves exactly one row for the pair', afterCreate.length);
    check(!!activeId && afterCreate[0]?.id === activeId, 'create returns the row it inserted', {
      id: activeId,
      rows: afterCreate.map((r) => r.id),
    });
    check(
      Date.parse(String(afterCreate[0]?.valid_until)) === SENTINEL,
      'the new link is open (valid_until at the sentinel)',
      afterCreate[0]?.valid_until,
    );

    const viewAfterCreate = await httpReq('GET', `/api/artifact-provenance/${activeId}`);
    check(viewAfterCreate.status === 200, 'the VIEW returns the new link', viewAfterCreate.status);

    // 2. expire
    const expired = await httpReq('DELETE', `/api/artifact-provenance/${activeId}`);
    check(expired.status === 200, 'expire returns 200', expired);
    check(expired.body?.expired === true, 'DELETE reports {expired: true}', expired.body);

    const afterExpire = await intervals();
    check(afterExpire.length === 1, 'expire keeps the row (lineage survives)', afterExpire.length);
    const closed = afterExpire[0];
    check(closed?.id === activeId, 'expire acts on the same row identity', {
      before: activeId,
      after: closed?.id,
    });
    check(!!closed && ms(closed.valid_until) < Date.now(), 'expire closes valid_until', closed?.valid_until);
    check(
      !!closed && ms(closed.valid_until) > ms(closed.valid_from),
      'the closed interval is a real interval',
      { from: closed?.valid_from, to: closed?.valid_until },
    );

    const viewAfterExpire = await httpReq('GET', `/api/artifact-provenance/${activeId}`);
    check(viewAfterExpire.status === 404, 'the VIEW hides the expired link', viewAfterExpire.status);

    const secondExpire = await httpReq('DELETE', `/api/artifact-provenance/${activeId}`);
    check(secondExpire.status === 404, 'a second expire reports not-found', secondExpire.status);

    // The exact values later writes must not touch.
    const recordedFrom = closed!.valid_from.toISOString();
    const recordedUntil = closed!.valid_until.toISOString();

    // 3. recreate
    const recreated = await httpReq('POST', '/api/artifact-provenance', pair);
    check(recreated.status === 201, 'recreate returns 201', recreated);
    check(
      typeof recreated.body?.id === 'string' && recreated.body.id !== activeId,
      'recreate opens a NEW row rather than reviving the closed one',
      { closed: activeId, recreated: recreated.body?.id },
    );

    const afterRecreate = await intervals();
    check(afterRecreate.length === 2, 'the pair now holds two intervals (one closed, one active)', afterRecreate.length);

    // The whole point: re-read the original row AFTER the recreate.
    const originalRow = (
      await pool.query(
        'select id, valid_from, valid_until from nebula.artifact_provenance_history where id = $1',
        [activeId],
      )
    ).rows[0] as Interval | undefined;
    check(!!originalRow, 'the original row is still present after the recreate', originalRow?.id);
    check(
      originalRow?.valid_from?.toISOString() === recordedFrom,
      'the original valid_from is exactly as recorded at expiry',
      { recorded: recordedFrom, now: originalRow?.valid_from },
    );
    check(
      originalRow?.valid_until?.toISOString() === recordedUntil,
      'the original valid_until is exactly as recorded at expiry',
      { recorded: recordedUntil, now: originalRow?.valid_until },
    );

    const newRow = afterRecreate.find((r) => r.id === recreated.body?.id);
    check(!!newRow, 'the new interval is visible in the base table', recreated.body?.id);
    check(
      !!newRow && ms(newRow.valid_from) >= Date.parse(recordedUntil),
      'the new interval starts at or after the close of the old one',
      { oldUntil: recordedUntil, newFrom: newRow?.valid_from },
    );
    const strictlyLater = await pool.query(
      `select count(*)::int n from nebula.artifact_provenance_history
        where id = $1 and valid_from > $2::timestamptz`,
      [recreated.body.id, recordedUntil],
    );
    check(
      strictlyLater.rows[0]?.n === 1,
      'the new interval starts strictly after the closed one (database precision)',
      { newId: recreated.body.id, oldUntil: recordedUntil },
    );
    check(
      ms(newRow?.valid_until) === SENTINEL,
      'the new interval is the active one',
      newRow?.valid_until,
    );

    const activeRows = await pool.query(
      `select count(*)::int n from nebula.artifact_provenance_history
        where ${PAIR_WHERE} and valid_until = '9999-12-31 00:00:00+00'::timestamptz`,
      pairParams,
    );
    check(activeRows.rows[0]?.n === 1, 'exactly one active row exists for the pair', activeRows.rows[0]?.n);

    const viewActive = await pool.query(
      `select count(*)::int n from nebula.artifact_provenance where ${PAIR_WHERE}`,
      pairParams,
    );
    check(viewActive.rows[0]?.n === 1, 'the VIEW exposes exactly the active interval', viewActive.rows[0]?.n);

    check(
      (await httpReq('GET', `/api/artifact-provenance/${activeId}`)).status === 404,
      'the VIEW still hides the closed interval',
    );
    check(
      (await httpReq('GET', `/api/artifact-provenance/${recreated.body.id}`)).status === 200,
      'the VIEW returns the active interval',
    );

    // 4. post while active refreshes in place
    const refreshed = await httpReq('POST', '/api/artifact-provenance', { ...pair, metadata: { probe: 'refresh' } });
    check(refreshed.status === 201, 'posting while active returns 201', refreshed);
    check(refreshed.body?.id === recreated.body.id, 'posting while active refreshes the same row', {
      first: recreated.body.id,
      refreshed: refreshed.body?.id,
    });
    check((await intervals()).length === 2, 'posting while active adds no row', (await intervals()).length);

    // cleanup: expire the active row; both intervals remain as history.
    const cleanup = await httpReq('DELETE', `/api/artifact-provenance/${recreated.body.id}`);
    check(cleanup.status === 200, 'cleanup expires the fixture', cleanup.status);

    const finalRows = await intervals();
    check(finalRows.length === 2, 'both intervals survive as history', finalRows.length);
    check(
      finalRows.every((r) => ms(r.valid_until) < Date.now()),
      'no fixture is left active',
      finalRows.map((r) => r.valid_until),
    );
  } finally {
    if (activeId) {
      // A failed run must not leave a live fixture behind.
      const rows = await intervals().catch(() => [] as Interval[]);
      for (const row of rows) {
        await httpReq('DELETE', `/api/artifact-provenance/${row.id}`).catch(() => undefined);
      }
    }
    await pool.end();
  }

  if (failures > 0) {
    console.error(`\n${failures} check(s) failed`);
    process.exit(1);
  }
  console.log('\nprovenance create/expire/recreate: all checks passed');
}

main().catch((err) => {
  console.error('FAIL - test threw:', err);
  process.exit(1);
});
