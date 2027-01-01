/**
 * Canonical-shape loader for the tackle memory/role_memory reconstruction.
 *
 * The ONLY runtime consumer pattern for
 * sql/canonical/tackle_role_memory_shape.sql — both tackle-srv and
 * tackle-mcp render their DDL from this fragment instead of restating the
 * shape inline. The parity test
 * (bin/tests/test_canonical_shape_parity.py) proves every consumer surface
 * matches its rendering of the fragment, so shape drift is structurally
 * impossible: change the shape in the fragment, regenerate, and all
 * surfaces move together — CI fails on any unrendered token or stale
 * inline restatement.
 */
import { existsSync, readFileSync } from "fs";
import { dirname, join } from "path";

/**
 * Resolve sql/canonical/tackle_role_memory_shape.sql from this module's
 * location, walking up so both the source layout (typescript/tackle-seeds/)
 * and the compiled layout (typescript/tackle-seeds/dist/) work. CJS module:
 * __dirname is the directory of the compiled file at runtime.
 */
function resolveFragmentPath(): string {
  let dir = __dirname;
  for (let i = 0; i < 6; i++) {
    const candidate = join(dir, "sql", "canonical", "tackle_role_memory_shape.sql");
    if (existsSync(candidate)) return candidate;
    const parent = dirname(dir);
    if (parent === dir) break;
    dir = parent;
  }
  throw new Error(
    "canonical shape fragment not found: sql/canonical/tackle_role_memory_shape.sql",
  );
}

const FRAGMENT_PATH = resolveFragmentPath();

export function loadCanonicalRoleMemoryShape(
  schema: string,
  opts: { reftable?: string; tableSuffix?: string } = {},
): string {
  const reftable = opts.reftable ?? `${schema}.memory`;
  const tableSuffix = opts.tableSuffix ?? "";
  const raw = readFileSync(FRAGMENT_PATH, "utf8");
  return raw
    .replace(/__SCHEMA__/g, schema)
    .replace(/__REFTABLE__/g, reftable)
    .replace(/__TABLE_SUFFIX__/g, tableSuffix);
}

/** Path to the canonical fragment (for parity tests and regen tooling). */
export const CANONICAL_SHAPE_PATH = FRAGMENT_PATH;

/**
 * One bootstrap for REST, MCP and the Moleculer twin. Existing unscoped
 * installations retain V109 semantics until V247 migrates their data.
 * The single DO block keeps replacement and removal atomic, including
 * when two services start concurrently.
 */
export const ROLE_LEASE_STARTUP_SQL = `
DO $leases$
DECLARE
  scoped boolean;
  expected_index regclass;
  expected_keys text[];
BEGIN
  PERFORM pg_advisory_xact_lock(hashtext('tackle.role_leases.bootstrap'));
  CREATE TABLE IF NOT EXISTS tackle.role_leases (
    id              UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    role            TEXT NOT NULL,
    channel         TEXT NOT NULL DEFAULT 'interactive'
                    CHECK (channel IN ('interactive','opencode','ollama','ui-fleet','workrequest','unknown')),
    scope           TEXT NOT NULL DEFAULT 'default'
                    CONSTRAINT role_leases_scope_nonempty_check CHECK (length(btrim(scope)) > 0),
    holder_session_id TEXT,
    model           TEXT,
    window_start    TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    window_end      TIMESTAMPTZ NOT NULL,
    budget_units    INTEGER,
    consumed_units  INTEGER NOT NULL DEFAULT 0,
    status          TEXT NOT NULL DEFAULT 'ACTIVE'
                    CHECK (status IN ('ACTIVE','EXPIRED','RELEASED')),
    acquired_at     TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    expires_at      TIMESTAMPTZ NOT NULL,
    released_at     TIMESTAMPTZ,
    release_reason  TEXT
                    CHECK (release_reason IN ('revoked','exhausted','expired')),
    created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at      TIMESTAMPTZ NOT NULL DEFAULT NOW()
  );
  ALTER TABLE tackle.role_leases
    ADD COLUMN IF NOT EXISTS release_reason TEXT
    CHECK (release_reason IN ('revoked','exhausted','expired'));

  SELECT EXISTS (
    SELECT FROM pg_attribute WHERE attrelid = 'tackle.role_leases'::regclass
      AND attname = 'scope' AND NOT attisdropped
  ) INTO scoped;
  IF scoped THEN
    CREATE UNIQUE INDEX IF NOT EXISTS idx_role_leases_active_per_role_channel_scope
      ON tackle.role_leases (role, channel, scope) WHERE status = 'ACTIVE';
    expected_index := 'tackle.idx_role_leases_active_per_role_channel_scope'::regclass;
    expected_keys := ARRAY['role','channel','scope'];
  ELSE
    CREATE UNIQUE INDEX IF NOT EXISTS idx_role_leases_active_per_role_channel
      ON tackle.role_leases (role, channel) WHERE status = 'ACTIVE';
    expected_index := 'tackle.idx_role_leases_active_per_role_channel'::regclass;
    expected_keys := ARRAY['role','channel'];
  END IF;

  -- IF NOT EXISTS only checks the name. Never remove a stricter index
  -- without first proving its replacement actually enforces the lease key.
  IF NOT EXISTS (
    SELECT FROM pg_index i
    WHERE i.indexrelid = expected_index AND i.indrelid = 'tackle.role_leases'::regclass
      AND i.indisunique AND i.indisvalid AND i.indisready
      AND i.indnkeyatts = cardinality(expected_keys)
      AND pg_get_expr(i.indpred, i.indrelid) = '(status = ''ACTIVE''::text)'
      AND ARRAY(
        SELECT a.attname::text FROM unnest(i.indkey) WITH ORDINALITY k(num, ord)
        JOIN pg_attribute a ON a.attrelid = i.indrelid AND a.attnum = k.num
        WHERE a.attnotnull ORDER BY k.ord
      ) = expected_keys
  ) THEN
    RAISE EXCEPTION 'Invalid active role lease index: %', expected_index;
  END IF;

  DROP INDEX IF EXISTS tackle.idx_role_leases_active_per_role;
  IF scoped THEN
    DROP INDEX IF EXISTS tackle.idx_role_leases_active_per_role_channel;
  END IF;
  CREATE INDEX IF NOT EXISTS idx_role_leases_status ON tackle.role_leases (status, expires_at);
END $leases$;`;
