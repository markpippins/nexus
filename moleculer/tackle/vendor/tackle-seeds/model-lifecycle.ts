/**
 * Shared model lifecycle types, DDL, row normalization, and SQL query/param
 * builders for tackle.models (V245).
 *
 * Single source of truth consumed by both tackle-srv and tackle-mcp so the
 * two database adapters never diverge or duplicate model-lifecycle SQL.
 */

export type ModelLifecycleStatus = "active" | "deprecated";
export type ModelDeprecatedSource =
  | "catalog_sync"
  | "probe_404"
  | "manual"
  | "migration";

export interface AIModelRow {
  id: string;
  name: string;
  harness_id: string;
  provider_id: string | null;
  model_identifier: string;
  verified: boolean;
  lifecycle_status: ModelLifecycleStatus;
  deprecated: boolean;
  deprecated_at: string | null;
  deprecated_reason: string | null;
  deprecated_source: ModelDeprecatedSource | null;
  replacement_model_id: string | null;
  model_type: string;
  catalog_source: string;
  metadata_json: Record<string, any>;
  created_at: string;
  updated_at: string;
}

export interface AIModelFilter {
  include_deprecated?: boolean;
  lifecycle_status?: ModelLifecycleStatus;
  model_type?: string;
  provider_id?: string;
  harness_id?: string;
}

export type UpsertAIModelInput = Partial<AIModelRow> & {
  id: string;
  name: string;
  harness_id: string;
  model_identifier: string;
};

function parseMetadataJson(raw: unknown): Record<string, any> {
  if (raw && typeof raw === "object" && !Array.isArray(raw)) {
    return raw as Record<string, any>;
  }
  if (typeof raw === "string") {
    try {
      const parsed = JSON.parse(raw);
      if (parsed && typeof parsed === "object" && !Array.isArray(parsed)) {
        return parsed as Record<string, any>;
      }
    } catch {
      return {};
    }
  }
  return {};
}

export function createModelsTableDdl(schema: string): string {
  return `CREATE TABLE IF NOT EXISTS ${schema}.models (
      id                   TEXT PRIMARY KEY,
      name                 TEXT NOT NULL,
      harness_id           TEXT NOT NULL REFERENCES ${schema}.harnesses(id) ON DELETE CASCADE,
      provider_id          TEXT REFERENCES ${schema}.providers(id),
      model_identifier     TEXT NOT NULL,
      verified             BOOLEAN NOT NULL DEFAULT false,
      lifecycle_status     TEXT NOT NULL DEFAULT 'active'
                             CHECK (lifecycle_status IN ('active', 'deprecated')),
      deprecated_at        TIMESTAMPTZ,
      deprecated_reason    TEXT,
      deprecated_source    TEXT
                             CHECK (deprecated_source IS NULL OR deprecated_source IN ('catalog_sync', 'probe_404', 'manual', 'migration')),
      replacement_model_id TEXT REFERENCES ${schema}.models(id) ON DELETE SET NULL,
      model_type           TEXT NOT NULL DEFAULT 'chat',
      catalog_source       TEXT NOT NULL DEFAULT 'manual',
      metadata_json        JSONB NOT NULL DEFAULT '{}'::jsonb,
      created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
      updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
      CHECK (
        (lifecycle_status = 'active' AND deprecated_at IS NULL AND deprecated_source IS NULL)
        OR (lifecycle_status = 'deprecated' AND deprecated_at IS NOT NULL AND deprecated_source IS NOT NULL)
      ),
      CHECK (replacement_model_id IS NULL OR replacement_model_id <> id)
    );`;
}

export function normalizeModelRow(row: any): AIModelRow {
  const lifecycle_status: ModelLifecycleStatus =
    row.lifecycle_status === "deprecated" ? "deprecated" : "active";
  return {
    id: row.id,
    name: row.name,
    harness_id: row.harness_id,
    provider_id: row.provider_id ?? null,
    model_identifier: row.model_identifier,
    verified: Boolean(row.verified),
    lifecycle_status,
    deprecated: lifecycle_status === "deprecated",
    deprecated_at: row.deprecated_at ?? null,
    deprecated_reason: row.deprecated_reason ?? null,
    deprecated_source: (row.deprecated_source ?? null) as ModelDeprecatedSource | null,
    replacement_model_id: row.replacement_model_id ?? null,
    model_type: row.model_type ?? "chat",
    catalog_source: row.catalog_source ?? "manual",
    metadata_json: parseMetadataJson(row.metadata_json),
    created_at: row.created_at,
    updated_at: row.updated_at,
  };
}

