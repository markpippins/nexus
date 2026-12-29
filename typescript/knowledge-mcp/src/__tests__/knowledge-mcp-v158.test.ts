import { describe, it, expect, vi, beforeEach } from "vitest";
import { z } from "zod";
import { registerTools } from "../tools/index.js";
import { callKnowledgeJson } from "../db/client.js";

vi.mock("../db/client.js", () => ({
  callKnowledgeJson: vi.fn(async () => ({ ok: true })),
}));

type ToolEntry = {
  schema: Record<string, z.ZodTypeAny>;
  handler: (args: Record<string, unknown>) => Promise<unknown>;
};

function captureTools(): Map<string, ToolEntry> {
  const captured = new Map<string, ToolEntry>();
  const stub = {
    tool(
      name: string,
      _desc: string,
      schema: Record<string, z.ZodTypeAny>,
      handler: (args: Record<string, unknown>) => Promise<unknown>
    ) {
      captured.set(name, { schema, handler });
      return stub;
    },
  };
  registerTools(stub as never);
  return captured;
}

const SAMPLE_UUID = "11111111-2222-4333-8444-555555555555";
const MIGRATION_UUID = "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee";

describe("knowledge-mcp V158/V105 Zod schemas and REST pass-through", () => {
  beforeEach(() => {
    vi.mocked(callKnowledgeJson).mockClear();
  });

  it("knowledge_upsert_entity validates and forwards all V158/V105 columns", async () => {
    const tool = captureTools().get("knowledge_upsert_entity")!;
    const schema = z.object(tool.schema);

    const input = {
      section: "brainfood",
      entity_id: "bf-001",
      name: "Brainfood Note",
      entity_type: "hypothesis",
      status: "draft",
      description: "Exploratory inference",
      properties: { score: 0.8 },
      source_file: "brainfood/note.md",
      checksum: "sha256:abc123",
      asset_id: SAMPLE_UUID,
      authority_ref: "semantics.canonical_asset:bf-001",
      knowledge_level: "L3" as const,
      assertion: "inferred" as const,
      valid_from: "2026-01-01T00:00:00Z",
      valid_to: "2026-12-31T00:00:00Z",
    };

    const parsed = schema.parse(input);
    expect(parsed).toEqual(input);

    await tool.handler(parsed);
    expect(callKnowledgeJson).toHaveBeenCalledWith("/knowledge/entities", {
      method: "POST",
      body: JSON.stringify(parsed),
    });

    // Rejects invalid enum values & invalid UUID
    expect(() => schema.parse({ section: "brainfood", entity_id: "x", assertion: "exploratory" })).toThrow();
    expect(() => schema.parse({ section: "brainfood", entity_id: "x", knowledge_level: "L9" })).toThrow();
    expect(() => schema.parse({ section: "brainfood", entity_id: "x", asset_id: "not-a-uuid" })).toThrow();
  });

  it("knowledge_update_entity supports V158/V105 updates and explicit null clearing", async () => {
    const tool = captureTools().get("knowledge_update_entity")!;
    const schema = z.object(tool.schema);

    const parsed = schema.parse({
      section: "brainfood",
      entity_id: "bf-001",
      source_file: null,
      checksum: "sha256:new",
      asset_id: null,
      authority_ref: null,
      knowledge_level: null,
      assertion: "disputed",
      valid_from: "2026-02-01T00:00:00Z",
      valid_to: null,
    });

    await tool.handler(parsed);
    expect(callKnowledgeJson).toHaveBeenCalledWith("/knowledge/entities/brainfood/bf-001", {
      method: "PUT",
      body: JSON.stringify({
        source_file: null,
        checksum: "sha256:new",
        asset_id: null,
        authority_ref: null,
        knowledge_level: null,
        assertion: "disputed",
        valid_from: "2026-02-01T00:00:00Z",
        valid_to: null,
      }),
    });

    // assertion is NOT NULL in PG — Zod must reject null or unknown
    expect(() => schema.parse({ section: "brainfood", entity_id: "bf-001", assertion: null })).toThrow();
    expect(() => schema.parse({ section: "brainfood", entity_id: "bf-001", assertion: "exploratory" })).toThrow();
    expect(() => schema.parse({ section: "brainfood", entity_id: "bf-001", knowledge_level: "L9" })).toThrow();
  });

  it("knowledge_upsert_edge validates and forwards resolution + V158/V105 columns", async () => {
    const tool = captureTools().get("knowledge_upsert_edge")!;
    const schema = z.object(tool.schema);

    const input = {
      source_section: "brainfood",
      source_id: "bf-001",
      relation_type: "sourced_from",
      target_section: null,
      target_id: "assembly-transcript-99",
      properties: { snippet: "line 12" },
      resolution: "unresolved" as const,
      source_migration_id: MIGRATION_UUID,
      unresolved_reason: "external_ref:assembly_transcript",
      assertion: "inferred" as const,
      valid_from: "2026-01-01T00:00:00Z",
      valid_to: null,
    };

    const parsed = schema.parse(input);
    expect(parsed).toEqual(input);

    await tool.handler(parsed);
    expect(callKnowledgeJson).toHaveBeenCalledWith("/knowledge/edges", {
      method: "POST",
      body: JSON.stringify(parsed),
    });

    // Rejects invalid enum values & invalid migration UUID
    expect(() =>
      schema.parse({
        source_section: "brainfood",
        source_id: "bf-001",
        relation_type: "rel",
        target_id: "t1",
        assertion: "exploratory",
      })
    ).toThrow();
    expect(() =>
      schema.parse({
        source_section: "brainfood",
        source_id: "bf-001",
        relation_type: "rel",
        target_id: "t1",
        resolution: "bogus",
      })
    ).toThrow();
    expect(() =>
      schema.parse({
        source_section: "brainfood",
        source_id: "bf-001",
        relation_type: "rel",
        target_id: "t1",
        source_migration_id: "not-a-uuid",
      })
    ).toThrow();
  });

  it("knowledge_list_entities and knowledge_list_edges forward epistemic filters", async () => {
    const tools = captureTools();

    const listEntities = tools.get("knowledge_list_entities")!;
    const entArgs = z.object(listEntities.schema).parse({
      section: "brainfood",
      assertion: "inferred",
      knowledge_level: "L3",
    });
    await listEntities.handler(entArgs);
    const entUrl = vi.mocked(callKnowledgeJson).mock.calls[0][0];
    expect(entUrl).toContain("section=brainfood");
    expect(entUrl).toContain("assertion=inferred");
    expect(entUrl).toContain("knowledge_level=L3");

    const listEdges = tools.get("knowledge_list_edges")!;
    const edgeArgs = z.object(listEdges.schema).parse({
      assertion: "inferred",
      resolution: "unresolved",
    });
    await listEdges.handler(edgeArgs);
    const edgeUrl = vi.mocked(callKnowledgeJson).mock.calls[1][0];
    expect(edgeUrl).toContain("assertion=inferred");
    expect(edgeUrl).toContain("resolution=unresolved");
  });
});
