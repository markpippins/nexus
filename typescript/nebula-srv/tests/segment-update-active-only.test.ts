#!/usr/bin/env npx tsx
/**
 * Segment updates are active-row only (073 audit decision B, architect 9d13a8de).
 *
 * `nebula.segments` is an INSTEAD OF view over `nebula.segments_history` whose
 * live window is `NOW() >= as_of_dt AND NOW() < expiration_dt`. Its UPDATE
 * trigger closes the current interval and inserts a successor. Before this
 * change a write aimed at a closed segment came back as `null`, which the route
 * reported as 404 — the caller could not tell "missing" from "closed and
 * immutable". The service now throws a explicit closed-interval error.
 *
 * Schema note: migration 003 defines INSTEAD OF triggers on `nebula.segments`
 * (close+insert), but the live database does not carry them — a known drift.
 * There the view is auto-updatable, so an update rewrites the LIVE history row
 * in place; either way the view's window makes a closed interval unreachable.
 * This test asserts the behaviour that matters for the guarantee (closed is
 * refused, open is writable) and not the trigger shape.
 *
 * This test runs inside ONE transaction and ROLLS BACK, so it is repeatable
 * against any database (CI's throwaway database included) and leaves no
 * fixtures behind. It proves:
 *
 *   1. an OPEN segment can be updated; its live interval keeps the same
 *      expiration_dt and now carries the new value;
 *   2. a CLOSED segment is refused with a clear error, and its row is
 *      byte-identical afterwards (title and expiration_dt unchanged);
 *   3. `supersedeSegment()` closes the live interval (the real close column is
 *      `expiration_dt`, not the `valid_until` the old statement named), and a
 *      subsequent update is refused as closed;
 *   4. an unrelated open segment still updates — the guard is not a blanket
 *      freeze.
 *
 * Usage:
 *   PG_HOST=127.0.0.1 PG_DB_NAME=<db> PG_USER=pguser PG_PASSWORD=... \
 *   npx tsx tests/segment-update-active-only.test.ts
 */

import { randomUUID } from 'crypto';
import { Pool, PoolClient } from 'pg';
import {
  supersedeSegment,
  updateSegment,
} from '../src/block-segmentation.service';

const DB_NAME = process.env.PG_DB_NAME || '';
if (!DB_NAME) {
  console.error('PG_DB_NAME is required (this test creates fixtures in a rolled-back transaction)');
  process.exit(2);
}

const pool = new Pool({
  host: process.env.PG_HOST || '127.0.0.1',
  port: parseInt(process.env.PG_PORT || '5432', 10),
  user: process.env.PG_USER || 'pguser',
  password: process.env.PG_PASSWORD || process.env.PG_PASS || 'pgpass',
  database: DB_NAME,
});

let failures = 0;
function check(cond: boolean, label: string, detail?: unknown): void {
  if (cond) {
    console.log(`ok - ${label}`);
  } else {
    failures += 1;
    console.error(`FAIL - ${label}${detail === undefined ? '' : `: ${JSON.stringify(detail)}`}`);
  }
}

const CLOSED_SENTINEL = '9999-12-31 23:59:59+00';

/** Insert a segment history row directly; `open` selects the live interval. */
async function seedSegment(
  client: PoolClient,
  title: string,
  open: boolean,
): Promise<string> {
  const id = randomUUID();
  await client.query(
    `INSERT INTO nebula.segments_history
       (id, conversation_id, snapshot_id, start_block_id, end_block_id,
        start_block_index, end_block_index, segment_type, state, source,
        title, notes_md, created_by, created_at, as_of_dt, expiration_dt)
     VALUES ($1,$2,$3,$4,$5,0,1,'topic','CONFIRMED','USER',$6,NULL,'USER',
             NOW() - interval '2 hours', NOW() - interval '2 hours',
             $7::timestamptz)`,
    [
      id,
      randomUUID(),
      randomUUID(),
      randomUUID(),
      randomUUID(),
      title,
      open ? CLOSED_SENTINEL : new Date(Date.now() - 3600_000).toISOString(),
    ],
  );
  return id;
}

async function main(): Promise<void> {
  const client = await pool.connect();
  try {
    await client.query('BEGIN');

    // 1. Open segment: the update succeeds and the live interval stays live.
    const openId = await seedSegment(client, 'open-original', true);
    const updated = await updateSegment(client as unknown as Pool, openId, {
      title: 'open-edited',
    });
    check(!!updated && updated.id === openId, 'open segment update returns the segment', updated);
    check(updated?.title === 'open-edited', 'open segment carries the new title', updated?.title);

    const { rows: openHistory } = await client.query(
      `SELECT title, expiration_dt FROM nebula.segments_history
        WHERE id = $1 ORDER BY as_of_dt DESC`,
      [openId],
    );
    check(openHistory.length === 1, 'the open segment keeps a single current row', openHistory.length);
    check(openHistory[0]?.title === 'open-edited', 'the live row carries the update', openHistory[0]?.title);
    check(
      openHistory[0]?.expiration_dt.getTime() > Date.now(),
      'the updated interval is still live (expiration_dt untouched)',
    );

    // 2. Closed segment: refused loudly, row byte-identical afterwards.
    const closedId = await seedSegment(client, 'closed-original', false);
    const before = await client.query(
      `SELECT title, expiration_dt FROM nebula.segments_history WHERE id = $1`,
      [closedId],
    );
    let closedErr: Error | null = null;
    try {
      await updateSegment(client as unknown as Pool, closedId, { title: 'closed-edited' });
    } catch (err) {
      closedErr = err as Error;
    }
    check(!!closedErr, 'closed segment update is refused');
    check(
      !!closedErr && /is closed \(expired .*closed intervals are immutable/.test(closedErr.message),
      'the refusal names the closed interval and immutability',
      closedErr?.message,
    );
    const after = await client.query(
      `SELECT title, expiration_dt FROM nebula.segments_history WHERE id = $1`,
      [closedId],
    );
    check(
      after.rows.length === 1 &&
        after.rows[0].title === before.rows[0].title &&
        after.rows[0].expiration_dt.getTime() === before.rows[0].expiration_dt.getTime(),
      'the closed row is unchanged (title and expiration_dt)',
    );

    // 3. Supersede closes the live interval through the real close column, and
    //    the same id is then refused as closed.
    const supersedeId = await seedSegment(client, 'supersede-me', true);
    const superseded = await supersedeSegment(client as unknown as Pool, supersedeId);
    check(superseded.ok === true, 'supersedeSegment closes the live segment');
    let afterSupersedeErr: Error | null = null;
    try {
      await updateSegment(client as unknown as Pool, supersedeId, { title: 'too-late' });
    } catch (err) {
      afterSupersedeErr = err as Error;
    }
    check(!!afterSupersedeErr && /is closed/.test(afterSupersedeErr.message), 'a superseded segment refuses updates');

    // 4. The guard is per-segment: a different open segment still updates.
    const otherOpenId = await seedSegment(client, 'other-open', true);
    const otherUpdated = await updateSegment(client as unknown as Pool, otherOpenId, {
      title: 'other-edited',
    });
    check(
      !!otherUpdated && otherUpdated.title === 'other-edited',
      'an unrelated open segment still updates',
      otherUpdated?.title,
    );
  } finally {
    await client.query('ROLLBACK').catch(() => {});
    client.release();
    await pool.end();
  }

  if (failures > 0) {
    console.error(`\nsegment update active-row guarantee: ${failures} check(s) failed`);
    process.exit(1);
  }
  console.log('\nsegment update active-row guarantee: all checks passed');
}

main().catch((err) => {
  console.error(err);
  process.exit(1);
});
