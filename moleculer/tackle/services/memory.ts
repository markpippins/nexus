/**
 * memory.ts — Redis-first reader with PG read-through for the Role Memory
 * Procedure Registry.
 *
 * Reads from the same Redis cache that role-memory-srv (port 3500) keeps warm.
 * On cache miss (e.g. after D-009 R4 role-lease revocation/sweep deletes
 * `mem:idx:{role}` or after a cold Redis restart), falls back to PostgreSQL
 * (`tackle.memory` + active `tackle.role_memory`) and best-effort re-warms
 * Redis so subsequent reads hit cache without permanently returning empty.
 *
 * Redis key scheme (shared with role-memory-srv):
 *   mem:proc:{slug}  → ProcedureCard JSON
 *   mem:idx:{role}    → ProcedureIndexEntry[] JSON
 *   mem:meta:last_updated → ISO timestamp
 */

import Redis from "ioredis";
import { Pool } from "pg";
import { getDb } from "./db";

// ── Redis key helpers (must match role-memory-srv/src/redis.ts) ────

const KEY_PREFIX = "mem:";
const PROC_KEY = (slug: string) => `${KEY_PREFIX}proc:${slug}`;
const IDX_KEY = (role: string) => `${KEY_PREFIX}idx:${role}`;
const META_UPDATED_KEY = `${KEY_PREFIX}meta:last_updated`;

// ── Types (must match role-memory-srv/src/sync.ts) ─────────────────

export interface ProcedureIndexEntry {
  slug: string;
  summary: string;
  tags: string[];
}

export interface ProcedureCard {
  slug: string;
  title: string;
  summary: string;
  body_md: string;
  tags: string[];
  triggers: string[];
  mcp_tools: string[];
  roles: string[];
  updated_at: string;
}

// ── Redis connection ───────────────────────────────────────────────

let redis: Redis | null = null;

export function initRedis(): Redis {
  const url = process.env.MEMORY_REDIS_URL || "redis://localhost:6379";
  redis = new Redis(url, {
    maxRetriesPerRequest: 3,
    retryStrategy(times) {
      // Always retry with capped exponential backoff. Returning null would
      // permanently close the client (ioredis semantics) and prevent any
      // recovery after a transient Redis outage — same bug that left the
      // Role Memory Procedure Registry reader stuck on "Connection is closed."
      return Math.min(times * 200, 2000);
    },
    lazyConnect: true, // don't fail startup if Redis is down
  });

  redis.on("error", (err) => {
    console.error("[memory-mcp] redis error:", err.message);
  });

  return redis;
}

export function getRedis(): Redis {
  if (!redis) throw new Error("Redis not initialized. Call initRedis() first.");
  return redis;
}

export async function closeRedis(): Promise<void> {
  if (redis) {
    await redis.quit();
    redis = null;
  }
}

// ── PG read-through helpers ────────────────────────────────────────

function getOptionalDb(poolOverride?: Pool | null): Pool | null {
  if (poolOverride !== undefined) return poolOverride;
  try {
    return getDb();
  } catch {
    return null;
  }
}

async function readProceduresForRoleFromPg(
  db: Pool,
  role: string
): Promise<ProcedureIndexEntry[]> {
  const result = await db.query(
    `SELECT DISTINCT ON (m.slug) m.slug, m.summary, m.tags
     FROM tackle.role_memory rm
     JOIN tackle.memory m ON m.id = rm.memory_id
     WHERE rm.role = $1
       AND rm.expiration_dt IS NULL
     ORDER BY m.slug, rm.as_of_dt DESC`,
    [role]
  );
  return result.rows.map((row: any) => ({
    slug: String(row.slug),
    summary: String(row.summary),
    tags: Array.isArray(row.tags) ? row.tags : [],
  }));
}

async function readProcedureBySlugFromPg(
  db: Pool,
  slug: string
): Promise<ProcedureCard | null> {
  const result = await db.query(
    `SELECT m.slug, m.title, m.summary, m.body_md, m.tags, m.triggers, m.mcp_tools, m.updated_at,
            COALESCE(
              array_agg(DISTINCT rm.role ORDER BY rm.role) FILTER (WHERE rm.role IS NOT NULL),
              '{}'::text[]
            ) AS roles
     FROM tackle.memory m
     LEFT JOIN tackle.role_memory rm
       ON rm.memory_id = m.id AND rm.expiration_dt IS NULL
     WHERE m.slug = $1
     GROUP BY m.id, m.slug, m.title, m.summary, m.body_md, m.tags, m.triggers, m.mcp_tools, m.updated_at
     LIMIT 1`,
    [slug]
  );
  if (result.rows.length === 0) return null;
  const row = result.rows[0];
  return {
    slug: String(row.slug),
    title: String(row.title),
    summary: String(row.summary),
    body_md: String(row.body_md),
    tags: Array.isArray(row.tags) ? row.tags : [],
    triggers: Array.isArray(row.triggers) ? row.triggers : [],
    mcp_tools: Array.isArray(row.mcp_tools) ? row.mcp_tools : [],
    roles: Array.isArray(row.roles) ? row.roles : [],
    updated_at:
      typeof row.updated_at === "string"
        ? row.updated_at
        : new Date(row.updated_at).toISOString(),
  };
}

