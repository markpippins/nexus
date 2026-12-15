// ── Cascade.events → NATS bridge ───────────────────────────────────────
//
// W1 (plan 8261677): the wind bridge trigger no longer emits
// pg_notify('wind_event_bridge', …). It INSERTs the same
// {event_id, event_type, subject, source, payload} object into the canonical
// cascade.events bus (event_type 'wr.<verb>'). This module polls that bus and
// publishes to NATS for real-time subscribers.
//
// Without this, WRP events bridged via PG would only be picked up by the
// recovery poller (every 5s) and never reach NATS.

import { pool } from './db.js';
import { publishToNats } from './nats-listener.js';

const EVENT_TYPE_PREFIX = 'wr.';
const POLL_MS = Number(process.env.CASCADE_POLL_INTERVAL_MS ?? 1000);
const BATCH_SIZE = 200;
const SEEN_CAP = 10_000;

let timer = null;
let running = false;
let stopped = false;
let seeded = false;
let lastSequence = 0;
const seen = new Set();

/**
 * Start polling cascade.events for wind bridge events.
 * Returns a cleanup function (best-effort).
 */
export async function startPgNotifyListener() {
  if (running) {
    console.log('[pg-notify-listener] Already polling');
    return () => stopPgNotifyListener();
  }

  running = true;
  stopped = false;
  void tick();

  console.log('[pg-notify-listener] Polling cascade.events for wr.* bridge events');
  return () => stopPgNotifyListener();
}

async function tick() {
  try {
    if (stopped) return;

    if (!seeded) {
      // Start at the head so historical wind events are not re-published.
      const res = await pool.query(
        'SELECT COALESCE(MAX(sequence_number), 0) AS seq FROM cascade.events',
      );
      lastSequence = Number(res.rows[0]?.seq ?? 0);
      seeded = true;
    }

    const res = await pool.query(
      `SELECT event_id, payload, sequence_number
         FROM cascade.events
        WHERE sequence_number > $1
          AND event_type LIKE $2
        ORDER BY sequence_number
        LIMIT $3`,
      [lastSequence, `${EVENT_TYPE_PREFIX}%`, BATCH_SIZE],
    );

    for (const row of res.rows) {
      const eventId = String(row.event_id);
      if (!seen.has(eventId)) {
        try {
          const data =
            typeof row.payload === 'string' ? JSON.parse(row.payload) : row.payload;
          const { event_id, event_type, subject, source, payload } = data;
          if (subject && event_type) {
            const published = await publishToNats(subject, {
              event_id,
              event_type,
              source: source || 'conduit-runtime',
              payload: payload || {},
            });
            if (published) {
              console.log(`[pg-notify-listener] Published ${event_type} → NATS`);
            }
          }
        } catch (err) {
          console.warn('[pg-notify-listener] Event error:', err.message);
        }
        seen.add(eventId);
        if (seen.size > SEEN_CAP) {
          const oldest = seen.values().next().value;
          if (oldest !== undefined) seen.delete(oldest);
        }
      }
      lastSequence = Number(row.sequence_number);
    }
  } catch (err) {
    console.error('[pg-notify-listener] Poll error:', err.message);
  } finally {
    if (!stopped) {
      timer = setTimeout(() => {
        timer = null;
        void tick();
      }, POLL_MS);
    }
  }
}

export async function stopPgNotifyListener() {
  stopped = true;
  running = false;
  if (timer) {
    clearTimeout(timer);
    timer = null;
  }
  seeded = false;
  lastSequence = 0;
  seen.clear();
}
