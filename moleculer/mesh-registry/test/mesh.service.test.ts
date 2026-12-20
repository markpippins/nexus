import { mkdtempSync, writeFileSync, rmSync } from "node:fs";
import os from "node:os";
import path from "node:path";
import { ServiceBroker } from "moleculer";
import MeshService from "../services/mesh.service";

interface Fixture {
  dir: string;
  cleanup: () => void;
}

function makeFixture(): Fixture {
  const dir = mkdtempSync(path.join(os.tmpdir(), "mesh-reg-"));
  writeFileSync(
    path.join(dir, "ports.yaml"),
    `infra:\n  - port: 4050\n    name: "search"\ncanary:\n  - port: 4101\n    name: "nebula"\n    namespace: "nebula"\n    incumbent: "typescript/nebula-srv"\n    incumbent_port: 3101\n`
  );
  writeFileSync(
    path.join(dir, "inventory.json"),
    JSON.stringify({
      targetHost: "localhost",
      entries: [
        { name: "terrain", port: 8084, kind: "application", probeScope: "http", healthPath: "/health" },
        { name: "redis", port: 6379, kind: "infrastructure", probeScope: "host", healthCmd: "redis-cli ping" },
      ],
    })
  );
  writeFileSync(
    path.join(dir, "sysadmin.json"),
    JSON.stringify({
      services: [
        { id: "nebula-srv", port: 3101 },
        { id: "terrain", port: 8084 },
      ],
    })
  );
  return { dir, cleanup: () => rmSync(dir, { recursive: true, force: true }) };
}

function jsonResponse(status: number, body: any) {
  return {
    ok: status >= 200 && status < 300,
    status,
    text: async () => JSON.stringify(body),
  };
}

const ENV_KEYS = [
  "MESH_REGISTRY_SCHEDULERS",
  "MESH_REGISTRY_WRITES",
  "MESH_REGISTRY_OWNED_IDENTITIES",
  "MESH_REGISTRY_PORTS_YAML",
  "MESH_REGISTRY_INVENTORY",
  "MESH_REGISTRY_SYSADMIN_CONFIG",
  "MESH_REGISTRY_TIMEOUT_MS",
  "SERVICE_REGISTRY_URL",
  "TERRAIN_URL",
] as const;

