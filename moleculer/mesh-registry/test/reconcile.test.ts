import { mkdtempSync, writeFileSync, rmSync } from "node:fs";
import os from "node:os";
import path from "node:path";
import {
  fetchRegistryCatalog,
  fetchTerrainCatalog,
  loadSysadminConfig,
  reconcile,
} from "../services/reconcile";
import { InventoryEntry } from "../services/types";

const inventory: InventoryEntry[] = [
  {
    name: "nebula",
    registryName: "moleculer-nebula",
    twinName: "nebula",
    incumbent: "typescript/nebula-srv",
    incumbentPort: 3101,
    port: 4101,
    healthPath: "/health",
    healthUrl: "http://localhost:4101/health",
    kind: "moleculer-twin",
    probeScope: "http",
    source: "ports.yaml",
  },
  {
    name: "foo",
    registryName: "foo",
    port: 4000,
    healthPath: "/health",
    healthUrl: "http://localhost:4000/health",
    kind: "application",
    probeScope: "http",
    source: "inventory.json",
  },
];

const cleanRegistry = {
  items: [
    { name: "moleculer-nebula", port: 4101, status: "HEALTHY" },
    { name: "foo", port: 4000, status: "HEALTHY" },
  ],
  errors: [],
  available: true,
};

const cleanTerrain = {
  items: [
    { name: "nebula-srv", port: 3101, status: "ONLINE" },
    { name: "foo", port: 4000, status: "ONLINE" },
  ],
  errors: [],
  available: true,
};

const cleanSysadmin = {
  items: [
    { name: "nebula-srv", port: 3101 },
    { name: "foo", port: 4000 },
  ],
};

const cleanProbes = [
  {
    name: "nebula",
    registryName: "moleculer-nebula",
    kind: "moleculer-twin" as const,
    probeScope: "http" as const,
    status: "online" as const,
    checkedAt: "2026-12-20T00:00:00Z",
  },
  {
    name: "foo",
    registryName: "foo",
    kind: "application" as const,
    probeScope: "http" as const,
    status: "online" as const,
    checkedAt: "2026-12-20T00:00:00Z",
  },
];

describe("reconcile", () => {
  it("returns ok when inventory, Registry, Terrain, sysadmin, and probes agree", () => {
    const report = reconcile({
      inventory,
      probes: cleanProbes,
      registry: cleanRegistry,
      terrain: cleanTerrain,
      sysadmin: cleanSysadmin,
      generatedAt: "2026-12-20T00:00:00Z",
    });
    expect(report.ok).toBe(true);
    expect(report.contradictions).toBe(0);
    expect(report.counts).toEqual({ inventory: 2, registry: 2, terrain: 2, sysadmin: 2 });
    expect(report.registryOnly).toEqual([]);
    expect(report.terrainOnly).toEqual([]);
  });

  it("reports coverage gaps, port mismatches, and status contradictions", () => {
    const report = reconcile({
      inventory,
      probes: [
        { ...cleanProbes[0], status: "online" },
        { ...cleanProbes[1], status: "offline" },
      ],
      registry: {
        ...cleanRegistry,
        items: [
          { name: "moleculer-nebula", port: 4199, status: "HEALTHY" },
          { name: "foo", port: 4000, status: "HEALTHY" },
          { name: "registry-extra", port: 4999, status: "HEALTHY" },
        ],
      },
      terrain: {
        ...cleanTerrain,
        items: [
          { name: "nebula-srv", port: 3199, status: "ONLINE" },
          { name: "foo", port: 4000, status: "ONLINE" },
          { name: "terrain-extra", port: 4998, status: "OFFLINE" },
        ],
      },
      sysadmin: {
        items: [
          { name: "nebula-srv", port: 3299 },
          { name: "foo", port: 4000 },
        ],
      },
    });
    expect(report.ok).toBe(false);
    expect(report.portMismatches).toEqual(
      expect.arrayContaining([
        { service: "nebula", expected: 4101, actual: 4199, catalog: "registry" },
        { service: "nebula", expected: 3101, actual: 3199, catalog: "terrain" },
        { service: "nebula", expected: 3101, actual: 3299, catalog: "sysadmin" },
      ])
    );
    expect(report.statusContradictions).toContainEqual({
      service: "foo",
      sources: { probe: "offline", registry: "online", terrain: "online" },
    });
    expect(report.registryOnly).toEqual(["registry-extra"]);
    expect(report.terrainOnly).toEqual(["terrain-extra"]);

    const gaps = reconcile({
      inventory,
      probes: cleanProbes,
      registry: { items: [{ name: "moleculer-nebula", port: 4101, status: "HEALTHY" }], errors: [], available: true },
      terrain: { items: [{ name: "nebula-srv", port: 3101, status: "ONLINE" }], errors: [], available: true },
      sysadmin: { items: [] },
    });
    expect(gaps.coverageGaps).toEqual(
      expect.arrayContaining([
        { service: "foo", missing: "registry" },
        { service: "foo", missing: "terrain" },
      ])
    );
  });

  it("marks catalog availability false and includes errors", () => {
    const report = reconcile({
      inventory,
      probes: [],
      registry: { items: [], errors: ["HTTP 503 for /api/v1/services"], available: false },
      terrain: { items: [], errors: [], available: true },
      sysadmin: { items: [], error: "sysadmin config unavailable: ENOENT" },
    });
    expect(report.ok).toBe(false);
    expect(report.availability).toEqual({ registry: false, terrain: true, sysadmin: false });
    expect(report.errors).toEqual(
      expect.arrayContaining(["HTTP 503 for /api/v1/services", "sysadmin config unavailable: ENOENT"])
    );
  });
});

