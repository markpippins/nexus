import { Service, ServiceBroker } from "moleculer";
import path from "node:path";
import { loadInventory } from "./inventory.js";
import {
  diffTransitions,
  FetchLike,
  ProbeOptions,
  probeInventory,
  probeEntry,
} from "./probe.js";
import { RegistryClient } from "./registry-client.js";
import {
  fetchRegistryCatalog,
  fetchTerrainCatalog,
  loadSysadminConfig,
  reconcile,
} from "./reconcile.js";
import {
  isOwnedIdentity,
  parseOwnedIdentities,
  SELF_IDENTITY,
} from "./ownership.js";
import {
  InventoryEntry,
  ProbeResult,
  ReconcileReport,
  RegistryService,
} from "./types.js";

const APP_DIR = path.resolve(__dirname, "..");
const REPO_ROOT = path.resolve(__dirname, "../../..");

export interface MeshSettings {
  port: number;
  namespace: string;
  writesEnabled: boolean;
  ownedIdentities: string[];
  registryUrl: string;
  terrainUrl: string;
  portsYamlPath: string;
  inventoryPath: string;
  sysadminConfigPath: string;
  targetHost: string;
  probeIntervalMs: number;
  heartbeatIntervalMs: number;
  reconcileIntervalMs: number;
  timeoutMs: number;
  schedulersEnabled: boolean;
  fetchImpl?: FetchLike;
}

function envFlag(value: string | undefined, fallback = false): boolean {
  if (value === undefined) {
    return fallback;
  }
  return ["1", "true", "yes", "on"].includes(value.trim().toLowerCase());
}

function envNumber(value: string | undefined, fallback: number): number {
  const n = Number(value);
  return Number.isFinite(n) && n > 0 ? n : fallback;
}

function buildSettings(): MeshSettings {
  return {
    port: envNumber(process.env.SERVICE_PORT, 4102),
    namespace: process.env.MESH_REGISTRY_NAMESPACE || "mesh-registry",
    writesEnabled: envFlag(process.env.MESH_REGISTRY_WRITES, false),
    ownedIdentities: parseOwnedIdentities(process.env.MESH_REGISTRY_OWNED_IDENTITIES),
    registryUrl: process.env.SERVICE_REGISTRY_URL || "http://localhost:8085",
    terrainUrl: process.env.TERRAIN_URL || "http://localhost:8084",
    portsYamlPath:
      process.env.MESH_REGISTRY_PORTS_YAML ||
      path.join(REPO_ROOT, "moleculer", "ports.yaml"),
    inventoryPath:
      process.env.MESH_REGISTRY_INVENTORY || path.join(APP_DIR, "inventory.json"),
    sysadminConfigPath:
      process.env.MESH_REGISTRY_SYSADMIN_CONFIG ||
      path.join(REPO_ROOT, "config", "sysadmin-config.json"),
    targetHost: process.env.MESH_REGISTRY_TARGET_HOST || "localhost",
    probeIntervalMs: envNumber(process.env.MESH_REGISTRY_PROBE_INTERVAL_MS, 5 * 60 * 1000),
    heartbeatIntervalMs: envNumber(process.env.MESH_REGISTRY_HEARTBEAT_INTERVAL_MS, 20 * 1000),
    reconcileIntervalMs: envNumber(
      process.env.MESH_REGISTRY_RECONCILE_INTERVAL_MS,
      24 * 60 * 60 * 1000
    ),
    timeoutMs: envNumber(process.env.MESH_REGISTRY_TIMEOUT_MS, 3000),
    schedulersEnabled: process.env.MESH_REGISTRY_SCHEDULERS !== "off",
  };
}

interface SyncResult {
  mode: "shadow" | "live";
  writesEnabled: boolean;
  ownedIdentities: string[];
  planned: string[];
  results: Array<{
    serviceName: string;
    ok: boolean;
    skipped?: boolean;
    status?: number;
    serviceId?: number;
    error?: string;
  }>;
  counts: { registered: number; failed: number; skipped: number };
}

interface MeshStatus {
  service: string;
  namespace: string;
  mode: "shadow" | "live";
  writesEnabled: boolean;
  ownedIdentities: string[];
  inventory: { count: number; twins: number; nonTwins: number; names: string[] };
  probe: { lastAt: string | null; results: ProbeResult[] };
  heartbeat: { intervalMs: number; selfIdentity: string };
  reconcile: {
    intervalMs: number;
    last: ReconcileReport | null;
    lastSummary: { generatedAt: string; ok: boolean; contradictions: number } | null;
  };
  lastSync: SyncResult | null;
}

