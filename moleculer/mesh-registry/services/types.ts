export type ServiceKind =
  | "moleculer-twin"
  | "application"
  | "mcp_server"
  | "infrastructure"
  | "mesh-registry";

export type ProbeScope = "http" | "host";

export type ProbeStatus = "online" | "offline" | "unsupported_from_host";

export interface InventoryEntry {
  name: string;
  /** Registry service name. Twins use moleculer-<ports.yaml name>. */
  registryName: string;
  twinName?: string;
  incumbent?: string;
  incumbentPort?: number;
  port?: number;
  healthPath: string;
  healthUrl: string;
  kind: ServiceKind;
  probeScope: ProbeScope;
  healthCmd?: string;
  source: "ports.yaml" | "inventory.json" | "self";
  contract?: string;
  metadata?: Record<string, unknown>;
}

export interface ProbeResult {
  name: string;
  registryName: string;
  kind: ServiceKind;
  probeScope: ProbeScope;
  status: ProbeStatus;
  checkedAt: string;
  healthUrl?: string;
  httpStatus?: number;
  error?: string;
}

export interface RegistryService {
  id?: number;
  name: string;
  port: number;
  status?: string;
  healthState?: string;
}

export interface ReconcileReport {
  generatedAt: string;
  counts: {
    inventory: number;
    registry: number;
    terrain: number;
    sysadmin: number;
  };
  availability: {
    registry: boolean;
    terrain: boolean;
    sysadmin: boolean;
  };
  coverageGaps: Array<{ service: string; missing: string }>;
  portMismatches: Array<{
    service: string;
    expected: number;
    actual: number;
    catalog: string;
  }>;
  statusContradictions: Array<{
    service: string;
    sources: Record<string, string>;
  }>;
  registryOnly: string[];
  terrainOnly: string[];
  contradictions: number;
  ok: boolean;
  errors: string[];
}
