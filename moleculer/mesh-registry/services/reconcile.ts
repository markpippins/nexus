import { readFileSync } from "node:fs";
import { FetchLike } from "./probe.js";
import { InventoryEntry, ProbeResult, ReconcileReport, RegistryService } from "./types.js";

export interface CatalogResult {
  items: RegistryService[];
  errors: string[];
  available: boolean;
}

export interface SysadminResult {
  items: RegistryService[];
  error?: string;
}

export interface ReconcileInput {
  inventory: InventoryEntry[];
  probes?: ProbeResult[];
  registry: CatalogResult;
  terrain: CatalogResult;
  sysadmin: SysadminResult;
  generatedAt?: string;
}

export function normalizeName(name: string): string {
  return String(name || "")
    .trim()
    .toLowerCase();
}

export function baseName(name: string): string {
  let n = normalizeName(name);
  for (const suffix of ["-service", "-srv", "-mcp", "-server"]) {
    if (n.endsWith(suffix)) {
      n = n.slice(0, -suffix.length);
    }
  }
  return n;
}

function incumbentLeaf(incumbent?: string): string | undefined {
  if (!incumbent) {
    return undefined;
  }
  const parts = incumbent.split("/");
  return parts[parts.length - 1] || undefined;
}

function normalizedStatus(raw?: string): "online" | "offline" | "unknown" {
  const value = String(raw || "")
    .trim()
    .toUpperCase();
  if (["ONLINE", "HEALTHY", "UP", "RUNNING"].includes(value)) {
    return "online";
  }
  if (["OFFLINE", "UNHEALTHY", "DOWN", "STOPPED"].includes(value)) {
    return "offline";
  }
  return "unknown";
}

function parseItems(raw: any): any[] {
  if (Array.isArray(raw)) {
    return raw;
  }
  if (raw && Array.isArray(raw.data)) {
    return raw.data;
  }
  if (raw && Array.isArray(raw.items)) {
    return raw.items;
  }
  return [];
}

async function fetchPaged(
  fetchImpl: FetchLike,
  baseUrl: string,
  path: string,
  timeoutMs: number
): Promise<any[]> {
  const items: any[] = [];
  const base = baseUrl.replace(/\/+$/, "");
  for (let page = 0; page < 50; page += 1) {
    const controller = new AbortController();
    let timer: NodeJS.Timeout | undefined;
    const timeout = new Promise<never>((_, reject) => {
      timer = setTimeout(() => {
        controller.abort();
        reject(new Error(`timeout after ${timeoutMs}ms`));
      }, timeoutMs);
    });
    try {
      const res = await Promise.race([
        fetchImpl(`${base}${path}?page=${page}&per_page=100`, {
          method: "GET",
          signal: controller.signal,
        }),
        timeout,
      ]);
      if (!res?.ok) {
        throw new Error(`HTTP ${res?.status ?? "error"} for ${path}`);
      }
      const raw = await readJson(res);
      const pageItems = parseItems(raw);
      items.push(...pageItems);
      const meta = raw && typeof raw === "object" ? raw.meta : undefined;
      if (
        !meta ||
        meta.last_page === undefined ||
        meta.last_page === null ||
        page >= Number(meta.last_page) ||
        pageItems.length === 0
      ) {
        break;
      }
    } finally {
      if (timer) {
        clearTimeout(timer);
      }
    }
  }
  return items;
}

async function readJson(res: any): Promise<any> {
  try {
    if (typeof res.text === "function") {
      const text = await res.text();
      return text ? JSON.parse(text) : null;
    }
    if (typeof res.json === "function") {
      return await res.json();
    }
  } catch {
    return null;
  }
  return null;
}

function toService(raw: any): RegistryService {
  const portRaw = raw?.default_port ?? raw?.defaultPort ?? raw?.port ?? 0;
  const rawStatus = raw?.healthState ?? raw?.health_state ?? raw?.status;
  const status =
    rawStatus && !["ACTIVE", "INACTIVE", "ARCHIVED"].includes(String(rawStatus).toUpperCase())
      ? String(rawStatus)
      : undefined;
  return {
    id: raw?.id !== undefined ? Number(raw.id) : undefined,
    name: String(raw?.name ?? raw?.serviceName ?? raw?.id ?? ""),
    port: Number(portRaw) || 0,
    status,
  };
}

async function fetchCatalog(
  fetchImpl: FetchLike,
  baseUrl: string,
  paths: string[],
  timeoutMs: number
): Promise<CatalogResult> {
  const items: RegistryService[] = [];
  const errors: string[] = [];
  for (const path of paths) {
    try {
      const rawItems = await fetchPaged(fetchImpl, baseUrl, path, timeoutMs);
      for (const raw of rawItems) {
        const svc = toService(raw);
        if (svc.name) {
          items.push(svc);
        }
      }
    } catch (err: any) {
      errors.push(`${path}: ${String(err?.message ?? err)}`);
    }
  }
  return { items, errors, available: errors.length === 0 };
}

export async function fetchRegistryCatalog(
  fetchImpl: FetchLike,
  baseUrl: string,
  timeoutMs = 3000
): Promise<CatalogResult> {
  return fetchCatalog(fetchImpl, baseUrl, ["/api/v1/services"], timeoutMs);
}

export async function fetchTerrainCatalog(
  fetchImpl: FetchLike,
  baseUrl: string,
  timeoutMs = 3000
): Promise<CatalogResult> {
  return fetchCatalog(
    fetchImpl,
    baseUrl,
    ["/api/v1/runnable-services", "/api/v1/mcp-servers"],
    timeoutMs
  );
}

