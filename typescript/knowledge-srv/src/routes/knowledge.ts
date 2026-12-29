import { Router, Request, Response } from "express";
import { query, queryOne } from "../db/client.js";

const router = Router();

// ── helpers & validation ────────────────────────────────────────────
export const VALID_ASSERTIONS = new Set(["asserted", "inferred", "disputed"]);
export const VALID_KNOWLEDGE_LEVELS = new Set(["L1", "L2", "L3", "L4"]);
const UUID_RE = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

function intParam(v: any, dflt: number, min = 0, max = 500): number {
  const n = v === undefined ? dflt : parseInt(String(v), 10);
  if (Number.isNaN(n)) return dflt;
  return Math.max(min, Math.min(max, n));
}

function strParam(v: any, dflt: string = ""): string {
  return typeof v === "string" ? v : dflt;
}

type ValidationResult<T> = { ok: true; value: T } | { ok: false; error: string };

export function validateAssertion(v: unknown, requiredDefault?: string): ValidationResult<string | undefined> {
  if (v === undefined) return { ok: true, value: requiredDefault };
  if (typeof v !== "string" || !VALID_ASSERTIONS.has(v)) {
    return { ok: false, error: "Invalid assertion: must be one of asserted, inferred, disputed" };
  }
  return { ok: true, value: v };
}

export function validateKnowledgeLevel(v: unknown): ValidationResult<string | null | undefined> {
  if (v === undefined) return { ok: true, value: undefined };
  if (v === null) return { ok: true, value: null };
  if (typeof v !== "string" || !VALID_KNOWLEDGE_LEVELS.has(v)) {
    return { ok: false, error: "Invalid knowledge_level: must be one of L1, L2, L3, L4" };
  }
  return { ok: true, value: v };
}

export function validateOptionalUuid(v: unknown, fieldName: string): ValidationResult<string | null | undefined> {
  if (v === undefined) return { ok: true, value: undefined };
  if (v === null) return { ok: true, value: null };
  if (typeof v !== "string" || !UUID_RE.test(v)) {
    return { ok: false, error: `Invalid ${fieldName}: must be a UUID` };
  }
  return { ok: true, value: v };
}

export function validateOptionalTimestamp(v: unknown, fieldName: string): ValidationResult<string | null | undefined> {
  if (v === undefined) return { ok: true, value: undefined };
  if (v === null) return { ok: true, value: null };
  if (typeof v !== "string" || v.trim() === "" || Number.isNaN(Date.parse(v))) {
    return { ok: false, error: `Invalid ${fieldName}: must be an ISO-8601 timestamp` };
  }
  return { ok: true, value: v };
}

export function validateValidWindow(validFrom: string | null | undefined, validTo: string | null | undefined): string | null {
  if (validFrom && validTo && Date.parse(validFrom) > Date.parse(validTo)) {
    return "valid_from must be less than or equal to valid_to";
  }
  return null;
}

function isPgInputError(err: any): boolean {
  return err?.code === "23514" || err?.code === "22P02" || err?.code === "22007";
}

// ── graph_entities ─────────────────────────────────────────────────