describe("MeshService actions and lifecycle", () => {
  let fixture: Fixture;
  let savedEnv: Record<string, string | undefined>;
  let originalFetch: typeof globalThis.fetch;
  let fetchMock: jest.Mock;

  beforeEach(() => {
    fixture = makeFixture();
    savedEnv = {};
    for (const key of ENV_KEYS) {
      savedEnv[key] = process.env[key];
    }
    process.env.MESH_REGISTRY_SCHEDULERS = "off";
    process.env.MESH_REGISTRY_WRITES = "off";
    process.env.MESH_REGISTRY_OWNED_IDENTITIES = "";
    process.env.MESH_REGISTRY_PORTS_YAML = path.join(fixture.dir, "ports.yaml");
    process.env.MESH_REGISTRY_INVENTORY = path.join(fixture.dir, "inventory.json");
    process.env.MESH_REGISTRY_SYSADMIN_CONFIG = path.join(fixture.dir, "sysadmin.json");
    process.env.MESH_REGISTRY_TIMEOUT_MS = "200";
    process.env.SERVICE_REGISTRY_URL = "http://registry.test";
    process.env.TERRAIN_URL = "http://terrain.test";
    originalFetch = globalThis.fetch;
    fetchMock = jest.fn();
    globalThis.fetch = fetchMock as any;
  });

  afterEach(() => {
    globalThis.fetch = originalFetch;
    for (const key of ENV_KEYS) {
      const value = savedEnv[key];
      if (value === undefined) {
        delete process.env[key];
      } else {
        process.env[key] = value;
      }
    }
    fixture.cleanup();
  });

  async function startBroker(): Promise<{ broker: ServiceBroker; emitted: Array<{ name: string; payload: any }> }> {
    const broker = new ServiceBroker({
      logger: false,
      transporter: null,
      validator: true,
      internalServices: false,
      internalMiddlewares: true,
    });
    broker.createService(MeshService);
    await broker.start();
    await broker.waitForServices("mesh");
    const emitted: Array<{ name: string; payload: any }> = [];
    const originalEmit = broker.emit.bind(broker);
    (broker as any).emit = (name: string, payload: any, opts?: any) => {
      emitted.push({ name, payload });
      return originalEmit(name, payload, opts);
    };
    return { broker, emitted };
  }

  it("returns a shadow-mode status snapshot from the declarative inventory", async () => {
    const { broker } = await startBroker();
    try {
      const status: any = await broker.call("mesh.status");
      expect(status).toMatchObject({
        service: "moleculer-mesh-registry",
        namespace: "mesh-registry",
        mode: "shadow",
        writesEnabled: false,
        ownedIdentities: [],
        heartbeat: { intervalMs: 20000, selfIdentity: "moleculer-mesh-registry" },
      });
      expect(status.inventory).toMatchObject({ count: 3, twins: 1, nonTwins: 2 });
      expect(status.inventory.names).toEqual(["nebula", "terrain", "redis"]);
    } finally {
      await broker.stop();
    }
  });

  it("emits online/offline transition events exactly once via mesh.probe", async () => {
    let terrainOnline = true;
    fetchMock.mockImplementation(async (url: string) => {
      if (String(url).includes(":8084/")) {
        return terrainOnline
          ? jsonResponse(200, { ok: true })
          : jsonResponse(503, { error: "down" });
      }
      return jsonResponse(200, { ok: true });
    });
    const { broker, emitted } = await startBroker();
    try {
      const first: any = await broker.call("mesh.probe");
      expect(first.transitions).toEqual({ online: [], offline: [] });
      expect(emitted.filter((e) => e.name.startsWith("mesh.service."))).toHaveLength(0);

      terrainOnline = false;
      const second: any = await broker.call("mesh.probe");
      expect(second.transitions.offline).toEqual(["terrain"]);
      expect(emitted.filter((e) => e.name === "mesh.service.offline")).toHaveLength(1);

      const third: any = await broker.call("mesh.probe");
      expect(third.transitions.offline).toEqual([]);
      expect(emitted.filter((e) => e.name === "mesh.service.offline")).toHaveLength(1);

      terrainOnline = true;
      const fourth: any = await broker.call("mesh.probe");
      expect(fourth.transitions.online).toEqual(["terrain"]);
      expect(emitted.filter((e) => e.name === "mesh.service.online")).toHaveLength(1);

      const status: any = await broker.call("mesh.status");
      expect(status.probe.lastAt).toBeTruthy();
      expect(status.probe.results).toHaveLength(3);
    } finally {
      await broker.stop();
    }
  });

  it("keeps catalog sync in shadow mode by default with no Registry writes", async () => {
    const { broker, emitted } = await startBroker();
    try {
      const result: any = await broker.call("mesh.catalog.sync");
      expect(result.mode).toBe("shadow");
      expect(result.planned).toEqual(["moleculer-mesh-registry", "moleculer-nebula", "terrain"]);
      expect(result.counts).toEqual({ registered: 0, failed: 0, skipped: 3 });
      expect(fetchMock).not.toHaveBeenCalled();
      expect(emitted.filter((e) => e.name === "mesh.catalog.synced")).toHaveLength(1);
    } finally {
      await broker.stop();
    }
  });

  it("registers only self and owned identities idempotently when writes are enabled", async () => {
    process.env.MESH_REGISTRY_WRITES = "true";
    process.env.MESH_REGISTRY_OWNED_IDENTITIES = "moleculer-nebula";
    const services = new Map<string, { id: number }>();
    let nextId = 200;
    const payloads: any[] = [];
    fetchMock.mockImplementation(async (url: string, init?: any) => {
      if (String(url).endsWith("/api/v1/registry/register")) {
        const body = JSON.parse(init.body);
        payloads.push(body);
        if (!services.has(body.serviceName)) {
          services.set(body.serviceName, { id: nextId++ });
        }
        return jsonResponse(200, { success: true, serviceId: services.get(body.serviceName)!.id });
      }
      return jsonResponse(200, { ok: true });
    });
    const { broker } = await startBroker();
    try {
      const first: any = await broker.call("mesh.catalog.sync");
      const second: any = await broker.call("mesh.catalog.sync");
      expect(first.counts).toEqual({ registered: 2, failed: 0, skipped: 0 });
      expect(second.counts).toEqual({ registered: 2, failed: 0, skipped: 0 });
      expect(first.results.map((r: any) => `${r.serviceName}:${r.serviceId}`)).toEqual([
        "moleculer-mesh-registry:200",
        "moleculer-nebula:201",
      ]);
      expect(second.results.map((r: any) => r.serviceId)).toEqual([200, 201]);
      expect(Array.from(services.keys()).sort()).toEqual([
        "moleculer-mesh-registry",
        "moleculer-nebula",
      ]);
      const nebulaPayload = payloads.find((p) => p.serviceName === "moleculer-nebula");
      expect(nebulaPayload.metadata).toMatchObject({
        incumbent: "typescript/nebula-srv",
        twinName: "nebula",
        cutoverState: "cutover",
      });
      const selfPayload = payloads.find((p) => p.serviceName === "moleculer-mesh-registry");
      expect(selfPayload.metadata.cutoverState).toBe("shadow");
    } finally {
      await broker.stop();
    }
  });

  it("enforces ownership and shadow mode in heartbeat/deregister actions and fails soft", async () => {
    fetchMock.mockImplementation(async () => jsonResponse(200, { message: "ok" }));
    let { broker, emitted } = await startBroker();
    try {
      const shadow: any = await broker.call("mesh.heartbeat.send", { name: "moleculer-nebula" });
      expect(shadow).toMatchObject({ ok: false, skipped: true });
      expect(shadow.reason).toContain("shadow");
      expect(fetchMock).not.toHaveBeenCalled();
    } finally {
      await broker.stop();
    }

    process.env.MESH_REGISTRY_WRITES = "true";
    process.env.MESH_REGISTRY_OWNED_IDENTITIES = "moleculer-nebula";
    ({ broker, emitted } = await startBroker());
    try {
      const notOwned: any = await broker.call("mesh.heartbeat.send", { name: "terrain" });
      expect(notOwned).toMatchObject({ ok: false, skipped: true, reason: "not in ownership list" });
      expect(fetchMock).not.toHaveBeenCalled();

      const ok: any = await broker.call("mesh.heartbeat.send", { name: "moleculer-nebula" });
      expect(ok).toMatchObject({ name: "moleculer-nebula", ok: true });
      expect(fetchMock).toHaveBeenCalledWith(
        "http://registry.test/api/v1/registry/heartbeat/moleculer-nebula",
        expect.objectContaining({ method: "POST" })
      );

      fetchMock.mockImplementation(async () => jsonResponse(500, { message: "registry unavailable" }));
      const failed: any = await broker.call("mesh.heartbeat.send", { name: "moleculer-nebula" });
      expect(failed.ok).toBe(false);
      expect(failed.error).toContain("registry unavailable");
      expect(emitted.filter((e) => e.name === "mesh.registry.error")).toHaveLength(1);

      const skippedDeregister: any = await broker.call("mesh.deregister", { name: "terrain" });
      expect(skippedDeregister).toMatchObject({ ok: false, skipped: true });
    } finally {
      await broker.stop();
    }
  });

  it("sends graceful deregister on stop for owned identities but never in canary-only mode", async () => {
    fetchMock.mockImplementation(async () => jsonResponse(200, { ok: true }));
    let started = await startBroker();
    await started.broker.stop();
    expect(fetchMock).not.toHaveBeenCalled();

    process.env.MESH_REGISTRY_WRITES = "true";
    process.env.MESH_REGISTRY_OWNED_IDENTITIES = "moleculer-nebula";
    fetchMock.mockClear();
    started = await startBroker();
    await started.broker.stop();
    const urls = fetchMock.mock.calls.map((call) => String(call[0]));
    expect(urls).toContain(
      "http://registry.test/api/v1/registry/deregister/moleculer-nebula/graceful"
    );
    expect(urls).toContain(
      "http://registry.test/api/v1/registry/deregister/moleculer-mesh-registry/graceful"
    );
    expect(urls).toHaveLength(2);
  });

  it("runs mesh.reconcile against catalogs and emits the contradiction event on drift)", async () => {
    let registryPort = 4101;
    fetchMock.mockImplementation(async (url: string) => {
      const parsed = new URL(String(url));
      if (parsed.pathname === "/api/v1/services") {
        return jsonResponse(200, {
          data: [
            { name: "moleculer-nebula", default_port: registryPort, status: "HEALTHY" },
            { name: "terrain", default_port: 8084, status: "HEALTHY" },
          ],
          meta: { page: 0, last_page: 0, total: 2 },
        });
      }
      if (parsed.pathname === "/api/v1/runnable-services") {
        return jsonResponse(200, {
          data: [
            { name: "nebula-srv", port: 3101, status: "ONLINE" },
            { name: "terrain", port: 8084, status: "ONLINE" },
            { name: "redis", port: 6379, status: "ONLINE" },
          ],
          meta: { page: 0, last_page: 0, total: 3 },
        });
      }
      if (parsed.pathname === "/api/v1/mcp-servers") {
        return jsonResponse(200, { data: [], meta: { page: 0, last_page: 0, total: 0 } });
      }
      return jsonResponse(404, { error: "not found" });
    });
    const { broker, emitted } = await startBroker();
    try {
      const clean: any = await broker.call("mesh.reconcile");
      expect(clean.ok).toBe(true);
      expect(clean.contradictions).toBe(0);
      expect(emitted.filter((e) => e.name === "mesh.reconcile.contradiction")).toHaveLength(0);

      registryPort = 4199;
      const drift: any = await broker.call("mesh.reconcile");
      expect(drift.ok).toBe(false);
      expect(drift.portMismatches).toContainEqual({
        service: "nebula",
        expected: 4101,
        actual: 4199,
        catalog: "registry",
      });
      expect(emitted.filter((e) => e.name === "mesh.reconcile.contradiction")).toHaveLength(1);
      const status: any = await broker.call("mesh.status");
      expect(status.reconcile.lastSummary.ok).toBe(false);
    } finally {
      await broker.stop();
    }
  });
});
