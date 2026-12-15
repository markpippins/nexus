import type { Pool } from 'pg';
import { EventEmitter } from 'events';

// Polls the canonical cascade.events bus for kernel transition commits and
// re-emits events locally for SSE subscribers.
//
// VERBATIM PORT of typescript/kernel-srv/src/notify.ts — the moleculer port's
// SSE action shares this exact behavior so a cutover cannot split the event
// stream. W1 (plan 8261677): the kernel trigger now INSERTs into
// cascade.events (event_type 'kernel.transition.committed') instead of
// pg_notify; this module polls that bus. Exported API is unchanged.

const EVENT_TYPE = 'kernel.transition.committed';
const POLL_MS = Number(process.env.CASCADE_POLL_INTERVAL_MS ?? 1000);
const BATCH_SIZE = 200;
const SEEN_CAP = 10_000;

const emitter = new EventEmitter();
emitter.setMaxListeners(100);

export interface KernelEvent {
  event_id: string;
  event_type: string;
  aggregate_type: string;
  aggregate_id: string;
  actor: string;
  timestamp: string;
}

let pollTimer: NodeJS.Timeout | null = null;
let alive = false;
let running = false;
let seeded = false;
let lastSequence = 0;
const seen = new Set<string>();

export function isNotifyAlive(): boolean {
  return alive;
}

export function startNotifyListener(pool: Pool): void {
  if (running) return;
  running = true;
  void tick(pool);
}

async function tick(pool: Pool): Promise<void> {
  try {
    if (!seeded) {
      // Start at the head so a fresh SSE consumer is not flooded with history.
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
          AND event_type = $2
        ORDER BY sequence_number
        LIMIT $3`,
      [lastSequence, EVENT_TYPE, BATCH_SIZE],
    );

    for (const row of res.rows) {
      const eventId = String(row.event_id);
      if (!seen.has(eventId)) {
        try {
          const payload =
            typeof row.payload === 'string' ? JSON.parse(row.payload) : row.payload;
          emitter.emit('event', payload as KernelEvent);
        } catch {
          // ignore malformed payloads
        }
        seen.add(eventId);
        if (seen.size > SEEN_CAP) {
          const oldest = seen.values().next().value;
          if (oldest !== undefined) seen.delete(oldest);
        }
      }
      lastSequence = Number(row.sequence_number);
    }
    alive = true;
  } catch {
    alive = false;
  } finally {
    if (running) {
      pollTimer = setTimeout(() => {
        pollTimer = null;
        void tick(pool);
      }, POLL_MS);
    }
  }
}

export function stopNotifyListener(): Promise<void> {
  running = false;
  if (pollTimer) {
    clearTimeout(pollTimer);
    pollTimer = null;
  }
  alive = false;
  seeded = false;
  lastSequence = 0;
  seen.clear();
  return Promise.resolve();
}

export function subscribe(handler: (evt: KernelEvent) => void): () => void {
  emitter.on('event', handler);
  return () => emitter.off('event', handler);
}

export function subscriberCount(): number {
  return emitter.listenerCount('event');
}

export function getSubscriberCount(): number {
  return subscriberCount();
}
