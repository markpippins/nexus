/**
 * mesh-registry — TypeSpec Models
 *
 * Own contract for moleculer/mesh-registry (non-canary infra app). No
 * incumbent service exists; these are the HTTP alias envelopes. Internal
 * broker action/event payloads are not part of this wire contract.
 */
namespace org.nexus.meshregistry {

  model HealthResponse {
    status: "ok";
    timestamp: utcDateTime;
    service: "moleculer-mesh-registry";
    mode: "shadow" | "live";
  }

  model ProbeRequest {}

  model ProbeResponse {
    checkedAt: utcDateTime;
    results: ProbeResult[];
    transitions: ProbeTransitions;
  }

  model ProbeResult {
    name: string;
    registryName: string;
    kind: string;
    probeScope: "http" | "host";
    status: "online" | "offline" | "unsupported_from_host";
    checkedAt: utcDateTime;
    healthUrl?: string;
    httpStatus?: int32;
    error?: string;
  }

  model ProbeTransitions {
    online: string[];
    offline: string[];
  }

  model StatusResponse {
    service: "moleculer-mesh-registry";
    namespace: string;
    mode: "shadow" | "live";
    writesEnabled: boolean;
    ownedIdentities: string[];
    inventory: InventorySnapshot;
    probe: ProbeSnapshot;
    heartbeat: HeartbeatSnapshot;
    reconcile: ReconcileSnapshot;
    lastSync: SyncResponse | null;
  }

  model InventorySnapshot {
    count: int32;
    twins: int32;
    nonTwins: int32;
    names: string[];
  }

  model ProbeSnapshot {
    lastAt: utcDateTime | null;
    results: ProbeResult[];
  }

  model HeartbeatSnapshot {
    intervalMs: int32;
    selfIdentity: string;
  }

  model ReconcileSnapshot {
    intervalMs: int32;
    last: ReconcileReport | null;
    lastSummary: ReconcileSummary | null;
  }

  model ReconcileSummary {
    generatedAt: utcDateTime;
    ok: boolean;
    contradictions: int32;
  }

  model SyncResponse {
    mode: "shadow" | "live";
    writesEnabled: boolean;
    ownedIdentities: string[];
    planned: string[];
    results: SyncResult[];
    counts: SyncCounts;
  }

  model SyncResult {
    serviceName: string;
    ok: boolean;
    skipped?: boolean;
    status?: int32;
    serviceId?: int32;
    error?: string;
  }

  model SyncCounts {
    registered: int32;
    failed: int32;
    skipped: int32;
  }

  model ReconcileReport {
    generatedAt: utcDateTime;
    counts: ReconcileCounts;
    availability: ReconcileAvailability;
    coverageGaps: CoverageGap[];
    portMismatches: PortMismatch[];
    statusContradictions: StatusContradiction[];
    registryOnly: string[];
    terrainOnly: string[];
    contradictions: int32;
    ok: boolean;
    errors: string[];
  }

  model ReconcileCounts {
    inventory: int32;
    registry: int32;
    terrain: int32;
    sysadmin: int32;
  }

  model ReconcileAvailability {
    registry: boolean;
    terrain: boolean;
    sysadmin: boolean;
  }

  model CoverageGap {
    service: string;
    missing: string;
  }

  model PortMismatch {
    service: string;
    expected: int32;
    actual: int32;
    catalog: string;
  }

  model StatusContradiction {
    service: string;
    sources: Record<string>;
  }

  model IdentityRequest {
    name: string;
  }

  model IdentityResult {
    name: string;
    ok: boolean;
    skipped?: boolean;
    reason?: string;
    status?: int32;
    error?: string;
  }
}