export default class MeshService extends Service<MeshSettings> {
  private inventory: InventoryEntry[] = [];
  private probeState = new Map<string, ProbeResult>();
  private lastProbeAt: string | null = null;
  private lastReconcile: ReconcileReport | null = null;
  private lastSync: SyncResult | null = null;
  private timers: NodeJS.Timeout[] = [];
  private registryClient!: RegistryClient;
  private fetchImpl!: FetchLike;

  constructor(broker: ServiceBroker) {
    super(broker);
    this.parseServiceSchema({
      name: "mesh",
      settings: buildSettings(),
      actions: {
        probe: {
          async handler() {
            return this.runProbe();
          },
        },
        "catalog.sync": {
          async handler() {
            return this.runCatalogSync();
          },
        },
        reconcile: {
          async handler() {
            return this.runReconcile();
          },
        },
        status: {
          handler() {
            return this.getStatus();
          },
        },
        "heartbeat.send": {
          params: { name: "string" },
          async handler(ctx: any) {
            return this.sendHeartbeat(String(ctx.params.name));
          },
        },
        deregister: {
          params: { name: "string" },
          async handler(ctx: any) {
            return this.deregisterIdentity(String(ctx.params.name));
          },
        },
      },
      started: async () => {
        await this.start();
      },
      stopped: async () => {
        await this.stop();
      },
    });
  }

  private get settingsValue(): MeshSettings {
    return this.settings as MeshSettings;
  }

  private createFetch(): FetchLike {
    const settings = this.settingsValue;
    return settings.fetchImpl ?? (globalThis.fetch as unknown as FetchLike);
  }

  private async start(): Promise<void> {
    const settings = this.settingsValue;
    this.fetchImpl = this.createFetch();
    this.inventory = loadInventory({
      portsYamlPath: settings.portsYamlPath,
      inventoryPath: settings.inventoryPath,
      targetHost: settings.targetHost,
    });
    this.registryClient = new RegistryClient({
      baseUrl: settings.registryUrl,
      fetchImpl: this.fetchImpl,
      timeoutMs: settings.timeoutMs,
    });
    if (!settings.schedulersEnabled) {
      return;
    }
    this.schedule(settings.probeIntervalMs, () => this.runProbe());
    this.schedule(settings.heartbeatIntervalMs, () => this.heartbeatOwned());
    this.schedule(settings.reconcileIntervalMs, () => this.runReconcile());
  }

  private schedule(intervalMs: number, task: () => Promise<unknown>): void {
    const timer = setInterval(() => {
      void task().catch((err: any) => {
        this.broker.emit("mesh.registry.error", {
          operation: "scheduler",
          error: String(err?.message ?? err),
        });
        this.logger.warn(`mesh-registry scheduler error: ${String(err?.message ?? err)}`);
      });
    }, intervalMs);
    this.timers.push(timer);
  }

  private async stop(): Promise<void> {
    for (const timer of this.timers) {
      clearInterval(timer);
    }
    this.timers = [];
    await this.deregisterOnStop();
  }

  private emitRegistryError(operation: string, name: string, error?: string): void {
    this.broker.emit("mesh.registry.error", {
      operation,
      name,
      error: error || "unknown error",
    });
  }

  private selfEntry(): InventoryEntry {
    const settings = this.settingsValue;
    const host = settings.targetHost;
    return {
      name: SELF_IDENTITY,
      registryName: SELF_IDENTITY,
      port: settings.port,
      healthPath: "/api/health",
      healthUrl: `http://${host}:${settings.port}/api/health`,
      kind: "mesh-registry",
      probeScope: "http",
      source: "self",
      metadata: { role: "mesh-registry", cutoverState: "shadow" },
    };
  }

  private managedEntries(): InventoryEntry[] {
    const owned = this.settingsValue.ownedIdentities;
    const entries = this.inventory.filter(
      (entry) => entry.kind !== "infrastructure" && owned.includes(entry.registryName)
    );
    return [this.selfEntry(), ...entries];
  }

