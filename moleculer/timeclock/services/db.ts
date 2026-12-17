import pg from "pg";

/**
 * PostgreSQL boundary for the timeclock twin.
 *
 * DSN precedence mirrors python/timeclock/db.py: CONDUIT_PG_DSN (URI or
 * keyword style), then the incumbent default. Timestamps are kept as raw
 * PostgreSQL strings (not JS Date) so to_dict() can reproduce Python's
 * isoformat() including microsecond precision.
 */
const { Pool, types } = pg;

types.setTypeParser(1184, (v: string) => v); // timestamptz
types.setTypeParser(1114, (v: string) => v); // timestamp

export function buildDsn(raw: string = process.env.CONDUIT_PG_DSN || ""): string {
  if (raw) {
    if (raw.includes("://")) {
      if (raw.startsWith("postgres://")) {
        return "postgresql://" + raw.slice("postgres://".length);
      }
      return raw;
    }
    const parts: Record<string, string> = {};
    for (const token of raw.trim().split(/\s+/)) {
      const eq = token.indexOf("=");
      if (eq === -1) continue;
      parts[token.slice(0, eq)] = token.slice(eq + 1);
    }
    const host = parts.host || "localhost";
    const port = parts.port || "5432";
    const user = parts.user || "pguser";
    const password = parts.password || "pgpass";
    const dbname = parts.dbname || "nexus";
    return `postgresql://${user}:${password}@${host}:${port}/${dbname}`;
  }
  return "postgresql://pguser:pgpass@localhost:5432/nexus";
}

const pool = new Pool({
  connectionString: buildDsn(),
  max: 10,
  idleTimeoutMillis: 30000,
  connectionTimeoutMillis: 5000,
});

pool.on("error", (err) => {
  console.error("[timeclock twin] Unexpected PostgreSQL pool error", err);
});

export async function query(text: string, params?: any[]) {
  return pool.query(text, params);
}

export async function withClient<T>(fn: (client: pg.PoolClient) => Promise<T>): Promise<T> {
  const client = await pool.connect();
  try {
    return await fn(client);
  } finally {
    client.release();
  }
}

export { pool };