// GET /knowledge/entities?section=&entity_type=&status=&assertion=&knowledge_level=&search=&limit=&offset=
router.get("/entities", async (req: Request, res: Response) => {
  try {
    const {
      section,
      entity_type: entityType,
      status,
      assertion,
      knowledge_level: knowledgeLevel,
      search,
    } = req.query as Record<string, string | undefined>;
    const limit = intParam(req.query.limit, 100, 1, 500);
    const offset = intParam(req.query.offset, 0, 0);

    if (assertion !== undefined && assertion !== "") {
      const check = validateAssertion(assertion);
      if (!check.ok) return res.status(400).json({ error: check.error });
    }
    if (knowledgeLevel !== undefined && knowledgeLevel !== "") {
      const check = validateKnowledgeLevel(knowledgeLevel);
      if (!check.ok) return res.status(400).json({ error: check.error });
    }

    const conditions: string[] = [];
    const params: any[] = [];
    let i = 1;
    if (section)        { conditions.push(`section = $${i++}`);         params.push(section); }
    if (entityType)     { conditions.push(`entity_type = $${i++}`);     params.push(entityType); }
    if (status)         { conditions.push(`status = $${i++}`);          params.push(status); }
    if (assertion)      { conditions.push(`assertion = $${i++}`);       params.push(assertion); }
    if (knowledgeLevel) { conditions.push(`knowledge_level = $${i++}`); params.push(knowledgeLevel); }
    if (search)         { conditions.push(`(name ILIKE $${i} OR description ILIKE $${i})`); params.push(`%${search}%`); i++; }

    const where = conditions.length > 0 ? `WHERE ${conditions.join(" AND ")}` : "";
    params.push(limit); params.push(offset);

    const sql = `
      SELECT id, section, entity_id, name, entity_type, status,
             substring(description, 1, 500) AS description_abbr,
             source_file, checksum, asset_id, authority_ref,
             knowledge_level, assertion, valid_from, valid_to,
             created_at, updated_at
      FROM graph_entities
      ${where}
      ORDER BY section, name
      LIMIT $${i++} OFFSET $${i}
    `;
    const countSql = `SELECT COUNT(*)::int AS count FROM graph_entities ${where}`;
    const [rows, countResult] = await Promise.all([
      query(sql, params),
      query(countSql, params.slice(0, params.length - 2)),
    ]);
    res.json({
      entities: rows,
      count: countResult[0]?.count ?? 0,
      limit,
      offset,
    });
  } catch (err: any) {
    res.status(500).json({ error: "Failed to list entities", message: err?.message ?? String(err) });
  }
});

// GET /knowledge/entities/:section/:entity_id
router.get("/entities/:section/:entity_id", async (req: Request, res: Response) => {
  try {
    const row = await queryOne(
      `SELECT * FROM graph_entities WHERE section = $1 AND entity_id = $2`,
      [req.params.section, req.params.entity_id]
    );
    if (!row) return res.status(404).json({ error: `Entity not found: ${req.params.section}/${req.params.entity_id}` });
    res.json(row);
  } catch (err: any) {
    res.status(500).json({ error: "Failed to get entity", message: err?.message ?? String(err) });
  }
});

