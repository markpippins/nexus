// ── listener.ts ──────────────────────────────────────────────────────────────
// Port of python/substance/listener.py.
//
// W1 (plan 8261677): this used to LISTEN on pg_notify('segment_expired'). The
// segment-expiry trigger now enqueues a `segment.expired` event onto the
// canonical cascade.events bus. This polls that bus (from a seeded sequence
// cursor, deduping on event_id) and invalidates every affected cached segment
// set so the next GET lazily rebuilds with current-valid rows.
//
// Design:
// - A dedicated pg Client (NOT from the pool) polls cascade.events.
// - On connection loss the listener reconnects with backoff. Missed events are
//   tolerated — the Redis TTL on segment-set keys is a safety net that bounds
//   staleness.

import { Client } from "pg";

import { invalidateSegset } from "./cache";
import { getSettings } from "./config";

const EVENT_TYPE = "segment.expired";
const POLL_MS = Number(process.env.CASCADE_POLL_INTERVAL_MS ?? 2000);
const BATCH_SIZE = 200;
const SEEN_CAP = 5_000;

interface SegmentExpiredPayload {
  segment_id?: string;
  segment_set_ids?: string[];
}

/** Parse a cascade.events payload. Returns null when malformed. */
export function parseSegmentExpired(
  payload: string,
): SegmentExpiredPayload | null {
  try {
    const data: unknown = JSON.parse(payload);
    if (typeof data !== "object" || data === null || Array.isArray(data)) {
      return null;
    }
    return data as SegmentExpiredPayload;
  } catch {
    return null;
  }
}

/** Invalidate every segment set named by one event payload. */
export async function handleSegmentExpired(payload: string): Promise<number> {
  const data = parseSegmentExpired(payload);
  if (data === null) {
    console.warn(`[listener] malformed payload: ${payload.slice(0, 120)}`);
    return 0;
  }
  const setIds = Array.isArray(data.segment_set_ids) ? data.segment_set_ids : [];
  const segId = data.segment_id ?? "?";
  let invalidated = 0;
  for (const ssid of setIds) {
    try {
      await invalidateSegset(String(ssid));
      invalidated += 1;
    } catch (err) {
      console.warn(
        `[listener] failed to invalidate ${ssid}: ${
          err instanceof Error ? err.message : String(err)
        }`,
      );
    }
  }
  if (invalidated > 0) {
    console.log(
      `[listener] segment ${segId} expired → invalidated ${invalidated}/${setIds.length} segset(s)`,
    );
  }
  return invalidated;
}

/**
 * Long-lived task: poll cascade.events for segment.expired, invalidate
 * affected caches. Resolves when `stop` flips to true. Reconnects
 * automatically on connection loss.
 */
export async function listenSegmentExpirations(stop: () => boolean): Promise<void> {
  const settings = getSettings();
  let reconnectDelay = 1000;
  let lastSequence = 0;
  let seeded = false;
  const seen = new Set<string>();

  while (!stop()) {
    let client: Client | null = null;
    try {
      // Dedicated connection — not from the main pool.
      client = new Client({ connectionString: settings.postgresDsn });
      client.on("error", (err) => {
        // The reconnect loop below owns recovery; without a listener an emitted
        // 'error' would be an unhandled event and kill the process.
        console.warn(`[listener] client error: ${err.message}`);
      });
      await client.connect();

      if (!seeded) {
        // Start at the head so historical expirations are not replayed on
        // first boot; a seeded cursor advances from here.
        const head = await client.query<{ seq: string }>(
          "SELECT COALESCE(MAX(sequence_number), 0) AS seq FROM cascade.events",
        );
        lastSequence = Number(head.rows[0]?.seq ?? 0);
        seeded = true;
      }

      reconnectDelay = 1000;
      console.log(
        `[listener] connected — polling cascade.events for ${EVENT_TYPE} from sequence ${lastSequence}`,
      );

      while (!stop()) {
        const res = await client.query<{
          event_id: string;
          payload: unknown;
          sequence_number: string;
        }>(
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
            const payload =
              typeof row.payload === "string"
                ? row.payload
                : JSON.stringify(row.payload);
            await handleSegmentExpired(payload);
            seen.add(eventId);
            if (seen.size > SEEN_CAP) {
              const oldest = seen.values().next().value;
              if (oldest !== undefined) seen.delete(oldest);
            }
          }
          lastSequence = Number(row.sequence_number);
        }

        await new Promise((r) => setTimeout(r, POLL_MS));
      }
    } catch (err) {
      if (stop()) {
        break;
      }
      const message = err instanceof Error ? err.message : String(err);
      console.warn(
        `[listener] connection error: ${message} — reconnecting in ${Math.round(reconnectDelay / 1000)}s`,
      );
      await new Promise((r) => setTimeout(r, reconnectDelay));
      reconnectDelay = Math.min(Math.round(reconnectDelay * 1.5), 30_000);
    } finally {
      if (client !== null) {
        try {
          await client.end();
        } catch {
          // Already gone; nothing useful to do.
        }
      }
    }
  }
}

/** Test hook: retained for compatibility (polling has no local queue). */
export function queueStats(): { size: number; dropped: number } {
  return { size: 0, dropped: 0 };
}
