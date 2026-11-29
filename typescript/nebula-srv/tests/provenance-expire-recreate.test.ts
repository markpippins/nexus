#!/usr/bin/env npx tsx
/**
 * Provenance lifecycle: create -> expire -> recreate.
 *
 * DELETE /api/artifact-provenance/:id expires the link; it does not remove the
 * row. The row is the lineage record (which source artifact a derived object
 * came from, and when that link held), so the observable outcome must be:
 *
 *   1. create:   the row exists in `artifact_provenance_history` with
 *                valid_until at the sentinel and is returned by the VIEW;
 *   2. expire:   DELETE returns {expired: true}, the SAME row is still there
 *                with valid_until closed (the [valid_from, valid_until)
 *                interval is recorded) and the VIEW stops returning it;
 *   3. recreate: POSTing the same pair revives that same row — same id, same
 *                original valid_from — rather than deleting and minting a new
 *                lineage; the VIEW returns it again.
 *
 * The pair is unique per run, so the test cannot collide with a real link.
 *
 * Runs in the service-test-gates workflow against the throwaway database and a
 * live nebula-srv. Requires PG_DB_NAME to name that database: pointed at the
 * wrong database the assertions would be meaningless (and the fixtures would
 * touch real data), so it refuses to run without it.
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

  let id: string | undefined;

  try {
    // 1. create
    const created = await httpReq('POST', '/api/artifact-provenance', pair);
    id = created.body?.id;
    check(created.status === 201, 'create returns 201', created);
    check(typeof id === 'string' && id.length > 0, 'create returns a row id', created.body);

    const rowAfterCreate = await pool.query(
      'select id, valid_from, valid_until from nebula.artifact_provenance_history where id = $1',
      [id],
    );
    check(rowAfterCreate.rowCount === 1, 'create writes one base-table row', rowAfterCreate.rowCount);
    const originalValidFrom = rowAfterCreate.rows[0]?.valid_from as Date | undefined;
    check(
      !!originalValidFrom && (originalValidFrom as any) instanceof Date,
      'base-table row carries valid_from',
      originalValidFrom,
    );
    check(
      Date.parse(String(rowAfterCreate.rows[0]?.valid_until)) === SENTINEL,
      'new link is open (valid_until at the sentinel)',
      rowAfterCreate.rows[0]?.valid_until,
    );

    const viewAfterCreate = await httpReq('GET', `/api/artifact-provenance/${id}`);
    check(viewAfterCreate.status === 200, 'the VIEW returns the new link', viewAfterCreate.status);

    // 2. expire
    const expired = await httpReq('DELETE', `/api/artifact-provenance/${id}`);
    check(expired.status === 200, 'expire returns 200', expired);
    check(expired.body?.expired === true, 'DELETE reports {expired: true}', expired.body);

    const rowAfterExpire = await pool.query(
      'select id, valid_from, valid_until from nebula.artifact_provenance_history where id = $1',
      [id],
    );
    check(rowAfterExpire.rowCount === 1, 'expire keeps the base-table row (lineage survives)', rowAfterExpire.rowCount);
    check(
      rowAfterExpire.rows[0]?.id === id,
      'expire acts on the same row identity',
      { before: id, after: rowAfterExpire.rows[0]?.id },
    );
    const expiredAt = rowAfterExpire.rows[0]?.valid_until ? new Date(rowAfterExpire.rows[0].valid_until) : undefined;
    const originalStart = rowAfterExpire.rows[0]?.valid_from ? new Date(rowAfterExpire.rows[0].valid_from) : undefined;
    check(
      !!expiredAt && Date.parse(String(expiredAt)) < Date.now(),
      'expire closes valid_until',
      expiredAt,
    );
    check(
      !!originalStart && !!originalValidFrom && originalStart.getTime() === originalValidFrom.getTime(),
      'expire preserves the original valid_from',
      { before: originalValidFrom, after: originalStart },
    );
    check(
      !!expiredAt && !!originalStart && expiredAt.getTime() > originalStart.getTime(),
      'the original [valid_from, valid_until) interval is recorded',
      { from: originalStart, to: expiredAt },
    );

    const viewAfterExpire = await httpReq('GET', `/api/artifact-provenance/${id}`);
    check(viewAfterExpire.status === 404, 'the VIEW hides the expired link', viewAfterExpire.status);

    const secondExpire = await httpReq('DELETE', `/api/artifact-provenance/${id}`);
    check(secondExpire.status === 404, 'a second expire reports not-found', secondExpire.status);

    // 3. recreate
    const recreated = await httpReq('POST', '/api/artifact-provenance', pair);
    check(recreated.status === 201, 'recreate returns 201', recreated);
    check(recreated.body?.id === id, 'recreate revives the original row, not a new one', {
      original: id,
      recreated: recreated.body?.id,
    });

    const rowAfterRecreate = await pool.query(
      'select id, valid_from, valid_until from nebula.artifact_provenance_history where id = $1',
      [id],
    );
    check(rowAfterRecreate.rowCount === 1, 'recreate does not mint a second row for the pair', rowAfterRecreate.rowCount);
    const startAfterRecreate = rowAfterRecreate.rows[0]?.valid_from
      ? new Date(rowAfterRecreate.rows[0].valid_from)
      : undefined;
    check(
      !!startAfterRecreate && !!originalValidFrom && startAfterRecreate.getTime() === originalValidFrom.getTime(),
      'the original interval start survives expire + recreate',
      { before: originalValidFrom, after: startAfterRecreate },
    );
    check(
      Date.parse(String(rowAfterRecreate.rows[0]?.valid_until)) === SENTINEL,
      'recreate reopens the link',
      rowAfterRecreate.rows[0]?.valid_until,
    );

    const viewAfterRecreate = await httpReq('GET', `/api/artifact-provenance/${id}`);
    check(viewAfterRecreate.status === 200, 'the VIEW returns the recreated link', viewAfterRecreate.status);

    // cleanup: expire the fixture; the row stays as an expired lineage record.
    const cleanup = await httpReq('DELETE', `/api/artifact-provenance/${id}`);
    check(cleanup.status === 200, 'cleanup expires the fixture', cleanup.status);
  } finally {
    if (id) {
      // A failed run must not leave a live fixture behind.
      await httpReq('DELETE', `/api/artifact-provenance/${id}`).catch(() => undefined);
    }
    await pool.end();
  }

  if (failures > 0) {
    console.error(`\n${failures} check(s) failed`);
    process.exit(1);
  }
  console.log('\nprovenance expire/recreate: all checks passed');
}

main().catch((err) => {
  console.error('FAIL - test threw:', err);
  process.exit(1);
});