// POST /knowledge/entities — create a graph entity (upsert on (section, entity_id))
router.post("/entities", async (req: Request, res: Response) => {
  try {
    const body = req.body ?? {};
    const section = strParam(body.section);
    const entity_id = strParam(body.entity_id);
    if (!section || !entity_id) {
      return res.status(400).json({ error: "section and entity_id are required" });
    }

    const assertionCheck = validateAssertion(body.assertion, "asserted");
    if (!assertionCheck.ok) return res.status(400).json({ error: assertionCheck.error });

    const levelCheck = validateKnowledgeLevel(body.knowledge_level);
    if (!levelCheck.ok) return res.status(400).json({ error: levelCheck.error });

    const assetCheck = validateOptionalUuid(body.asset_id, "asset_id");
    if (!assetCheck.ok) return res.status(400).json({ error: assetCheck.error });

    const validFromCheck = validateOptionalTimestamp(body.valid_from, "valid_from");
    if (!validFromCheck.ok) return res.status(400).json({ error: validFromCheck.error });

    const validToCheck = validateOptionalTimestamp(body.valid_to, "valid_to");
    if (!validToCheck.ok) return res.status(400).json({ error: validToCheck.error });

    const windowErr = validateValidWindow(validFromCheck.value, validToCheck.value);
    if (windowErr) return res.status(400).json({ error: windowErr });

    if (body.properties === null) {
      return res.status(400).json({ error: "Invalid properties: must be a JSON object" });
    }

    const name = strParam(body.name, entity_id);
    const entity_type = body.entity_type ?? null;
    const status = body.status ?? null;
    const description = body.description ?? null;
    const properties = body.properties ?? {};
    const source_file = body.source_file ?? null;
    const checksum = body.checksum ?? null;
    const asset_id = assetCheck.value ?? null;
    const authority_ref = body.authority_ref ?? null;
    const knowledge_level = levelCheck.value ?? null;
    const assertion = assertionCheck.value as string;
    const valid_from = validFromCheck.value ?? null;
    const valid_to = validToCheck.value ?? null;

    const row = await queryOne(
      `INSERT INTO graph_entities (
         section, entity_id, name, entity_type, status, description, properties, source_file,
         checksum, asset_id, authority_ref, knowledge_level, assertion, valid_from, valid_to
       )
       VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13, $14, $15)
       ON CONFLICT (section, entity_id) DO UPDATE SET
         name = EXCLUDED.name,
         entity_type = EXCLUDED.entity_type,
         status = EXCLUDED.status,
         description = EXCLUDED.description,
         properties = EXCLUDED.properties,
         source_file = EXCLUDED.source_file,
         checksum = EXCLUDED.checksum,
         asset_id = EXCLUDED.asset_id,
         authority_ref = EXCLUDED.authority_ref,
         knowledge_level = EXCLUDED.knowledge_level,
         assertion = EXCLUDED.assertion,
         valid_from = EXCLUDED.valid_from,
         valid_to = EXCLUDED.valid_to,
         updated_at = now()
       RETURNING id, section, entity_id, name, entity_type, status, description, properties,
                 source_file, checksum, asset_id, authority_ref, knowledge_level,
                 assertion, valid_from, valid_to, created_at, updated_at`,
      [
        section, entity_id, name, entity_type, status, description, properties, source_file,
        checksum, asset_id, authority_ref, knowledge_level, assertion, valid_from, valid_to,
      ]
    );
    res.status(201).json(row);
  } catch (err: any) {
    if (isPgInputError(err)) {
      return res.status(400).json({ error: err?.message ?? String(err) });
    }
    res.status(500).json({ error: "Failed to create entity", message: err?.message ?? String(err) });
  }
});

// PUT /knowledge/entities/:section/:entity_id — update a graph entity
router.put("/entities/:section/:entity_id", async (req: Request, res: Response) => {
  // Omitted (undefined) fields preserve their existing values; explicit null clears nullable columns.
  try {
    const { section, entity_id } = req.params;
    const body = req.body ?? {};

    const assertionCheck = validateAssertion(body.assertion);
    if (!assertionCheck.ok) return res.status(400).json({ error: assertionCheck.error });

    const levelCheck = validateKnowledgeLevel(body.knowledge_level);
    if (!levelCheck.ok) return res.status(400).json({ error: levelCheck.error });

    const assetCheck = validateOptionalUuid(body.asset_id, "asset_id");
    if (!assetCheck.ok) return res.status(400).json({ error: assetCheck.error });

    const validFromCheck = validateOptionalTimestamp(body.valid_from, "valid_from");
    if (!validFromCheck.ok) return res.status(400).json({ error: validFromCheck.error });

    const validToCheck = validateOptionalTimestamp(body.valid_to, "valid_to");
    if (!validToCheck.ok) return res.status(400).json({ error: validToCheck.error });

    const windowErr = validateValidWindow(validFromCheck.value, validToCheck.value);
    if (windowErr) return res.status(400).json({ error: windowErr });

    if (body.properties === null) {
      return res.status(400).json({ error: "Invalid properties: must be a JSON object" });
    }

    const sets: string[] = [];
    const params: any[] = [section, entity_id];
    let i = 3;

    const addField = (col: string, val: unknown) => {
      if (val !== undefined) {
        sets.push(`${col} = $${i++}`);
        params.push(val);
      }
    };

    addField("name", body.name);
    addField("entity_type", body.entity_type);
    addField("status", body.status);
    addField("description", body.description);
    addField("properties", body.properties);
    addField("source_file", body.source_file);
    addField("checksum", body.checksum);
    addField("asset_id", assetCheck.value);
    addField("authority_ref", body.authority_ref);
    addField("knowledge_level", levelCheck.value);
    addField("assertion", assertionCheck.value);
    addField("valid_from", validFromCheck.value);
    addField("valid_to", validToCheck.value);

    sets.push("updated_at = now()");

    const row = await queryOne(
      `UPDATE graph_entities SET
         ${sets.join(",\n         ")}
       WHERE section = $1 AND entity_id = $2
       RETURNING id, section, entity_id, name, entity_type, status, description, properties,
                 source_file, checksum, asset_id, authority_ref, knowledge_level,
                 assertion, valid_from, valid_to, created_at, updated_at`,
      params
    );
    if (!row) return res.status(404).json({ error: `Entity not found: ${section}/${entity_id}` });
    res.json(row);
  } catch (err: any) {
    if (isPgInputError(err)) {
      return res.status(400).json({ error: err?.message ?? String(err) });
    }
    res.status(500).json({ error: "Failed to update entity", message: err?.message ?? String(err) });
  }
});

