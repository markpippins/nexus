/**
 * procedure-index.ts — Redis-first procedure card index with PostgreSQL
 * read-through (plan 8261684, Slice A).
 *
 * Redis (`mem:idx:{role}`) is a disposable L2 cache in front of
 * `tackle.memory` + active `tackle.role_memory`. D-009 R4 lease revocation
 * deletes that key and a cold Redis restart empties it; before this module
 * the harness then injected "(no procedure cards available for this role)"
 * into every prompt until role-memory-srv re-synced. On a miss we now read
 * PG and best-effort re-warm Redis (never negative-caching an empty list),
 * mirroring tackle-srv/src/memory.ts (PR #1351).
 *
 * Dependency-injected and import-free so it is byte-identical across
 * typescript/harness-srv/src and moleculer/harness/services.
 */

export interface ProcedureCard {
  slug: string;
  summary: string;
  tags: string[];
}

export interface ProcedureIndexDeps {
  redisGet(key: string): Promise<string | null>;
  redisSet(key: string, value: string): Promise<unknown>;
  pgQuery(sql: string, params: unknown[]): Promise<{ rows: any[] }>;
  warn?(message: string, ...args: unknown[]): void;
}

export const PROCEDURE_INDEX_KEY = (role: string): string => `mem:idx:${role}`;

export const PROCEDURE_INDEX_SQL = `SELECT DISTINCT ON (m.slug) m.slug, m.summary, m.tags
     FROM tackle.role_memory rm
     JOIN tackle.memory m ON m.id = rm.memory_id
     WHERE rm.role = $1
       AND rm.expiration_dt IS NULL
     ORDER BY m.slug, rm.as_of_dt DESC`;

function errorText(err: unknown): string {
  return err instanceof Error ? err.message : String(err);
}

function parseCachedIndex(raw: string | null): ProcedureCard[] | null {
  if (!raw) return null;
  try {
    const parsed = JSON.parse(raw);
    return Array.isArray(parsed) ? (parsed as ProcedureCard[]) : null;
  } catch {
    return null;
  }
}

/**
 * Resolve the procedure card index for a role. Never throws: a total
 * Redis + PG outage degrades to an empty index, matching the previous
 * prompt-injection fallback.
 */
export async function loadProcedureIndex(
  role: string,
  deps: ProcedureIndexDeps
): Promise<ProcedureCard[]> {
  const warn = deps.warn ?? (() => undefined);
  const key = PROCEDURE_INDEX_KEY(role);

  let raw: string | null = null;
  try {
    raw = await deps.redisGet(key);
  } catch (err) {
    warn("[procedure-index] redis get failed for %s, falling back to PG: %s", key, errorText(err));
  }
  const cached = parseCachedIndex(raw);
  if (cached) return cached;

  let entries: ProcedureCard[];
  try {
    const result = await deps.pgQuery(PROCEDURE_INDEX_SQL, [role]);
    entries = result.rows.map((row: any) => ({
      slug: String(row.slug),
      summary: String(row.summary),
      tags: Array.isArray(row.tags) ? row.tags : [],
    }));
  } catch (err) {
    warn("[procedure-index] PG read-through failed for role %s: %s", role, errorText(err));
    return [];
  }

  if (entries.length > 0) {
    try {
      await deps.redisSet(key, JSON.stringify(entries));
    } catch (err) {
      warn("[procedure-index] redis re-warm failed for %s: %s", key, errorText(err));
    }
  }
  return entries;
}
