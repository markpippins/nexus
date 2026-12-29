import { describe, it, expect, vi, beforeEach, afterAll, beforeAll } from "vitest";
import express from "express";
import type { AddressInfo } from "net";
import type { Server } from "http";

const mockQuery = vi.fn();
const mockQueryOne = vi.fn();

vi.mock("../db/client.js", () => ({
  query: (...args: any[]) => mockQuery(...args),
  queryOne: (...args: any[]) => mockQueryOne(...args),
}));

import knowledgeRouter from "../routes/knowledge.js";

const SAMPLE_UUID = "11111111-2222-4333-8444-555555555555";
const MIGRATION_UUID = "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee";

describe("knowledge-srv V158/V105 epistemic & provenance columns", () => {
  let server: Server;
  let baseUrl: string;

  beforeAll(async () => {
    const app = express();
    app.disable("x-powered-by");
    app.use(express.json());
    app.use("/knowledge", knowledgeRouter);
    await new Promise<void>((resolve) => {
      server = app.listen(0, "127.0.0.1", () => {
        const addr = server.address() as AddressInfo;
        baseUrl = `http://127.0.0.1:${addr.port}`;
        resolve();
      });
    });
  });

  afterAll(async () => {
    await new Promise<void>((resolve, reject) => {
      server.close((err) => (err ? reject(err) : resolve()));
    });
  });

  beforeEach(() => {
    mockQuery.mockReset();
    mockQueryOne.mockReset();
  });

  // ── POST /knowledge/entities ───────────────────────────────────────

  describe("POST /knowledge/entities", () => {
    it("persists and returns V158/V105 columns for brainfood inferred entity", async () => {
      const expectedRow = {
        id: "e1",
        section: "brainfood",
        entity_id: "bf-hypothesis-001",
        name: "Exploratory Hypothesis",
        entity_type: "hypothesis",
        status: "draft",
        description: "Inferred link between two domains",
        properties: { confidence: 0.72 },
        source_file: "brainfood/2026-12.md",
        checksum: "sha256:deadbeef",
        asset_id: SAMPLE_UUID,
        authority_ref: "semantics.canonical_asset:bf-001",
        knowledge_level: "L3",
        assertion: "inferred",
        valid_from: "2026-01-01T00:00:00.000Z",
        valid_to: "2026-12-31T23:59:59.000Z",
        created_at: "2026-12-28T00:00:00.000Z",
        updated_at: "2026-12-28T00:00:00.000Z",
      };
      mockQueryOne.mockResolvedValueOnce(expectedRow);

      const res = await fetch(`${baseUrl}/knowledge/entities`, {
        method: "POST",
        headers: { "content-type": "application/json" },
        body: JSON.stringify({
          section: "brainfood",
          entity_id: "bf-hypothesis-001",
          name: "Exploratory Hypothesis",
          entity_type: "hypothesis",
          status: "draft",
          description: "Inferred link between two domains",
          properties: { confidence: 0.72 },
          source_file: "brainfood/2026-12.md",
          checksum: "sha256:deadbeef",
          asset_id: SAMPLE_UUID,
          authority_ref: "semantics.canonical_asset:bf-001",
          knowledge_level: "L3",
          assertion: "inferred",
          valid_from: "2026-01-01T00:00:00.000Z",
          valid_to: "2026-12-31T23:59:59.000Z",
        }),
      });

      expect(res.status).toBe(201);
      const body = await res.json();
      expect(body).toEqual(expectedRow);

      expect(mockQueryOne).toHaveBeenCalledTimes(1);
      const [sql, params] = mockQueryOne.mock.calls[0];
      expect(sql).toContain("checksum, asset_id, authority_ref, knowledge_level, assertion, valid_from, valid_to");
      expect(sql).toContain("assertion = EXCLUDED.assertion");
      expect(sql).toContain("knowledge_level = EXCLUDED.knowledge_level");
      expect(sql).toContain("authority_ref = EXCLUDED.authority_ref");
      expect(sql).toContain("checksum = EXCLUDED.checksum");
      expect(sql).toContain("asset_id = EXCLUDED.asset_id");
      expect(sql).toContain("valid_from = EXCLUDED.valid_from");
      expect(sql).toContain("valid_to = EXCLUDED.valid_to");
      expect(params).toEqual([
        "brainfood",
        "bf-hypothesis-001",
        "Exploratory Hypothesis",
        "hypothesis",
        "draft",
        "Inferred link between two domains",
        { confidence: 0.72 },
        "brainfood/2026-12.md",
        "sha256:deadbeef",
        SAMPLE_UUID,
        "semantics.canonical_asset:bf-001",
        "L3",
        "inferred",
        "2026-01-01T00:00:00.000Z",
        "2026-12-31T23:59:59.000Z",
      ]);
    });

    it("defaults assertion to 'asserted' ONLY when omitted", async () => {
      mockQueryOne.mockResolvedValueOnce({
        id: "e2",
        section: "concepts",
        entity_id: "c-1",
        assertion: "asserted",
      });

      const res = await fetch(`${baseUrl}/knowledge/entities`, {
        method: "POST",
        headers: { "content-type": "application/json" },
        body: JSON.stringify({ section: "concepts", entity_id: "c-1" }),
      });

      expect(res.status).toBe(201);
      const [, params] = mockQueryOne.mock.calls[0];
      expect(params[12]).toBe("asserted");
      expect(params[11]).toBeNull(); // knowledge_level
    });

    it("rejects invalid assertion (e.g. 'exploratory' or null) with HTTP 400", async () => {
      for (const badAssertion of ["exploratory", null, 123, ""]) {
        const res = await fetch(`${baseUrl}/knowledge/entities`, {
          method: "POST",
          headers: { "content-type": "application/json" },
          body: JSON.stringify({
            section: "brainfood",
            entity_id: "bf-bad",
            assertion: badAssertion,
          }),
        });
        expect(res.status).toBe(400);
        const body = await res.json();
        expect(body.error).toMatch(/Invalid assertion/i);
      }
      expect(mockQueryOne).not.toHaveBeenCalled();
    });

    it("rejects invalid knowledge_level (e.g. 'L9') with HTTP 400", async () => {
      const res = await fetch(`${baseUrl}/knowledge/entities`, {
        method: "POST",
        headers: { "content-type": "application/json" },
        body: JSON.stringify({
          section: "brainfood",
          entity_id: "bf-bad-lvl",
          knowledge_level: "L9",
        }),
      });
      expect(res.status).toBe(400);
      const body = await res.json();
      expect(body.error).toMatch(/Invalid knowledge_level/i);
      expect(mockQueryOne).not.toHaveBeenCalled();
    });

    it("rejects valid_from > valid_to with HTTP 400", async () => {
      const res = await fetch(`${baseUrl}/knowledge/entities`, {
        method: "POST",
        headers: { "content-type": "application/json" },
        body: JSON.stringify({
          section: "brainfood",
          entity_id: "bf-bad-window",
          valid_from: "2026-06-01T00:00:00Z",
          valid_to: "2026-01-01T00:00:00Z",
        }),
      });
      expect(res.status).toBe(400);
      const body = await res.json();
      expect(body.error).toMatch(/valid_from must be less than or equal to valid_to/i);
      expect(mockQueryOne).not.toHaveBeenCalled();
    });

    it("rejects malformed asset_id UUID, malformed timestamps, and null properties with HTTP 400", async () => {
      const r1 = await fetch(`${baseUrl}/knowledge/entities`, {
        method: "POST",
        headers: { "content-type": "application/json" },
        body: JSON.stringify({ section: "brainfood", entity_id: "x", asset_id: "not-a-uuid" }),
      });
      expect(r1.status).toBe(400);
      expect((await r1.json()).error).toMatch(/Invalid asset_id/i);

      const r2 = await fetch(`${baseUrl}/knowledge/entities`, {
        method: "POST",
        headers: { "content-type": "application/json" },
        body: JSON.stringify({ section: "brainfood", entity_id: "x", valid_from: "not-a-date" }),
      });
      expect(r2.status).toBe(400);
      expect((await r2.json()).error).toMatch(/Invalid valid_from/i);

      const r3 = await fetch(`${baseUrl}/knowledge/entities`, {
        method: "POST",
        headers: { "content-type": "application/json" },
        body: JSON.stringify({ section: "brainfood", entity_id: "x", valid_to: "not-a-date" }),
      });
      expect(r3.status).toBe(400);
      expect((await r3.json()).error).toMatch(/Invalid valid_to/i);

      const r4 = await fetch(`${baseUrl}/knowledge/entities`, {
        method: "POST",
        headers: { "content-type": "application/json" },
        body: JSON.stringify({ section: "brainfood", entity_id: "x", properties: null }),
      });
      expect(r4.status).toBe(400);
      expect((await r4.json()).error).toMatch(/Invalid properties/i);
      expect(mockQueryOne).not.toHaveBeenCalled();

      const pgErr = Object.assign(new Error("invalid input syntax"), { code: "22P02" });
      mockQueryOne.mockRejectedValueOnce(pgErr);
      const r5 = await fetch(`${baseUrl}/knowledge/entities`, {
        method: "POST",
        headers: { "content-type": "application/json" },
        body: JSON.stringify({ section: "brainfood", entity_id: "x" }),
      });
      expect(r5.status).toBe(400);
    });
  });

  // ── PUT /knowledge/entities/:section/:entity_id ────────────────────

  describe("PUT /knowledge/entities/:section/:entity_id", () => {
    it("preserves omitted fields while updating supplied V158/V105 columns", async () => {
      mockQueryOne.mockResolvedValueOnce({
        id: "e1",
        section: "brainfood",
        entity_id: "bf-1",
        name: "Existing Name",
        source_file: "updated.md",
        assertion: "disputed",
        knowledge_level: "L2",
      });

      const res = await fetch(`${baseUrl}/knowledge/entities/brainfood/bf-1`, {
        method: "PUT",
        headers: { "content-type": "application/json" },
        body: JSON.stringify({
          source_file: "updated.md",
          assertion: "disputed",
          knowledge_level: "L2",
        }),
      });

      expect(res.status).toBe(200);
      const [sql, params] = mockQueryOne.mock.calls[0];
      expect(sql).toContain("source_file = $3");
      expect(sql).toContain("knowledge_level = $4");
      expect(sql).toContain("assertion = $5");
      // Omitted columns must NOT be in SET clause so DB preserves existing values
      expect(sql).not.toContain("name =");
      expect(sql).not.toContain("description =");
      expect(sql).not.toContain("checksum =");
      expect(sql).not.toContain("valid_from =");
      expect(params).toEqual(["brainfood", "bf-1", "updated.md", "L2", "disputed"]);
    });

    it("allows explicit null clearing of nullable V158/V105 columns", async () => {
      mockQueryOne.mockResolvedValueOnce({
        id: "e1",
        section: "brainfood",
        entity_id: "bf-1",
        source_file: null,
        checksum: null,
        asset_id: null,
        authority_ref: null,
        knowledge_level: null,
        valid_from: null,
        valid_to: null,
      });

      const res = await fetch(`${baseUrl}/knowledge/entities/brainfood/bf-1`, {
        method: "PUT",
        headers: { "content-type": "application/json" },
        body: JSON.stringify({
          source_file: null,
          checksum: null,
          asset_id: null,
          authority_ref: null,
          knowledge_level: null,
          valid_from: null,
          valid_to: null,
        }),
      });

      expect(res.status).toBe(200);
      const [sql, params] = mockQueryOne.mock.calls[0];
      expect(sql).toContain("source_file = $3");
      expect(sql).toContain("checksum = $4");
      expect(sql).toContain("asset_id = $5");
      expect(sql).toContain("authority_ref = $6");
      expect(sql).toContain("knowledge_level = $7");
      expect(sql).toContain("valid_from = $8");
      expect(sql).toContain("valid_to = $9");
      expect(params).toEqual(["brainfood", "bf-1", null, null, null, null, null, null, null]);
    });

    it("rejects explicit null assertion, invalid knowledge_level, and valid_from > valid_to on PUT with HTTP 400", async () => {
      const r1 = await fetch(`${baseUrl}/knowledge/entities/brainfood/bf-1`, {
        method: "PUT",
        headers: { "content-type": "application/json" },
        body: JSON.stringify({ assertion: null }),
      });
      expect(r1.status).toBe(400);

      const r2 = await fetch(`${baseUrl}/knowledge/entities/brainfood/bf-1`, {
        method: "PUT",
        headers: { "content-type": "application/json" },
        body: JSON.stringify({ knowledge_level: "L9" }),
      });
      expect(r2.status).toBe(400);

      const r3 = await fetch(`${baseUrl}/knowledge/entities/brainfood/bf-1`, {
        method: "PUT",
        headers: { "content-type": "application/json" },
        body: JSON.stringify({
          valid_from: "2026-10-01T00:00:00Z",
          valid_to: "2026-05-01T00:00:00Z",
        }),
      });
      expect(r3.status).toBe(400);

      const r4 = await fetch(`${baseUrl}/knowledge/entities/brainfood/bf-1`, {
        method: "PUT",
        headers: { "content-type": "application/json" },
        body: JSON.stringify({ properties: null }),
      });
      expect(r4.status).toBe(400);
      expect(mockQueryOne).not.toHaveBeenCalled();
    });

    it("maps Postgres check constraint violation (23514) to HTTP 400", async () => {
      const pgErr = Object.assign(new Error("violates check constraint ck_graph_entities_valid_window"), {
        code: "23514",
      });
      mockQueryOne.mockRejectedValueOnce(pgErr);

      const res = await fetch(`${baseUrl}/knowledge/entities/brainfood/bf-1`, {
        method: "PUT",
        headers: { "content-type": "application/json" },
        body: JSON.stringify({ valid_from: "2027-01-01T00:00:00Z" }),
      });
      expect(res.status).toBe(400);
      expect((await res.json()).error).toMatch(/ck_graph_entities_valid_window/);
    });
  });

  // ── GET /knowledge/entities ────────────────────────────────────────

  describe("GET /knowledge/entities", () => {
    it("projects V158/V105 columns and filters by assertion and knowledge_level", async () => {
      mockQuery
        .mockResolvedValueOnce([
          {
            id: "e1",
            section: "brainfood",
            entity_id: "bf-1",
            assertion: "inferred",
            knowledge_level: "L3",
            authority_ref: "ref-1",
            checksum: "sha256:1",
            asset_id: null,
            valid_from: "2026-01-01T00:00:00Z",
            valid_to: null,
          },
        ])
        .mockResolvedValueOnce([{ count: 1 }]);

      const res = await fetch(
        `${baseUrl}/knowledge/entities?section=brainfood&assertion=inferred&knowledge_level=L3`
      );
      expect(res.status).toBe(200);
      const body = await res.json();
      expect(body.count).toBe(1);
      expect(body.entities[0].assertion).toBe("inferred");
      expect(body.entities[0].knowledge_level).toBe("L3");

      const [selectSql, selectParams] = mockQuery.mock.calls[0];
      expect(selectSql).toContain("source_file, checksum, asset_id, authority_ref");
      expect(selectSql).toContain("knowledge_level, assertion, valid_from, valid_to");
      expect(selectSql).toContain("assertion = $2");
      expect(selectSql).toContain("knowledge_level = $3");
      expect(selectParams).toEqual(["brainfood", "inferred", "L3", 100, 0]);
    });

    it("rejects invalid assertion or knowledge_level query filter with HTTP 400", async () => {
      const r1 = await fetch(`${baseUrl}/knowledge/entities?assertion=exploratory`);
      expect(r1.status).toBe(400);
      const r2 = await fetch(`${baseUrl}/knowledge/entities?knowledge_level=L9`);
      expect(r2.status).toBe(400);
      expect(mockQuery).not.toHaveBeenCalled();
    });
  });

  // ── POST /knowledge/edges ──────────────────────────────────────────

  describe("POST /knowledge/edges", () => {
    it("persists unresolved inferred edge with target_section=null and all V158/V105 columns", async () => {
      const expectedEdge = {
        id: "edge-1",
        source_section: "brainfood",
        source_id: "bf-hypothesis-001",
        relation_type: "sourced_from",
        target_section: null,
        target_id: "assembly-thread-42",
        properties: { quote: "excerpt" },
        resolution: "unresolved",
        source_migration_id: MIGRATION_UUID,
        unresolved_reason: "external_ref:assembly_transcript",
        assertion: "inferred",
        valid_from: "2026-01-01T00:00:00.000Z",
        valid_to: null,
        created_at: "2026-12-28T00:00:00.000Z",
      };
      mockQueryOne.mockResolvedValueOnce(expectedEdge);

      const res = await fetch(`${baseUrl}/knowledge/edges`, {
        method: "POST",
        headers: { "content-type": "application/json" },
        body: JSON.stringify({
          source_section: "brainfood",
          source_id: "bf-hypothesis-001",
          relation_type: "sourced_from",
          target_section: null,
          target_id: "assembly-thread-42",
          properties: { quote: "excerpt" },
          resolution: "unresolved",
          source_migration_id: MIGRATION_UUID,
          unresolved_reason: "external_ref:assembly_transcript",
          assertion: "inferred",
          valid_from: "2026-01-01T00:00:00.000Z",
        }),
      });

      expect(res.status).toBe(201);
      expect(await res.json()).toEqual(expectedEdge);

      const [sql, params] = mockQueryOne.mock.calls[0];
      expect(sql).toContain("source_migration_id, unresolved_reason");
      expect(sql).toContain("assertion, valid_from, valid_to");
      expect(sql).toContain("unresolved_reason = EXCLUDED.unresolved_reason");
      expect(sql).toContain("assertion = EXCLUDED.assertion");
      expect(params).toEqual([
        "brainfood",
        "bf-hypothesis-001",
        "sourced_from",
        null,
        "assembly-thread-42",
        { quote: "excerpt" },
        "unresolved",
        MIGRATION_UUID,
        "external_ref:assembly_transcript",
        "inferred",
        "2026-01-01T00:00:00.000Z",
        null,
      ]);
    });

    it("rejects invalid assertion and valid_from > valid_to on POST /edges with HTTP 400", async () => {
      const r1 = await fetch(`${baseUrl}/knowledge/edges`, {
        method: "POST",
        headers: { "content-type": "application/json" },
        body: JSON.stringify({
          source_section: "brainfood",
          source_id: "s1",
          relation_type: "rel",
          target_id: "t1",
          assertion: "exploratory",
        }),
      });
      expect(r1.status).toBe(400);

      const r2 = await fetch(`${baseUrl}/knowledge/edges`, {
        method: "POST",
        headers: { "content-type": "application/json" },
        body: JSON.stringify({
          source_section: "brainfood",
          source_id: "s1",
          relation_type: "rel",
          target_id: "t1",
          valid_from: "2026-12-01T00:00:00Z",
          valid_to: "2026-01-01T00:00:00Z",
        }),
      });
      expect(r2.status).toBe(400);

      const r3 = await fetch(`${baseUrl}/knowledge/edges`, {
        method: "POST",
        headers: { "content-type": "application/json" },
        body: JSON.stringify({
          source_section: "brainfood",
          source_id: "s1",
          relation_type: "rel",
          target_id: "t1",
          source_migration_id: "not-a-uuid",
        }),
      });
      expect(r3.status).toBe(400);

      const r4 = await fetch(`${baseUrl}/knowledge/edges`, {
        method: "POST",
        headers: { "content-type": "application/json" },
        body: JSON.stringify({
          source_section: "brainfood",
          source_id: "s1",
          relation_type: "rel",
          target_id: "t1",
          properties: null,
        }),
      });
      expect(r4.status).toBe(400);

      const r5 = await fetch(`${baseUrl}/knowledge/edges`, {
        method: "POST",
        headers: { "content-type": "application/json" },
        body: JSON.stringify({
          source_section: "brainfood",
          source_id: "s1",
          relation_type: "rel",
          target_id: "t1",
          resolution: "  ",
        }),
      });
      expect(r5.status).toBe(400);
      expect(mockQueryOne).not.toHaveBeenCalled();

      const pgErr = Object.assign(new Error("violates check constraint"), { code: "23514" });
      mockQueryOne.mockRejectedValueOnce(pgErr);
      const r6 = await fetch(`${baseUrl}/knowledge/edges`, {
        method: "POST",
        headers: { "content-type": "application/json" },
        body: JSON.stringify({
          source_section: "brainfood",
          source_id: "s1",
          relation_type: "rel",
          target_id: "t1",
        }),
      });
      expect(r6.status).toBe(400);
    });
  });

  // ── GET /knowledge/edges & /relations ──────────────────────────────

  describe("GET /knowledge/edges & /entities/:section/:entity_id/relations", () => {
    it("projects V158/V105 columns in GET /edges and supports assertion/resolution filters", async () => {
      mockQuery.mockResolvedValueOnce([]).mockResolvedValueOnce([{ count: 0 }]);

      const res = await fetch(
        `${baseUrl}/knowledge/edges?assertion=inferred&resolution=unresolved`
      );
      expect(res.status).toBe(200);
      const [sql, params] = mockQuery.mock.calls[0];
      expect(sql).toContain("e.source_migration_id, e.resolution, e.unresolved_reason");
      expect(sql).toContain("e.assertion, e.valid_from, e.valid_to");
      expect(sql).toContain("e.assertion = $1");
      expect(sql).toContain("e.resolution = $2");
      expect(params).toEqual(["inferred", "unresolved", 100, 0]);

      const bad = await fetch(`${baseUrl}/knowledge/edges?assertion=exploratory`);
      expect(bad.status).toBe(400);
    });

    it("projects V158/V105 columns in outbound and inbound /relations queries", async () => {
      mockQuery
        .mockResolvedValueOnce([
          { id: "e-out", relation_type: "sourced_from", resolution: "unresolved", assertion: "inferred" },
        ])
        .mockResolvedValueOnce([]);

      const res = await fetch(`${baseUrl}/knowledge/entities/brainfood/bf-1/relations`);
      expect(res.status).toBe(200);
      const body = await res.json();
      expect(body.outbound.edges[0].assertion).toBe("inferred");

      expect(mockQuery).toHaveBeenCalledTimes(2);
      for (const [sql] of mockQuery.mock.calls) {
        expect(sql).toContain("e.source_migration_id, e.resolution, e.unresolved_reason");
        expect(sql).toContain("e.assertion, e.valid_from, e.valid_to, e.created_at");
      }
    });
  });
});
