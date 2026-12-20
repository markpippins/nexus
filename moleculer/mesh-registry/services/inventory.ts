import { existsSync, readFileSync } from "node:fs";
import { InventoryEntry, ProbeScope, ServiceKind } from "./types.js";
import { twinRegistryName } from "./ownership.js";

export interface PortRow {
  port: number;
  name: string;
  namespace?: string;
  incumbent?: string;
  incumbentPort?: number;
  section: "infra" | "canary";
}

export interface InventoryDataEntry {
  name: string;
  port?: number;
  healthPath?: string;
  healthUrl?: string;
  kind?: ServiceKind;
  probeScope?: ProbeScope;
  healthCmd?: string;
  registryName?: string;
  incumbent?: string;
  metadata?: Record<string, unknown>;
}

export interface InventoryData {
  targetHost?: string;
  twinHealthPaths?: Record<string, string>;
  entries?: InventoryDataEntry[];
}

export interface InventoryOptions {
  portsYamlPath: string;
  inventoryPath: string;
  targetHost?: string;
}

function unquote(value: string): string {
  const v = value.trim();
  if ((v.startsWith('"') && v.endsWith('"')) || (v.startsWith("'") && v.endsWith("'"))) {
    return v.slice(1, -1);
  }
  return v;
}

/**
 * Minimal parser for moleculer/ports.yaml. Avoids adding a YAML dependency to
 * the app; only the infra/canary row fields needed by the inventory are read.
 */
export function parsePortsYaml(text: string): PortRow[] {
  const rows: PortRow[] = [];
  let section: "infra" | "canary" | null = null;
  let current: Partial<PortRow> | null = null;

  const flush = () => {
    if (current && current.port !== undefined && current.name && current.section) {
      rows.push(current as PortRow);
    }
    current = null;
  };

  for (const rawLine of text.split(/\r?\n/)) {
    const line = rawLine.replace(/#.*$/, "");
    if (!line.trim()) {
      continue;
    }
    const top = line.match(/^([A-Za-z_][\w-]*):\s*$/);
    if (top) {
      flush();
      section = top[1] === "infra" || top[1] === "canary" ? top[1] : null;
      continue;
    }
    if (!section) {
      continue;
    }
    const start = line.match(/^\s*-\s+port:\s*(\d+)\s*$/);
    if (start) {
      flush();
      current = { port: Number(start[1]), section };
      continue;
    }
    if (!current) {
      continue;
    }
    const field = line.match(/^\s+([a-z_]+):\s*(.*?)\s*$/);
    if (!field) {
      continue;
    }
    const [, key, value] = field;
    if (key === "name") {
      current.name = unquote(value);
    } else if (key === "namespace") {
      current.namespace = unquote(value);
    } else if (key === "incumbent") {
      current.incumbent = unquote(value);
    } else if (key === "incumbent_port" && value) {
      current.incumbentPort = Number(value);
    }
  }
  flush();
  return rows;
}

export function loadInventory(options: InventoryOptions): InventoryEntry[] {
  const portsText = readFileSync(options.portsYamlPath, "utf-8");
  const rows = parsePortsYaml(portsText);
  const data = JSON.parse(readFileSync(options.inventoryPath, "utf-8")) as InventoryData;
  const targetHost = options.targetHost || data.targetHost || "localhost";
  const twinHealthPaths = data.twinHealthPaths || {};
  const entries: InventoryEntry[] = [];

  for (const row of rows) {
    if (row.section !== "canary") {
      continue;
    }
    const healthPath = twinHealthPaths[row.name] || "/health";
    entries.push({
      name: row.name,
      registryName: twinRegistryName(row.name),
      twinName: row.name,
      incumbent: row.incumbent,
      incumbentPort: row.incumbentPort,
      port: row.port,
      healthPath,
      healthUrl: `http://${targetHost}:${row.port}${healthPath}`,
      kind: "moleculer-twin",
      probeScope: "http",
      source: "ports.yaml",
      contract: row.incumbent ? `${row.incumbent}/openapi.yaml` : undefined,
    });
  }

  for (const raw of data.entries || []) {
    if (!raw.name) {
      continue;
    }
    const probeScope: ProbeScope = raw.probeScope || "http";
    const port = raw.port !== undefined ? Number(raw.port) : undefined;
    const healthPath = raw.healthPath || "/health";
    let healthUrl = raw.healthUrl || "";
    if (!healthUrl && probeScope === "http" && port !== undefined) {
      healthUrl = `http://${targetHost}:${port}${healthPath}`;
    }
    entries.push({
      name: raw.name,
      registryName: raw.registryName || raw.name,
      port,
      healthPath,
      healthUrl,
      kind: raw.kind || "application",
      probeScope,
      healthCmd: raw.healthCmd,
      incumbent: raw.incumbent,
      source: "inventory.json",
      metadata: raw.metadata,
    });
  }

  return entries;
}

export function inventoryFileExists(path: string): boolean {
  return existsSync(path);
}