// DELETE /knowledge/entities/:section/:entity_id — delete a single graph entity (cascades edges)
router.delete("/entities/:section/:entity_id", async (req: Request, res: Response) => {
  try {
    const { section, entity_id } = req.params;
    const row = await queryOne(
      `DELETE FROM graph_entities WHERE section = $1 AND entity_id = $2
       RETURNING id, section, entity_id`,
      [section, entity_id]
    );
    if (!row) return res.status(404).json({ error: `Entity not found: ${section}/${entity_id}` });
    res.json({ deleted: true, ...row });
  } catch (err: any) {
    res.status(500).json({ error: "Failed to delete entity", message: err?.message ?? String(err) });
  }
});

// DELETE /knowledge/entities?section=... — purge an entire section (and its edges via cascade).
// The canonical eviction path for non-canonical sections (e.g. work_requests, plans).
router.delete("/entities", async (req: Request, res: Response) => {
  try {
    const section = strParam(req.query.section);
    if (!section) {
      return res.status(400).json({ error: "section query param is required for purge" });
    }
    const deletedRows = await query(
      `DELETE FROM graph_entities WHERE section = $1 RETURNING id`,
      [section]
    );
    res.json({ purged: true, section, deleted: deletedRows.length });
  } catch (err: any) {
    res.status(500).json({ error: "Failed to purge section", message: err?.message ?? String(err) });
  }
});

// GET /knowledge/entities/:section/:entity_id/relations
router.get("/entities/:section/:entity_id/relations", async (req: Request, res: Response) => {
  try {
    const { section, entity_id: entityId } = req.params;
    const [outbound, inbound] = await Promise.all([
      query(
        `SELECT e.id, e.relation_type, e.target_section, e.target_id, e.properties,
                e.source_migration_id, e.resolution, e.unresolved_reason,
                e.assertion, e.valid_from, e.valid_to, e.created_at,
                tgt.name AS target_name
         FROM graph_edges e
         LEFT JOIN graph_entities tgt ON tgt.section = e.target_section AND tgt.entity_id = e.target_id
         WHERE e.source_section = $1 AND e.source_id = $2
         ORDER BY e.relation_type`,
        [section, entityId]
      ),
      query(
        `SELECT e.id, e.relation_type, e.source_section, e.source_id, e.properties,
                e.source_migration_id, e.resolution, e.unresolved_reason,
                e.assertion, e.valid_from, e.valid_to, e.created_at,
                src.name AS source_name
         FROM graph_edges e
         LEFT JOIN graph_entities src ON src.section = e.source_section AND src.entity_id = e.source_id
         WHERE e.target_section = $1 AND e.target_id = $2
         ORDER BY e.relation_type`,
        [section, entityId]
      ),
    ]);

    res.json({
      entity: { section, entity_id: entityId },
      outbound: { count: outbound.length, edges: outbound },
      inbound: { count: inbound.length, edges: inbound },
    });
  } catch (err: any) {
    res.status(500).json({ error: "Failed to list relations", message: err?.message ?? String(err) });
  }
});

// ── graph_edges ────────────────────────────────────────────────────