  async runProbe(): Promise<{
    checkedAt: string;
    results: ProbeResult[];
    transitions: { online: string[]; offline: string[] };
  }> {
    const settings = this.settingsValue;
    if (!this.inventory.length) {
      this.inventory = loadInventory({
        portsYamlPath: settings.portsYamlPath,
        inventoryPath: settings.inventoryPath,
        targetHost: settings.targetHost,
      });
    }
    const options: ProbeOptions = {
      fetchImpl: this.fetchImpl || this.createFetch(),
      timeoutMs: settings.timeoutMs,
    };
    const report = await probeInventory(this.inventory, options);
    const transitions = diffTransitions(this.probeState, report.results);
    this.probeState = transitions.nextState;
    this.lastProbeAt = report.checkedAt;
    for (const result of transitions.online) {
      this.broker.emit("mesh.service.online", {
        name: result.name,
        registryName: result.registryName,
        checkedAt: result.checkedAt,
      });
    }
    for (const result of transitions.offline) {
      this.broker.emit("mesh.service.offline", {
        name: result.name,
        registryName: result.registryName,
        checkedAt: result.checkedAt,
        error: result.error,
      });
    }
    return {
      checkedAt: report.checkedAt,
      results: report.results,
      transitions: {
        online: transitions.online.map((r) => r.name),
        offline: transitions.offline.map((r) => r.name),
      },
    };
  }

  async runCatalogSync(): Promise<SyncResult> {
    const settings = this.settingsValue;
    const entries = this.inventory.length
      ? this.managedEntries()
      : [this.selfEntry()];
    const planned = [
      SELF_IDENTITY,
      ...this.inventory
        .filter((entry) => entry.kind !== "infrastructure")
        .map((entry) => entry.registryName),
    ];
    const plannedEntries = entries;

    if (!settings.writesEnabled) {
      const result: SyncResult = {
        mode: "shadow",
        writesEnabled: false,
        ownedIdentities: [...settings.ownedIdentities],
        planned,
        results: [],
        counts: { registered: 0, failed: 0, skipped: planned.length },
      };
      this.lastSync = result;
      this.broker.emit("mesh.catalog.synced", {
        mode: result.mode,
        counts: result.counts,
        failed: [],
        planned: result.planned,
      });
      return result;
    }

    const results: SyncResult["results"] = [];
    for (const entry of plannedEntries) {
      const payload = {
        serviceName: entry.registryName,
        port: entry.port,
        endpoint: entry.port ? `http://${settings.targetHost}:${entry.port}` : undefined,
        healthCheck: entry.healthUrl || undefined,
        framework: "Moleculer",
        version: "1.0.0",
        metadata: {
          role: entry.kind === "mesh-registry" ? "mesh-registry" : "moleculer-twin",
          incumbent: entry.incumbent ?? null,
          twinName: entry.twinName ?? null,
          contract: entry.contract ?? null,
          cutoverState: entry.kind === "mesh-registry" ? "shadow" : "cutover",
        },
      };
      const res = await this.registryClient.register(payload);
      results.push({ serviceName: entry.registryName, ...res });
      if (!res.ok) {
        this.emitRegistryError("register", entry.registryName, res.error);
      }
    }
    const registered = results.filter((r) => r.ok).length;
    const failed = results.filter((r) => !r.ok).length;
    const result: SyncResult = {
      mode: "live",
      writesEnabled: true,
      ownedIdentities: [...settings.ownedIdentities],
      planned,
      results,
      counts: { registered, failed, skipped: 0 },
    };
    this.lastSync = result;
    this.broker.emit("mesh.catalog.synced", {
      mode: result.mode,
      counts: result.counts,
      failed: results.filter((r) => !r.ok),
      planned: result.planned,
    });
    return result;
  }

  private async fetchCatalogSafe(
    fetcher: (fetchImpl: FetchLike, baseUrl: string, timeoutMs?: number) => Promise<{
      items: RegistryService[];
      errors: string[];
      available: boolean;
    }>,
    baseUrl: string
  ): Promise<{ items: RegistryService[]; errors: string[]; available: boolean }> {
    const settings = this.settingsValue;
    const fetchImpl = this.fetchImpl || this.createFetch();
    try {
      return await fetcher(fetchImpl, baseUrl, settings.timeoutMs);
    } catch (err: any) {
      return {
        items: [],
        errors: [String(err?.message ?? err)],
        available: false,
      };
    }
  }