export function loadSysadminConfig(path: string): SysadminResult {
  try {
    const data = JSON.parse(readFileSync(path, "utf-8")) as {
      services?: Array<Record<string, any>>;
    };
    const items: RegistryService[] = [];
    for (const svc of data.services || []) {
      const name = String(svc.id ?? svc.name ?? "");
      if (name) {
        items.push({ name, port: Number(svc.port) || 0 });
      }
    }
    return { items };
  } catch (err: any) {
    return { items: [], error: `sysadmin config unavailable: ${String(err?.message ?? err)}` };
  }
}

function indexServices(items: RegistryService[]) {
  const exact = new Map<string, RegistryService>();
  const base = new Map<string, RegistryService>();
  for (const item of items) {
    const n = normalizeName(item.name);
    if (!exact.has(n)) {
      exact.set(n, item);
    }
    const b = baseName(item.name);
    if (!base.has(b)) {
      base.set(b, item);
    }
  }
  return { exact, base };
}

function findService(
  index: { exact: Map<string, RegistryService>; base: Map<string, RegistryService> },
  names: Array<string | undefined>
): RegistryService | undefined {
  for (const name of names) {
    if (!name) {
      continue;
    }
    const exact = index.exact.get(normalizeName(name));
    if (exact) {
      return exact;
    }
  }
  for (const name of names) {
    if (!name) {
      continue;
    }
    const base = index.base.get(baseName(name));
    if (base) {
      return base;
    }
  }
  return undefined;
}

export function reconcile(input: ReconcileInput): ReconcileReport {
  const generatedAt = input.generatedAt ?? new Date().toISOString();
  const registryIndex = indexServices(input.registry.items);
  const terrainIndex = indexServices(input.terrain.items);
  const sysadminIndex = indexServices(input.sysadmin.items);
  const probes = new Map<string, ProbeResult>();
  for (const probe of input.probes || []) {
    probes.set(normalizeName(probe.name), probe);
    probes.set(normalizeName(probe.registryName), probe);
  }

  const coverageGaps: ReconcileReport["coverageGaps"] = [];
  const portMismatches: ReconcileReport["portMismatches"] = [];
  const statusContradictions: ReconcileReport["statusContradictions"] = [];
  const matchedRegistry = new Set<RegistryService>();
  const matchedTerrain = new Set<RegistryService>();

  for (const entry of input.inventory) {
    const leaf = incumbentLeaf(entry.incumbent);
    const registry = findService(registryIndex, [
      entry.registryName,
      entry.name,
      entry.twinName,
      leaf,
      entry.incumbent,
    ]);
    const terrain = findService(terrainIndex, [
      leaf,
      entry.incumbent,
      entry.name,
      entry.twinName,
      entry.registryName,
    ]);
    if (registry) {
      matchedRegistry.add(registry);
    }
    if (terrain) {
      matchedTerrain.add(terrain);
    }

    const needsRegistry = entry.kind !== "infrastructure";
    if (needsRegistry && !registry) {
      coverageGaps.push({ service: entry.name, missing: "registry" });
    }
    if (!terrain) {
      coverageGaps.push({ service: entry.name, missing: "terrain" });
    }

    if (registry && entry.port && registry.port && registry.port !== entry.port) {
      portMismatches.push({
        service: entry.name,
        expected: entry.port,
        actual: registry.port,
        catalog: "registry",
      });
    }
    const expectedTerrainPort = entry.incumbentPort ?? entry.port;
    if (terrain && expectedTerrainPort && terrain.port && terrain.port !== expectedTerrainPort) {
      portMismatches.push({
        service: entry.name,
        expected: expectedTerrainPort,
        actual: terrain.port,
        catalog: "terrain",
      });
    }

    const sysadmin = findService(sysadminIndex, [
      leaf,
      entry.incumbent,
      entry.name,
      entry.twinName,
      entry.registryName,
    ]);
    if (
      sysadmin &&
      expectedTerrainPort &&
      sysadmin.port &&
      sysadmin.port !== expectedTerrainPort
    ) {
      portMismatches.push({
        service: entry.name,
        expected: expectedTerrainPort,
        actual: sysadmin.port,
        catalog: "sysadmin",
      });
    }

    const probe = probes.get(normalizeName(entry.name)) || probes.get(normalizeName(entry.registryName));
    const sources: Record<string, string> = {};
    if (probe && probe.status !== "unsupported_from_host") {
      sources.probe = probe.status;
    }
    const registryStatus = normalizedStatus(registry?.status);
    if (registryStatus !== "unknown") {
      sources.registry = registryStatus;
    }
    const terrainStatus = normalizedStatus(terrain?.status);
    if (terrainStatus !== "unknown") {
      sources.terrain = terrainStatus;
    }
    if (new Set(Object.values(sources)).size > 1) {
      statusContradictions.push({ service: entry.name, sources });
    }
  }

  const registryOnly = input.registry.items
    .filter((item) => !matchedRegistry.has(item))
    .map((item) => item.name)
    .sort();
  const terrainOnly = input.terrain.items
    .filter((item) => !matchedTerrain.has(item))
    .map((item) => item.name)
    .sort();

  const errors = [...input.registry.errors, ...input.terrain.errors];
  if (input.sysadmin.error) {
    errors.push(input.sysadmin.error);
  }
  const contradictions =
    coverageGaps.length + portMismatches.length + statusContradictions.length;

  return {
    generatedAt,
    counts: {
      inventory: input.inventory.length,
      registry: input.registry.items.length,
      terrain: input.terrain.items.length,
      sysadmin: input.sysadmin.items.length,
    },
    availability: {
      registry: input.registry.available,
      terrain: input.terrain.available,
      sysadmin: !input.sysadmin.error,
    },
    coverageGaps,
    portMismatches,
    statusContradictions,
    registryOnly,
    terrainOnly,
    contradictions,
    ok: contradictions === 0 && errors.length === 0,
    errors,
  };
}