// GET /knowledge/edges?source_section=&source_id=&target_section=&target_id=&relation_type=&assertion=&resolution=&limit=&offset=
router.get("/edges", async (req: Request, res: Response) => {
  try {
    const {
      source_section: sourceSection,
      source_id: sourceId,
      target_section: targetSection,
      target_id: targetId,
      relation_type: relationType,
      assertion,
      resolution,
    } = req.query as Record<string, string | undefined>;
    const limit = intParam(req.query.limit, 100, 1, 500);
    const offset = intParam(req.query.offset, 0, 0);

    if (assertion !== undefined && assertion !== "") {
      const check = validateAssertion(assertion);
      if (!check.ok) return res.status(400).json({ error: check.error });
    }

    const conditions: string[] = [];
    const params: any[] = [];
    let i = 1;
    if (sourceSection) { conditions.push(`e.source_section = $${i++}`); params.push(sourceSection); }
    if (sourceId)      { conditions.push(`e.source_id = $${i++}`);      params.push(sourceId); }
    if (targetSection) { conditions.push(`e.target_section = $${i++}`); params.push(targetSection); }
    if (targetId)      { conditions.push(`e.target_id = $${i++}`);      params.push(targetId); }
    if (relationType)  { conditions.push(`e.relation_type = $${i++}`);  params.push(relationType); }
    if (assertion)     { conditions.push(`e.assertion = $${i++}`);      params.push(assertion); }
    if (resolution)    { conditions.push(`e.resolution = $${i++}`);     params.push(resolution); }

    const where = conditions.length > 0 ? `WHERE ${conditions.join(" AND ")}` : "";
    params.push(limit); params.push(offset);

    const sql = `
      SELECT e.id, e.source_section, e.source_id, e.relation_type,
             e.target_section, e.target_id, e.properties, e.created_at,
             e.source_migration_id, e.resolution, e.unresolved_reason,
             e.assertion, e.valid_from, e.valid_to,
             src.name AS source_name, tgt.name AS target_name
      FROM graph_edges e
      LEFT JOIN graph_entities src ON src.section = e.source_section AND src.entity_id = e.source_id
      LEFT JOIN graph_entities tgt ON tgt.section = e.target_section AND tgt.entity_id = e.target_id
      ${where}
      ORDER BY e.source_section, e.source_id, e.relation_type
      LIMIT $${i++} OFFSET $${i}
    `;
    const countParams = params.slice(0, params.length - 2);
    const countSql = `SELECT COUNT(*)::int AS count FROM graph_edges e ${where}`;
    const [rows, countResult] = await Promise.all([query(sql, params), query(countSql, countParams)]);
    res.json({ edges: rows, count: countResult[0]?.count ?? 0, limit, offset });
  } catch (err: any) {
    res.status(500).json({ error: "Failed to list edges", message: err?.message ?? String(err) });
  }
});