export function buildModelsListQuery(filter: AIModelFilter = {}): {
  sql: string;
  params: Record<string, any>;
} {
  const clauses: string[] = [];
  const params: Record<string, any> = {};

  if (filter.lifecycle_status) {
    clauses.push("lifecycle_status = @lifecycle_status");
    params.lifecycle_status = filter.lifecycle_status;
  } else if (!filter.include_deprecated) {
    clauses.push("lifecycle_status = 'active'");
  }

  if (filter.model_type) {
    clauses.push("model_type = @model_type");
    params.model_type = filter.model_type;
  }
  if (filter.provider_id) {
    clauses.push("provider_id = @provider_id");
    params.provider_id = filter.provider_id;
  }
  if (filter.harness_id) {
    clauses.push("harness_id = @harness_id");
    params.harness_id = filter.harness_id;
  }

  const where = clauses.length > 0 ? ` WHERE ${clauses.join(" AND ")}` : "";
  return { sql: `SELECT * FROM models${where} ORDER BY name`, params };
}

export const UPSERT_AI_MODEL_SQL = `INSERT INTO models (
       id, name, harness_id, provider_id, model_identifier,
       lifecycle_status, deprecated_at, deprecated_reason, deprecated_source,
       replacement_model_id, model_type, catalog_source, metadata_json,
       created_at, updated_at
     )
     VALUES (
       @id, @name, @harness_id, @provider_id, @model_identifier,
       @insert_lifecycle_status, @insert_deprecated_at, @insert_deprecated_reason, @insert_deprecated_source,
       @insert_replacement_model_id, @insert_model_type, @insert_catalog_source, @insert_metadata_json::jsonb,
       @created_at, @updated_at
     )
     ON CONFLICT(id) DO UPDATE SET
       name = EXCLUDED.name,
       harness_id = EXCLUDED.harness_id,
       provider_id = EXCLUDED.provider_id,
       model_identifier = EXCLUDED.model_identifier,
       lifecycle_status = CASE
         WHEN @has_lifecycle_status THEN EXCLUDED.lifecycle_status
         ELSE models.lifecycle_status
       END,
       deprecated_at = CASE
         WHEN @has_lifecycle_status AND EXCLUDED.lifecycle_status = 'active' THEN NULL
         WHEN @has_lifecycle_status AND EXCLUDED.lifecycle_status = 'deprecated' THEN COALESCE(models.deprecated_at, EXCLUDED.deprecated_at, NOW())
         ELSE models.deprecated_at
       END,
       deprecated_source = CASE
         WHEN @has_lifecycle_status AND EXCLUDED.lifecycle_status = 'active' THEN NULL
         WHEN @has_lifecycle_status AND EXCLUDED.lifecycle_status = 'deprecated' THEN
           CASE WHEN @has_deprecated_source THEN EXCLUDED.deprecated_source
                ELSE COALESCE(models.deprecated_source, 'manual')
           END
         WHEN NOT @has_lifecycle_status AND @has_deprecated_source AND models.lifecycle_status = 'deprecated' THEN EXCLUDED.deprecated_source
         ELSE models.deprecated_source
       END,
       deprecated_reason = CASE
         WHEN @has_deprecated_reason THEN EXCLUDED.deprecated_reason
         ELSE models.deprecated_reason
       END,
       replacement_model_id = CASE
         WHEN @has_replacement_model_id THEN EXCLUDED.replacement_model_id
         ELSE models.replacement_model_id
       END,
       model_type = CASE
         WHEN @has_model_type THEN EXCLUDED.model_type
         ELSE models.model_type
       END,
       catalog_source = CASE
         WHEN @has_catalog_source THEN EXCLUDED.catalog_source
         ELSE models.catalog_source
       END,
       metadata_json = CASE
         WHEN @has_metadata_json THEN EXCLUDED.metadata_json
         ELSE models.metadata_json
       END,
       updated_at = EXCLUDED.updated_at`;