  async runReconcile(): Promise<ReconcileReport> {
    const settings = this.settingsValue;
    if (!this.inventory.length) {
      this.inventory = loadInventory({
        portsYamlPath: settings.portsYamlPath,
        inventoryPath: settings.inventoryPath,
        targetHost: settings.targetHost,
      });
    }
    const registry = await this.fetchCatalogSafe(fetchRegistryCatalog, settings.registryUrl);
    const terrain = await this.fetchCatalogSafe(fetchTerrainCatalog, settings.terrainUrl);
    const sysadmin = loadSysadminConfig(settings.sysadminConfigPath);
    const report = reconcile({
      inventory: this.inventory,
      probes: Array.from(this.probeState.values()),
      registry,
      terrain,
      sysadmin,
    });
    this.lastReconcile = report;
    if (report.contradictions > 0) {
      this.broker.emit("mesh.reconcile.contradiction", {
        generatedAt: report.generatedAt,
        counts: report.counts,
        contradictions: report.contradictions,
        coverageGaps: report.coverageGaps,
        portMismatches: report.portMismatches,
        statusContradictions: report.statusContradictions,
      });
    }
    return report;
  }

  async sendHeartbeat(name: string): Promise<{
    name: string;
    ok: boolean;
    skipped?: boolean;
    reason?: string;
    status?: number;
    error?: string;
  }> {
    const settings = this.settingsValue;
    if (!settings.writesEnabled) {
      return { name, ok: false, skipped: true, reason: "writes disabled (shadow mode)" };
    }
    if (!isOwnedIdentity(name, settings.ownedIdentities)) {
      return { name, ok: false, skipped: true, reason: "not in ownership list" };
    }
    if (!this.registryClient) {
      this.registryClient = new RegistryClient({
        baseUrl: settings.registryUrl,
        fetchImpl: this.fetchImpl || this.createFetch(),
        timeoutMs: settings.timeoutMs,
      });
    }
    const result = await this.registryClient.heartbeat(name);
    if (!result.ok) {
      this.emitRegistryError("heartbeat", name, result.error);
    }
    return { name, ...result };
  }

  async deregisterIdentity(name: string): Promise<{
    name: string;
    ok: boolean;
    skipped?: boolean;
    reason?: string;
    status?: number;
    error?: string;
  }> {
    const settings = this.settingsValue;
    if (!settings.writesEnabled) {
      return { name, ok: false, skipped: true, reason: "writes disabled (shadow mode)" };
    }
    if (!isOwnedIdentity(name, settings.ownedIdentities)) {
      return { name, ok: false, skipped: true, reason: "not in ownership list" };
    }
    if (!this.registryClient) {
      this.registryClient = new RegistryClient({
        baseUrl: settings.registryUrl,
        fetchImpl: this.fetchImpl || this.createFetch(),
        timeoutMs: settings.timeoutMs,
      });
    }
    const result = await this.registryClient.deregister(name);
    if (!result.ok) {
      this.emitRegistryError("deregister", name, result.error);
    }
    return { name, ...result };
  }

  private async heartbeatOwned(): Promise<void> {
    const settings = this.settingsValue;
    const identities = [SELF_IDENTITY, ...settings.ownedIdentities];
    for (const identity of identities) {
      await this.sendHeartbeat(identity);
    }
  }

  private async deregisterOnStop(): Promise<void> {
    const settings = this.settingsValue;
    if (!settings.writesEnabled) {
      return;
    }
    const identities = [SELF_IDENTITY, ...settings.ownedIdentities];
    for (const identity of identities) {
      await this.deregisterIdentity(identity);
    }
  }

  getStatus(): MeshStatus {
    const settings = this.settingsValue;
    const twins = this.inventory.filter((entry) => entry.kind === "moleculer-twin").length;
    return {
      service: SELF_IDENTITY,
      namespace: settings.namespace,
      mode: settings.writesEnabled ? "live" : "shadow",
      writesEnabled: settings.writesEnabled,
      ownedIdentities: [...settings.ownedIdentities],
      inventory: {
        count: this.inventory.length,
        twins,
        nonTwins: this.inventory.length - twins,
        names: this.inventory.map((entry) => entry.name),
      },
      probe: {
        lastAt: this.lastProbeAt,
        results: Array.from(this.probeState.values()),
      },
      heartbeat: {
        intervalMs: settings.heartbeatIntervalMs,
        selfIdentity: SELF_IDENTITY,
      },
      reconcile: {
        intervalMs: settings.reconcileIntervalMs,
        last: this.lastReconcile,
        lastSummary: this.lastReconcile
          ? {
              generatedAt: this.lastReconcile.generatedAt,
              ok: this.lastReconcile.ok,
              contradictions: this.lastReconcile.contradictions,
            }
          : null,
      },
      lastSync: this.lastSync,
    };
  }
}

export { probeEntry };