describe("catalog fetchers and sysadmin config", () => {
  const jsonResponse = (body: any) => ({
    ok: true,
    status: 200,
    text: async () => JSON.stringify(body),
  });

  it("pins Registry pagination and normalizes service fields", async () => {
    const fetchImpl = jest.fn(async (url: string) => {
      if (url.includes("page=0")) {
        return jsonResponse({
          data: [
            { name: "moleculer-nebula", default_port: 4101, health_state: "HEALTHY" },
            { name: "foo", defaultPort: 4000, status: "ONLINE" },
          ],
          meta: { page: 0, last_page: 0, total: 2 },
        });
      }
      return jsonResponse({ data: [], meta: { page: 1, last_page: 1, total: 0 } });
    });
    const catalog = await fetchRegistryCatalog(fetchImpl as any, "http://registry.test");
    expect(catalog.available).toBe(true);
    expect(catalog.items).toEqual([
      { id: undefined, name: "moleculer-nebula", port: 4101, status: "HEALTHY" },
      { id: undefined, name: "foo", port: 4000, status: "ONLINE" },
    ]);
    expect(fetchImpl).toHaveBeenCalledWith(
      "http://registry.test/api/v1/services?page=0&per_page=100",
      expect.objectContaining({ method: "GET" })
    );
  });

  it("reads Terrain runnable services and MCP servers and records a failed endpoint", async () => {
    const fetchImpl = jest.fn(async (url: string) => {
      if (url.includes("/api/v1/runnable-services")) {
        return jsonResponse({
          data: [{ name: "nebula-srv", port: 3101, status: "ONLINE" }],
          meta: { page: 0, last_page: 0 },
        });
      }
      if (url.includes("/api/v1/mcp-servers")) {
        return { ok: false, status: 503, text: async () => JSON.stringify({ message: "down" }) };
      }
      return jsonResponse({ data: [], meta: { page: 0, last_page: 0 } });
    });
    const catalog = await fetchTerrainCatalog(fetchImpl as any, "http://terrain.test");
    expect(catalog.available).toBe(false);
    expect(catalog.items).toEqual([{ id: undefined, name: "nebula-srv", port: 3101, status: "ONLINE" }]);
    expect(catalog.errors.join(" ")).toContain("/api/v1/mcp-servers");
  });

  it("loads sysadmin config read-only and reports a missing file", () => {
    const dir = mkdtempSync(path.join(os.tmpdir(), "mesh-sysadmin-"));
    try {
      const file = path.join(dir, "sysadmin-config.json");
      writeFileSync(
        file,
        JSON.stringify({ services: [{ id: "terrain", port: 8084 }, { id: "nebula-srv", port: 3101 }] })
      );
      expect(loadSysadminConfig(file).items).toEqual([
        { name: "terrain", port: 8084 },
        { name: "nebula-srv", port: 3101 },
      ]);
      const missing = loadSysadminConfig(path.join(dir, "missing.json"));
      expect(missing.items).toEqual([]);
      expect(missing.error).toContain("sysadmin config unavailable");
    } finally {
      rmSync(dir, { recursive: true, force: true });
    }
  });
});