// POST /knowledge/edges — create a graph edge
router.post("/edges", async (req: Request, res: Response) => {
  try {
    const body = req.body ?? {};
    const source_section = strParam(body.source_section);
    const source_id = strParam(body.source_id);
    const relation_type = strParam(body.relation_type);
    const target_section = body.target_section ?? null;
    const target_id = strParam(body.target_id);
    if (!source_section || !source_id || !relation_type || !target_id) {
      return res.status(400).json({ error: "source_section, source_id, relation_type, target_id are required" });
    }

    const assertionCheck = validateAssertion(body.assertion, "asserted");
    if (!assertionCheck.ok) return res.status(400).json({ error: assertionCheck.error });

    const migrationCheck = validateOptionalUuid(body.source_migration_id, "source_migration_id");
    if (!migrationCheck.ok) return res.status(400).json({ error: migrationCheck.error });

    const validFromCheck = validateOptionalTimestamp(body.valid_from, "valid_from");
    if (!validFromCheck.ok) return res.status(400).json({ error: validFromCheck.error });

    const validToCheck = validateOptionalTimestamp(body.valid_to, "valid_to");
    if (!validToCheck.ok) return res.status(400).json({ error: validToCheck.error });

    const windowErr = validateValidWindow(validFromCheck.value, validToCheck.value);
    if (windowErr) return res.status(400).json({ error: windowErr });

    if (body.properties === null) {
      return res.status(400).json({ error: "Invalid properties: must be a JSON object" });
    }
    if (body.resolution !== undefined && (typeof body.resolution !== "string" || body.resolution.trim() === "")) {
      return res.status(400).json({ error: "Invalid resolution: must be a non-empty string" });
    }

    const properties = body.properties ?? {};
    const resolution = body.resolution ?? "resolved";
    const source_migration_id = migrationCheck.value ?? null;
    const unresolved_reason = body.unresolved_reason ?? null;
    const assertion = assertionCheck.value as string;
    const valid_from = validFromCheck.value ?? null;
    const valid_to = validToCheck.value ?? null;

    const row = await queryOne(
      `INSERT INTO graph_edges (
         source_section, source_id, relation_type, target_section, target_id,
         properties, resolution, source_migration_id, unresolved_reason,
         assertion, valid_from, valid_to
       )
       VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12)
       ON CONFLICT (source_section, source_id, relation_type, target_section, target_id)
       DO UPDATE SET
         properties = EXCLUDED.properties,
         resolution = EXCLUDED.resolution,
         source_migration_id = EXCLUDED.source_migration_id,
         unresolved_reason = EXCLUDED.unresolved_reason,
         assertion = EXCLUDED.assertion,
         valid_from = EXCLUDED.valid_from,
         valid_to = EXCLUDED.valid_to
       RETURNING id, source_section, source_id, relation_type, target_section, target_id,
                 properties, resolution, source_migration_id, unresolved_reason,
                 assertion, valid_from, valid_to, created_at`,
      [
        source_section, source_id, relation_type, target_section, target_id,
        properties, resolution, source_migration_id, unresolved_reason,
        assertion, valid_from, valid_to,
      ]
    );
    res.status(201).json(row);
  } catch (err: any) {
    if (isPgInputError(err)) {
      return res.status(400).json({ error: err?.message ?? String(err) });
    }
    res.status(500).json({ error: "Failed to create edge", message: err?.message ?? String(err) });
  }
});

// DELETE /knowledge/edges/:id — delete a graph edge by UUID
router.delete("/edges/:id", async (req: Request, res: Response) => {
  try {
    const row = await queryOne(
      `DELETE FROM graph_edges WHERE id = $1 RETURNING id`,
      [req.params.id]
    );
    if (!row) return res.status(404).json({ error: `Edge not found: ${req.params.id}` });
    res.json({ deleted: true, id: row.id });
  } catch (err: any) {
    res.status(500).json({ error: "Failed to delete edge", message: err?.message ?? String(err) });
  }
});

// ── graph_cross_references ─────────────────────────────────────────

// POST /knowledge/cross-references — create a cross-reference mapping
router.post("/cross-references", async (req: Request, res: Response) => {
  try {
    const body = req.body ?? {};
    const map_name = strParam(body.map_name);
    const source_section = body.source_section ?? null;
    const source_id = body.source_id ?? null;
    const target_section = body.target_section ?? null;
    const target_id = strParam(body.target_id);
    const weight = body.weight ?? 1.0;
    if (!map_name || !target_id) {
      return res.status(400).json({ error: "map_name and target_id are required" });
    }
    const row = await queryOne(
      `INSERT INTO graph_cross_references (map_name, source_section, source_id, target_section, target_id, weight)
       VALUES ($1, $2, $3, $4, $5, $6)
       RETURNING id, map_name, source_section, source_id, target_section, target_id, weight`,
      [map_name, source_section, source_id, target_section, target_id, weight]
    );
    res.status(201).json(row);
  } catch (err: any) {
    res.status(500).json({ error: "Failed to create cross-reference", message: err?.message ?? String(err) });
  }
});

// DELETE /knowledge/cross-references/:id — delete a cross-reference by UUID
router.delete("/cross-references/:id", async (req: Request, res: Response) => {
  try {
    const row = await queryOne(
      `DELETE FROM graph_cross_references WHERE id = $1 RETURNING id`,
      [req.params.id]
    );
    if (!row) return res.status(404).json({ error: `Cross-reference not found: ${req.params.id}` });
    res.json({ deleted: true, id: row.id });
  } catch (err: any) {
    res.status(500).json({ error: "Failed to delete cross-reference", message: err?.message ?? String(err) });
  }
});

