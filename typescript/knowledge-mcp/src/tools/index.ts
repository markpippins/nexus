import { McpServer } from "@modelcontextprotocol/sdk/server/mcp.js";
import { z } from "zod";
import { execFile } from "child_process";
import { promisify } from "util";
import { callKnowledgeJson } from "../db/client.js";

const execFileAsync = promisify(execFile);

function qs(args: Record<string, any>): string {
  const sp = new URLSearchParams();
  for (const [k, v] of Object.entries(args)) {
    if (v === undefined || v === null) continue;
    sp.append(k, String(v));
  }
  const s = sp.toString();
  return s ? `?${s}` : "";
}

export function registerTools(server: McpServer) {

  // ── ENTITIES ──────────────────────────────────────────────────────

  server.tool(
    "knowledge_list_entities",
    "List knowledge graph entities with optional filters by section, entity_type, status, assertion, knowledge_level, or search.",
    {
      section: z.string().optional().describe("Filter by section (e.g. 'types', 'actors', 'decisions', 'rules', 'brainfood')"),
      entity_type: z.string().optional().describe("Filter by entity type"),
      status: z.string().optional().describe("Filter by status"),
      assertion: z.enum(["asserted", "inferred", "disputed"]).optional().describe("Filter by epistemic assertion status"),
      knowledge_level: z.enum(["L1", "L2", "L3", "L4"]).optional().describe("Filter by knowledge stratification level (L1-L4)"),
      search: z.string().optional().describe("Full-text search across name and description"),
      limit: z.number().min(1).max(500).optional().default(100).describe("Max results (1-500)"),
      offset: z.number().min(0).optional().default(0).describe("Pagination offset"),
    },
    async (args) => {
      const data = await callKnowledgeJson(`/knowledge/entities${qs(args)}`);
      return { content: [{ type: "text" as const, text: JSON.stringify(data, null, 2) }] };
    }
  );

  server.tool(
    "knowledge_get_entity",
    "Get a single knowledge graph entity by section and entity_id, including its full properties JSON.",
    {
      section: z.string().describe("Section (e.g. 'types', 'actors', 'decisions')"),
      entity_id: z.string().describe("Entity ID within the section"),
    },
    async (args) => {
      try {
        const data = await callKnowledgeJson(`/knowledge/entities/${encodeURIComponent(args.section)}/${encodeURIComponent(args.entity_id)}`);
        return { content: [{ type: "text" as const, text: JSON.stringify(data, null, 2) }] };
      } catch (err: any) {
        return { content: [{ type: "text" as const, text: JSON.stringify({ error: err?.message ?? String(err) }, null, 2) }] };
      }
    }
  );

  // ── EDGES / RELATIONS ─────────────────────────────────────────────

  server.tool(
    "knowledge_list_edges",
    "List knowledge graph edges with optional filters by source, target, relation type, assertion, or resolution.",
    {
      source_section: z.string().optional().describe("Filter by source section"),
      source_id: z.string().optional().describe("Filter by source entity ID"),
      target_section: z.string().optional().describe("Filter by target section"),
      target_id: z.string().optional().describe("Filter by target entity ID"),
      relation_type: z.string().optional().describe("Filter by relation type (e.g. 'produces', 'consumes', 'governed_by', 'references', 'depends_on')"),
      assertion: z.enum(["asserted", "inferred", "disputed"]).optional().describe("Filter by epistemic assertion status"),
      resolution: z.string().optional().describe("Filter by edge resolution status ('resolved' | 'unresolved')"),
      limit: z.number().min(1).max(500).optional().default(100).describe("Max results (1-500)"),
      offset: z.number().min(0).optional().default(0).describe("Pagination offset"),
    },
    async (args) => {
      const data = await callKnowledgeJson(`/knowledge/edges${qs(args)}`);
      return { content: [{ type: "text" as const, text: JSON.stringify(data, null, 2) }] };
    }
  );

  server.tool(
    "knowledge_get_entity_relations",
    "Get all relationships (inbound and outbound) for a specific entity by section + entity_id.",
    {
      section: z.string().describe("Section (e.g. 'types', 'actors')"),
      entity_id: z.string().describe("Entity ID"),
    },
    async (args) => {
      const data = await callKnowledgeJson(
        `/knowledge/entities/${encodeURIComponent(args.section)}/${encodeURIComponent(args.entity_id)}/relations`
      );
      return { content: [{ type: "text" as const, text: JSON.stringify(data, null, 2) }] };
    }
  );

  // ── CROSS REFERENCES ──────────────────────────────────────────────

  server.tool(
    "knowledge_list_cross_references",
    "List cross-reference mappings between knowledge graph entities.",
    {
      map_name: z.string().optional().describe("Filter by map name"),
      source_section: z.string().optional().describe("Filter by source section"),
      target_id: z.string().optional().describe("Filter by target ID"),
      limit: z.number().min(1).max(500).optional().default(100).describe("Max results"),
      offset: z.number().min(0).optional().default(0).describe("Pagination offset"),
    },
    async (args) => {
      const data = await callKnowledgeJson(`/knowledge/cross-references${qs(args)}`);
      return { content: [{ type: "text" as const, text: JSON.stringify(data, null, 2) }] };
    }
  );

  // ── MIGRATIONS ────────────────────────────────────────────────────

  server.tool(
    "knowledge_list_migrations",
    "List the migration history of knowledge graph imports.",
    {
      limit: z.number().min(1).max(100).optional().default(20).describe("Max results"),
    },
    async (args) => {
      const data = await callKnowledgeJson(`/knowledge/migrations${qs(args)}`);
      return { content: [{ type: "text" as const, text: JSON.stringify(data, null, 2) }] };
    }
  );

  // ── SUMMARY ───────────────────────────────────────────────────────

  server.tool(
    "knowledge_graph_summary",
    "Get summary statistics across all knowledge graph tables — entity counts by section, edge counts by relation type, total migrations.",
    {},
    async () => {
      const data = await callKnowledgeJson(`/knowledge/summary`);
      return { content: [{ type: "text" as const, text: JSON.stringify(data, null, 2) }] };
    }
  );

  // ── WRITE TOOLS ───────────────────────────────────────────────────
  // The knowledge graph is the live store (Option B: no file-ingest for
  // canonical writes). These proxy to knowledge-srv write endpoints.

  server.tool(
    "knowledge_upsert_entity",
    "Create or update a knowledge graph entity (upsert on (section, entity_id)), including V158/V105 epistemic & provenance columns.",
    {
      section: z.string().describe("Section (e.g. 'concepts', 'entities', 'facts', 'state_machines', 'brainfood')"),
      entity_id: z.string().describe("Entity ID within the section"),
      name: z.string().optional().describe("Entity name (defaults to entity_id)"),
      entity_type: z.string().nullable().optional().describe("Entity type"),
      status: z.string().nullable().optional().describe("Status"),
      description: z.string().nullable().optional().describe("Description text"),
      properties: z.record(z.string(), z.any()).optional().describe("Arbitrary JSON payload"),
      source_file: z.string().nullable().optional().describe("Optional source file provenance"),
      checksum: z.string().nullable().optional().describe("Optional content checksum"),
      asset_id: z.string().uuid().nullable().optional().describe("Optional canonical asset UUID"),
      authority_ref: z.string().nullable().optional().describe("Authority system reference (e.g. 'semantics.canonical_asset', 'resolution.*')"),
      knowledge_level: z.enum(["L1", "L2", "L3", "L4"]).nullable().optional().describe("Knowledge stratification level (L1-L4)"),
      assertion: z.enum(["asserted", "inferred", "disputed"]).optional().describe("Epistemic assertion status (defaults to 'asserted' when omitted)"),
      valid_from: z.string().nullable().optional().describe("Bitemporal valid-time lower bound (ISO-8601 timestamp)"),
      valid_to: z.string().nullable().optional().describe("Bitemporal valid-time upper bound (ISO-8601 timestamp; must be >= valid_from)"),
    },
    async (args) => {
      const data = await callKnowledgeJson(`/knowledge/entities`, {
        method: "POST",
        body: JSON.stringify(args),
      });
      return { content: [{ type: "text" as const, text: JSON.stringify(data, null, 2) }] };
    }
  );

  server.tool(
    "knowledge_update_entity",
    "Update selected fields of an existing knowledge graph entity (omitted fields preserved; explicit null clears nullable columns).",
    {
      section: z.string().describe("Section"),
      entity_id: z.string().describe("Entity ID"),
      name: z.string().nullable().optional(),
      entity_type: z.string().nullable().optional(),
      status: z.string().nullable().optional(),
      description: z.string().nullable().optional(),
      properties: z.record(z.string(), z.any()).optional(),
      source_file: z.string().nullable().optional().describe("Source file provenance (pass null to clear)"),
      checksum: z.string().nullable().optional().describe("Content checksum (pass null to clear)"),
      asset_id: z.string().uuid().nullable().optional().describe("Canonical asset UUID (pass null to clear)"),
      authority_ref: z.string().nullable().optional().describe("Authority system reference (pass null to clear)"),
      knowledge_level: z.enum(["L1", "L2", "L3", "L4"]).nullable().optional().describe("Knowledge stratification level L1-L4 (pass null to clear)"),
      assertion: z.enum(["asserted", "inferred", "disputed"]).optional().describe("Epistemic assertion status (cannot be null)"),
      valid_from: z.string().nullable().optional().describe("Bitemporal valid-time lower bound ISO-8601 timestamp (pass null to clear)"),
      valid_to: z.string().nullable().optional().describe("Bitemporal valid-time upper bound ISO-8601 timestamp (pass null to clear)"),
    },
    async (args) => {
      const { section, entity_id, ...fields } = args;
      const data = await callKnowledgeJson(`/knowledge/entities/${encodeURIComponent(section)}/${encodeURIComponent(entity_id)}`, {
        method: "PUT",
        body: JSON.stringify(fields),
      });
      return { content: [{ type: "text" as const, text: JSON.stringify(data, null, 2) }] };
    }
  );

  server.tool(
    "knowledge_delete_entity",
    "Delete a single knowledge graph entity by section + entity_id (cascades its edges).",
    {
      section: z.string().describe("Section"),
      entity_id: z.string().describe("Entity ID"),
    },
    async (args) => {
      const data = await callKnowledgeJson(`/knowledge/entities/${encodeURIComponent(args.section)}/${encodeURIComponent(args.entity_id)}`, {
        method: "DELETE",
      });
      return { content: [{ type: "text" as const, text: JSON.stringify(data, null, 2) }] };
    }
  );

  server.tool(
    "knowledge_purge_section",
    "Delete an entire knowledge graph section (and its edges via cascade). The canonical eviction path for non-canonical sections.",
    {
      section: z.string().describe("Section to purge entirely (e.g. 'work_requests', 'plans')"),
    },
    async (args) => {
      const data = await callKnowledgeJson(`/knowledge/entities?section=${encodeURIComponent(args.section)}`, {
        method: "DELETE",
      });
      return { content: [{ type: "text" as const, text: JSON.stringify(data, null, 2) }] };
    }
  );

  server.tool(
    "knowledge_upsert_edge",
    "Create a graph edge (upsert on the 5-tuple endpoint key), including resolution and V158/V105 epistemic & provenance columns.",
    {
      source_section: z.string().describe("Source section"),
      source_id: z.string().describe("Source entity ID"),
      relation_type: z.string().describe("Relation type (e.g. 'implements', 'depends_on', 'derived_from')"),
      target_section: z.string().optional().nullable().describe("Target section (null for unresolved external references)"),
      target_id: z.string().describe("Target entity ID"),
      properties: z.record(z.string(), z.any()).optional().describe("Arbitrary JSON payload"),
      resolution: z.enum(["resolved", "unresolved"]).optional().describe("Edge resolution status (defaults to 'resolved')"),
      source_migration_id: z.string().uuid().nullable().optional().describe("Optional source migration UUID"),
      unresolved_reason: z.string().nullable().optional().describe("Reason when resolution is 'unresolved' (e.g. 'target_not_found', 'external_ref:assembly_transcript')"),
      assertion: z.enum(["asserted", "inferred", "disputed"]).optional().describe("Epistemic assertion status (defaults to 'asserted' when omitted)"),
      valid_from: z.string().nullable().optional().describe("Bitemporal valid-time lower bound (ISO-8601 timestamp)"),
      valid_to: z.string().nullable().optional().describe("Bitemporal valid-time upper bound (ISO-8601 timestamp; must be >= valid_from)"),
    },
    async (args) => {
      const data = await callKnowledgeJson(`/knowledge/edges`, {
        method: "POST",
        body: JSON.stringify(args),
      });
      return { content: [{ type: "text" as const, text: JSON.stringify(data, null, 2) }] };
    }
  );

  server.tool(
    "knowledge_delete_edge",
    "Delete a graph edge by UUID.",
    {
      id: z.string().describe("Edge UUID"),
    },
    async (args) => {
      const data = await callKnowledgeJson(`/knowledge/edges/${encodeURIComponent(args.id)}`, {
        method: "DELETE",
      });
      return { content: [{ type: "text" as const, text: JSON.stringify(data, null, 2) }] };
    }
  );

  server.tool(
    "knowledge_upsert_cross_reference",
    "Create a cross-reference mapping entry.",
    {
      map_name: z.string().describe("Map name"),
      source_section: z.string().optional().nullable(),
      source_id: z.string().optional().nullable(),
      target_section: z.string().optional().nullable(),
      target_id: z.string().describe("Target ID"),
      weight: z.number().optional(),
    },
    async (args) => {
      const data = await callKnowledgeJson(`/knowledge/cross-references`, {
        method: "POST",
        body: JSON.stringify(args),
      });
      return { content: [{ type: "text" as const, text: JSON.stringify(data, null, 2) }] };
    }
  );

  server.tool(
    "knowledge_delete_cross_reference",
    "Delete a cross-reference by UUID.",
    {
      id: z.string().describe("Cross-reference UUID"),
    },
    async (args) => {
      const data = await callKnowledgeJson(`/knowledge/cross-references/${encodeURIComponent(args.id)}`, {
        method: "DELETE",
      });
      return { content: [{ type: "text" as const, text: JSON.stringify(data, null, 2) }] };
    }
  );

  // ── UNIFIED SEMANTIC SEARCH (still hits a Python subprocess) ───────
  // This tool does NOT run SQL; it shells out to bin/unified_semantic_search.py.
  // Keeping it in the MCP because it's a Python pipeline, not a Postgres query.

  server.tool(
    "knowledge_semantic_search",
    "Unified semantic search across four pgvector embed layers using cosine similarity via nomic-embed-text: knowledge.graph_entity_embeddings (curated KG entities: work_requests, plans, actors), nebula.harvest_candidate_embeddings (harvested candidates), semantics.source_observation_embeddings (transcripts, session logs, audit docs), and nebula.agent_record_embeddings (agent records). Returns merged results with provenance labels (curated / harvested / observed / agent_record). Optionally restrict layers, agent record types, and a similarity floor via the layers / recordTypes / minSimilarity parameters.",
    {
      query: z.string().describe("Search query string (e.g. 'TypeSpec contract architecture')"),
      limit: z.number().min(1).max(50).optional().default(15).describe("Max results (1-50)"),
      layers: z.array(z.enum(["harvest", "kg", "observation", "agent"])).optional()
        .describe("Which embed layers to search. Omit to search all four. 'kg' = curated knowledge-graph entities (work_requests, plans, actors), 'harvest' = harvest candidates, 'observation' = transcripts/session logs/audit docs, 'agent' = agent records."),
      // Keep in sync with AGENT_RECORD_TYPES in nexus/bin/unified_semantic_search.py.
      recordTypes: z.array(z.enum(["report", "engineering_log", "architecture_note", "prompt", "assessment", "analysis", "response", "inspection", "decision"])).optional()
        .describe("Restrict agent-layer results to these record types. Use to suppress noise (e.g. omit 'inspection' to filter out .gitkeep-style inspection records). Only affects the agent layer."),
      minSimilarity: z.number().min(0).max(1).optional()
        .describe("Only return results with similarity >= this threshold (e.g. 0.55). Applies across all selected layers."),
    },
    async (args) => {
      const scriptPath = "/home/codex/dev/nexus/bin/unified_semantic_search.py";
      const pythonBin = "/home/codex/dev/nexus/python/rover/.venv/bin/python3";

      try {
        // Omit flags entirely when not specified so the script keeps its defaults.
        const layersArgs = args.layers && args.layers.length
          ? ["--layers", args.layers.join(",")]
          : [];
        const recordTypesArgs = args.recordTypes && args.recordTypes.length
          ? ["--record-types", args.recordTypes.join(",")]
          : [];
        const minSimArgs = args.minSimilarity !== undefined
          ? ["--min-similarity", String(args.minSimilarity)]
          : [];
        const { stdout, stderr } = await execFileAsync(
          pythonBin,
          [scriptPath, args.query, "--limit", String(args.limit), ...layersArgs, ...recordTypesArgs, ...minSimArgs, "--json"],
          { timeout: 60000, maxBuffer: 10 * 1024 * 1024 }
        );

        if (stderr) console.error("[knowledge_semantic_search] stderr:", stderr);

        let result;
        try { result = JSON.parse(stdout); }
        catch {
          return {
            content: [{ type: "text" as const, text: JSON.stringify({ error: "Failed to parse search results", raw: stdout.slice(0, 500) }, null, 2) }],
          };
        }

        return { content: [{ type: "text" as const, text: JSON.stringify(result, null, 2) }] };
      } catch (err: any) {
        return {
          content: [{ type: "text" as const, text: JSON.stringify({ error: "Semantic search failed", message: err?.message ?? String(err), hint: "Ensure Ollama is running with nomic-embed-text and the rover venv has httpx installed" }, null, 2) }],
        };
      }
    }
  );
}