async function bestEffortCacheWrite(
  r: Redis,
  key: string,
  payload: string
): Promise<void> {
  try {
    await r.set(key, payload);
  } catch (err: any) {
    console.warn(
      "[memory-mcp] redis re-warm failed for %s: %s",
      key,
      err?.message || String(err)
    );
  }
}

// ── Reader functions ───────────────────────────────────────────────

/**
 * Return the procedure index for a given role (list of summaries).
 * Reads Redis first; on cache miss (e.g. after D-009 R4 invalidation or cold
 * restart), falls back to PG and best-effort re-warms Redis.
 */
export async function getProceduresForRole(
  role: string,
  poolOverride?: Pool | null
): Promise<ProcedureIndexEntry[]> {
  const r = getRedis();
  let data: string | null = null;
  try {
    data = await r.get(IDX_KEY(role));
  } catch (err: any) {
    console.warn(
      "[memory-mcp] redis get failed for %s, falling back to PG: %s",
      IDX_KEY(role),
      err?.message || String(err)
    );
  }
  if (data) {
    return JSON.parse(data) as ProcedureIndexEntry[];
  }

  const db = getOptionalDb(poolOverride);
  if (!db) return [];

  const entries = await readProceduresForRoleFromPg(db, role);
  if (entries.length > 0) {
    await bestEffortCacheWrite(r, IDX_KEY(role), JSON.stringify(entries));
  }
  return entries;
}

/**
 * Return the full procedure card for a given slug.
 * Reads Redis first; on cache miss, falls back to PG and best-effort re-warms Redis.
 */
export async function getProcedureBySlug(
  slug: string,
  poolOverride?: Pool | null
): Promise<ProcedureCard | null> {
  const r = getRedis();
  let data: string | null = null;
  try {
    data = await r.get(PROC_KEY(slug));
  } catch (err: any) {
    console.warn(
      "[memory-mcp] redis get failed for %s, falling back to PG: %s",
      PROC_KEY(slug),
      err?.message || String(err)
    );
  }
  if (data) {
    return JSON.parse(data) as ProcedureCard;
  }

  const db = getOptionalDb(poolOverride);
  if (!db) return null;

  const card = await readProcedureBySlugFromPg(db, slug);
  if (card) {
    await bestEffortCacheWrite(r, PROC_KEY(slug), JSON.stringify(card));
  }
  return card;
}

/**
 * Return the global last_updated timestamp from Redis.
 */
export async function getLastUpdated(): Promise<string | null> {
  const r = getRedis();
  return await r.get(META_UPDATED_KEY);
}

// ── PG change-check (since Redis has no temporal query) ────────────

/**
 * Check whether any role_memory rows have been modified since a given
 * timestamp for the specified role. Queries PG directly via the
 * tackle-mcp pool.
 */
export async function hasRoleMemoryChangedSince(
  pool: Pool,
  role: string,
  since: string
): Promise<boolean> {
  const result = await pool.query(
    `SELECT 1 FROM tackle.role_memory
     WHERE role = $1
       AND (as_of_dt > $2 OR (expiration_dt IS NOT NULL AND expiration_dt > $2))
     LIMIT 1`,
    [role, since]
  );
  return result.rowCount !== null && result.rowCount > 0;
}

// ── Refresh proxy ──────────────────────────────────────────────────

const MEMORY_SRV_URL = process.env.MEMORY_SRV_URL || "http://localhost:3500";

/**
 * Trigger a full PG→Redis sync by calling POST /refresh on the
 * role-memory-srv. Returns the sync result.
 */
export async function triggerRefresh(): Promise<{
  success: boolean;
  result?: any;
  error?: string;
}> {
  try {
    const resp = await fetch(`${MEMORY_SRV_URL}/refresh`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
    });
    if (!resp.ok) {
      const body = await resp.text();
      return { success: false, error: `HTTP ${resp.status}: ${body}` };
    }
    const result = await resp.json();
    return { success: true, result };
  } catch (err: any) {
    return { success: false, error: err.message };
  }
}