// GET /knowledge/cross-references?map_name=&source_section=&target_id=&limit=&offset=
router.get("/cross-references", async (req: Request, res: Response) => {
  try {
    const { map_name: mapName, source_section: sourceSection, target_id: targetId } = req.query as Record<string, string | undefined>;
    const limit = intParam(req.query.limit, 100, 1, 500);
    const offset = intParam(req.query.offset, 0, 0);

    const conditions: string[] = [];
    const params: any[] = [];
    let i = 1;
    if (mapName)       { conditions.push(`xr.map_name = $${i++}`);       params.push(mapName); }
    if (sourceSection) { conditions.push(`xr.source_section = $${i++}`);  params.push(sourceSection); }
    if (targetId)      { conditions.push(`xr.target_id = $${i++}`);       params.push(targetId); }

    const where = conditions.length > 0 ? `WHERE ${conditions.join(" AND ")}` : "";
    params.push(limit); params.push(offset);

    const sql = `
      SELECT xr.id, xr.map_name, xr.source_section, xr.source_id,
             xr.target_section, xr.target_id, xr.weight, xr.created_at
      FROM graph_cross_references xr
      ${where}
      ORDER BY xr.map_name, xr.target_id
      LIMIT $${i++} OFFSET $${i}
    `;
    const countParams = params.slice(0, params.length - 2);
    const countSql = `SELECT COUNT(*)::int AS count FROM graph_cross_references xr ${where}`;
    const [rows, countResult] = await Promise.all([query(sql, params), query(countSql, countParams)]);
    res.json({ crossReferences: rows, count: countResult[0]?.count ?? 0, limit, offset });
  } catch (err: any) {
    res.status(500).json({ error: "Failed to list cross-references", message: err?.message ?? String(err) });
  }
});

// ── graph_migrations ───────────────────────────────────────────────

// GET /knowledge/migrations?limit=
router.get("/migrations", async (req: Request, res: Response) => {
  try {
    const limit = intParam(req.query.limit, 20, 1, 100);
    const rows = await query(
      `SELECT id, source_file, file_checksum, entity_count, edge_count,
              cross_ref_count, version, migrated_at
       FROM graph_migrations
       ORDER BY migrated_at DESC
       LIMIT $1`,
      [limit]
    );
    res.json({ migrations: rows, count: rows.length, limit });
  } catch (err: any) {
    res.status(500).json({ error: "Failed to list migrations", message: err?.message ?? String(err) });
  }
});

// ── summary ───────────────────────────────────────────────────────

// GET /knowledge/summary
router.get("/summary", async (_req: Request, res: Response) => {
  try {
    const [entityCount, edgeCount, xrefCount, migrationCount, sections, relationTypes] = await Promise.all([
      query("SELECT COUNT(*)::int AS count FROM graph_entities"),
      query("SELECT COUNT(*)::int AS count FROM graph_edges"),
      query("SELECT COUNT(*)::int AS count FROM graph_cross_references"),
      query("SELECT COUNT(*)::int AS count FROM graph_migrations"),
      query("SELECT section, COUNT(*)::int AS count FROM graph_entities GROUP BY section ORDER BY count DESC"),
      query("SELECT relation_type, COUNT(*)::int AS count FROM graph_edges GROUP BY relation_type ORDER BY count DESC"),
    ]);
    res.json({
      entityCount: entityCount[0]?.count ?? 0,
      edgeCount: edgeCount[0]?.count ?? 0,
      crossReferenceCount: xrefCount[0]?.count ?? 0,
      migrationCount: migrationCount[0]?.count ?? 0,
      bySection: sections,
      byRelationType: relationTypes,
    });
  } catch (err: any) {
    res.status(500).json({ error: "Failed to compute summary", message: err?.message ?? String(err) });
  }
});

export default router;