export function buildUpsertAIModelParams(
  m: UpsertAIModelInput,
  now = new Date().toISOString(),
): Record<string, any> {
  const insertStatus: ModelLifecycleStatus = m.lifecycle_status ?? "active";
  const insertDeprecatedAt =
    insertStatus === "deprecated" ? (m.deprecated_at ?? now) : null;
  const insertDeprecatedSource: ModelDeprecatedSource | null =
    insertStatus === "deprecated" ? (m.deprecated_source ?? "manual") : null;
  const insertMetadataJson =
    typeof m.metadata_json === "string"
      ? m.metadata_json
      : JSON.stringify(m.metadata_json ?? {});

  return {
    id: m.id,
    name: m.name,
    harness_id: m.harness_id,
    provider_id: m.provider_id ?? null,
    model_identifier: m.model_identifier,
    insert_lifecycle_status: insertStatus,
    insert_deprecated_at: insertDeprecatedAt,
    insert_deprecated_reason: m.deprecated_reason ?? null,
    insert_deprecated_source: insertDeprecatedSource,
    insert_replacement_model_id: m.replacement_model_id ?? null,
    insert_model_type: m.model_type ?? "chat",
    insert_catalog_source: m.catalog_source ?? "manual",
    insert_metadata_json: insertMetadataJson,
    has_lifecycle_status: m.lifecycle_status !== undefined,
    has_deprecated_reason: m.deprecated_reason !== undefined,
    has_deprecated_source: m.deprecated_source !== undefined,
    has_replacement_model_id: m.replacement_model_id !== undefined,
    has_model_type: m.model_type !== undefined,
    has_catalog_source: m.catalog_source !== undefined,
    has_metadata_json: m.metadata_json !== undefined,
    created_at: m.created_at ?? now,
    updated_at: now,
  };
}

export const IMPORT_AI_MODEL_SQL = `INSERT INTO models (
       id, name, harness_id, provider_id, model_identifier, verified,
       lifecycle_status, deprecated_at, deprecated_reason, deprecated_source,
       replacement_model_id, model_type, catalog_source, metadata_json,
       created_at, updated_at
     )
     VALUES (
       @id, @name, @harness_id, @provider_id, @model_identifier, @verified,
       @lifecycle_status, @deprecated_at, @deprecated_reason, @deprecated_source,
       NULL, @model_type, @catalog_source, @metadata_json::jsonb,
       @created_at, @updated_at
     )`;

export const UPDATE_MODEL_REPLACEMENT_SQL =
  "UPDATE models SET replacement_model_id = @replacement_model_id WHERE id = @id";

export function buildImportAIModelParams(
  m: UpsertAIModelInput,
  now: string,
): Record<string, any> {
  const lifecycleStatus: ModelLifecycleStatus =
    m.lifecycle_status === "deprecated" || (m as any).deprecated === true
      ? "deprecated"
      : "active";
  const deprecatedAt =
    lifecycleStatus === "deprecated" ? (m.deprecated_at || now) : null;
  const deprecatedSource: ModelDeprecatedSource | null =
    lifecycleStatus === "deprecated"
      ? ((m.deprecated_source as ModelDeprecatedSource) || "migration")
      : null;
  const metadataJson =
    typeof m.metadata_json === "string"
      ? m.metadata_json
      : JSON.stringify(m.metadata_json ?? {});

  return {
    id: m.id,
    name: m.name,
    harness_id: m.harness_id,
    provider_id: m.provider_id ?? null,
    model_identifier: m.model_identifier,
    verified: Boolean(m.verified),
    lifecycle_status: lifecycleStatus,
    deprecated_at: deprecatedAt,
    deprecated_reason: m.deprecated_reason ?? null,
    deprecated_source: deprecatedSource,
    model_type: m.model_type ?? "chat",
    catalog_source: m.catalog_source ?? "manual",
    metadata_json: metadataJson,
    created_at: m.created_at || now,
    updated_at: now,
  };
}

export function collectImportedModelReplacements(
  models: Array<Partial<AIModelRow> & { id: string }>,
): Array<{ id: string; replacement_model_id: string }> {
  const ids = new Set(models.map((m) => m.id));
  const updates: Array<{ id: string; replacement_model_id: string }> = [];
  for (const m of models) {
    if (
      m.replacement_model_id &&
      m.replacement_model_id !== m.id &&
      ids.has(m.replacement_model_id)
    ) {
      updates.push({ id: m.id, replacement_model_id: m.replacement_model_id });
    }
  }
  return updates;
}
