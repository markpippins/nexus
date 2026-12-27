import test from "node:test";
import assert from "node:assert/strict";
import {
  createModelsTableDdl,
  normalizeModelRow,
  buildModelsListQuery,
  UPSERT_AI_MODEL_SQL,
  buildUpsertAIModelParams,
  IMPORT_AI_MODEL_SQL,
  UPDATE_MODEL_REPLACEMENT_SQL,
  buildImportAIModelParams,
  collectImportedModelReplacements,
} from "../../typescript/tackle-seeds/model-lifecycle.ts";

test("createModelsTableDdl interpolates schema and enforces V245 checks", () => {
  const ddl = createModelsTableDdl("tackle");
  assert.match(ddl, /CREATE TABLE IF NOT EXISTS tackle\.models/);
  assert.match(ddl, /REFERENCES tackle\.harnesses\(id\)/);
  assert.match(ddl, /lifecycle_status IN \('active', 'deprecated'\)/);
  assert.match(ddl, /replacement_model_id <> id/);
});

test("normalizeModelRow handles active, deprecated, object/string/invalid metadata", () => {
  const base = {
    id: "m1",
    name: "Model 1",
    harness_id: "h1",
    model_identifier: "openai/gpt-5",
    created_at: "2026-01-01T00:00:00Z",
    updated_at: "2026-01-01T00:00:00Z",
  };
  const active = normalizeModelRow({ ...base, metadata_json: { ctx: 128000 } });
  assert.equal(active.lifecycle_status, "active");
  assert.equal(active.deprecated, false);
  assert.deepEqual(active.metadata_json, { ctx: 128000 });
  assert.equal(active.model_type, "chat");
  assert.equal(active.catalog_source, "manual");

  const fromStr = normalizeModelRow({
    ...base,
    lifecycle_status: "deprecated",
    verified: 1,
    deprecated_at: "2026-02-01T00:00:00Z",
    deprecated_reason: "removed",
    deprecated_source: "probe_404",
    replacement_model_id: "m2",
    provider_id: "p1",
    model_type: "embedding",
    catalog_source: "models.dev",
    metadata_json: '{"family":"gpt"}',
  });
  assert.equal(fromStr.deprecated, true);
  assert.equal(fromStr.verified, true);
  assert.deepEqual(fromStr.metadata_json, { family: "gpt" });
  assert.equal(fromStr.replacement_model_id, "m2");

  assert.deepEqual(normalizeModelRow({ ...base, metadata_json: "[1,2]" }).metadata_json, {});
  assert.deepEqual(normalizeModelRow({ ...base, metadata_json: "{bad-json" }).metadata_json, {});
  assert.deepEqual(normalizeModelRow({ ...base, metadata_json: null }).metadata_json, {});
});

test("buildModelsListQuery applies default active filter and explicit filters", () => {
  const def = buildModelsListQuery();
  assert.equal(def.sql, "SELECT * FROM models WHERE lifecycle_status = 'active' ORDER BY name");
  assert.deepEqual(def.params, {});

  const all = buildModelsListQuery({ include_deprecated: true });
  assert.equal(all.sql, "SELECT * FROM models ORDER BY name");

  const filtered = buildModelsListQuery({
    lifecycle_status: "deprecated",
    model_type: "chat",
    provider_id: "p1",
    harness_id: "h1",
  });
  assert.match(filtered.sql, /lifecycle_status = @lifecycle_status/);
  assert.match(filtered.sql, /model_type = @model_type/);
  assert.match(filtered.sql, /provider_id = @provider_id/);
  assert.match(filtered.sql, /harness_id = @harness_id/);
  assert.deepEqual(filtered.params, {
    lifecycle_status: "deprecated",
    model_type: "chat",
    provider_id: "p1",
    harness_id: "h1",
  });
});

test("buildUpsertAIModelParams covers active, deprecated, and string metadata", () => {
  assert.match(UPSERT_AI_MODEL_SQL, /ON CONFLICT\(id\) DO UPDATE SET/);
  const active = buildUpsertAIModelParams(
    { id: "m1", name: "M1", harness_id: "h1", model_identifier: "id1" },
    "2026-03-01T00:00:00Z",
  );
  assert.equal(active.insert_lifecycle_status, "active");
  assert.equal(active.insert_deprecated_at, null);
  assert.equal(active.insert_deprecated_source, null);
  assert.equal(active.has_lifecycle_status, false);
  assert.equal(active.insert_metadata_json, "{}");

  const dep = buildUpsertAIModelParams(
    {
      id: "m2",
      name: "M2",
      harness_id: "h1",
      provider_id: "p1",
      model_identifier: "id2",
      lifecycle_status: "deprecated",
      deprecated_reason: "eol",
      metadata_json: '{"k":1}',
    },
    "2026-03-01T00:00:00Z",
  );
  assert.equal(dep.insert_lifecycle_status, "deprecated");
  assert.equal(dep.insert_deprecated_at, "2026-03-01T00:00:00Z");
  assert.equal(dep.insert_deprecated_source, "manual");
  assert.equal(dep.has_lifecycle_status, true);
  assert.equal(dep.insert_metadata_json, '{"k":1}');
});

test("buildImportAIModelParams and collectImportedModelReplacements", () => {
  assert.match(IMPORT_AI_MODEL_SQL, /INSERT INTO models/);
  assert.match(UPDATE_MODEL_REPLACEMENT_SQL, /SET replacement_model_id = @replacement_model_id/);

  const active = buildImportAIModelParams(
    { id: "m1", name: "M1", harness_id: "h1", model_identifier: "id1" },
    "2026-03-01T00:00:00Z",
  );
  assert.equal(active.lifecycle_status, "active");
  assert.equal(active.deprecated_at, null);
  assert.equal(active.deprecated_source, null);

  const dep = buildImportAIModelParams(
    {
      id: "m2",
      name: "M2",
      harness_id: "h1",
      model_identifier: "id2",
      deprecated: true,
      verified: true,
      metadata_json: '{"a":2}',
    },
    "2026-03-01T00:00:00Z",
  );
  assert.equal(dep.lifecycle_status, "deprecated");
  assert.equal(dep.deprecated_at, "2026-03-01T00:00:00Z");
  assert.equal(dep.deprecated_source, "migration");
  assert.equal(dep.verified, true);
  assert.equal(dep.metadata_json, '{"a":2}');

  const reps = collectImportedModelReplacements([
    { id: "m1", replacement_model_id: "m2" },
    { id: "m2", replacement_model_id: "m2" },
    { id: "m3", replacement_model_id: "missing" },
    { id: "m4", replacement_model_id: null },
  ]);
  assert.deepEqual(reps, [{ id: "m1", replacement_model_id: "m2" }]);
});
