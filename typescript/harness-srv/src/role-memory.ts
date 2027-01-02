/** Readiness for /run-direct. Use one authority per probe, never a fallback
 * from an unavailable JVM core to the legacy Redis-backed service. */
interface RoleMemoryReadiness {
  status: "ok" | "degraded" | "unavailable";
  last_updated: string | null;
  procedure_count: number;
  role_index_count: number;
  role_index_present: boolean;
  stale: boolean;
  reason?: string;
}

function unavailable(reason: string): RoleMemoryReadiness {
  return {
    status: "unavailable", last_updated: null, procedure_count: 0,
    role_index_count: 0, role_index_present: false, stale: true, reason,
  };
}

function isObject(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function positiveCount(value: unknown): number {
  return typeof value === "number" && Number.isSafeInteger(value) && value > 0 ? value : 0;
}

function usableIndex(cards: unknown): cards is { slug: string; summary: string; updatedAt?: string }[] {
  return Array.isArray(cards) && cards.length > 0 && cards.every(card =>
    typeof card?.slug === "string" && card.slug.trim() &&
    typeof card.summary === "string" && card.summary.trim()
  );
}

export async function checkRoleMemoryReadiness(role: string, scoped: boolean): Promise<RoleMemoryReadiness> {
  const core = process.env.NEXUS_CORE_URL;
  const base = (core || process.env.ROLE_MEMORY_URL || "http://localhost:3500").replace(/\/+$/, "");
  const healthPath = core ? "/actuator/health" : "/health";
  const indexPath = core ? "/api/memory/procedures" : "/procedures";
  // One deadline for headers and bodies of both requests.
  const options = { signal: AbortSignal.timeout(3000), redirect: "error" as const };
  try {
    const resp = await fetch(base + healthPath, options);
    if (!resp.ok) return unavailable(`role-memory ${healthPath} HTTP ${resp.status}`);
    const health = await resp.json();
    if (!isObject(health)) return unavailable("invalid role-memory health response");
    const indexResponse = await fetch(`${base}${indexPath}/${encodeURIComponent(role)}`, options);
    if (!indexResponse.ok) return unavailable(`role index HTTP ${indexResponse.status}`);
    const index = await indexResponse.json();

    if (core) {
      // The JVM reads the authoritative role index directly. Its counts are
      // role-local, unlike the legacy cache's global /health counters.
      if (!isObject(index)) return unavailable("invalid JVM procedure response");
      const cards = index.procedures;
      if (index.role !== role || !usableIndex(cards) || index.count !== cards.length) {
        return unavailable(`invalid or empty procedure index for '${role}'`);
      }
      if (scoped && !cards.some(card => card.slug === "contained-environment")) {
        return unavailable("missing contained-environment procedure");
      }
      const stale = Boolean(health.stale || index.stale);
      const degraded = stale || health.status !== "UP";
      const newest = cards.map(card => Date.parse(card.updatedAt ?? ""))
        .filter(Number.isFinite).reduce((a, b) => Math.max(a, b), 0);
      return {
        status: degraded ? "degraded" : "ok",
        last_updated: newest ? new Date(newest).toISOString() : null,
        procedure_count: cards.length, role_index_count: 1,
        role_index_present: true, stale,
        reason: degraded ? "JVM core unhealthy or procedure index stale" : undefined,
      };
    }

    const stale = Boolean(health.stale);
    const present = usableIndex(index);
    const procedureCount = positiveCount(health.procedureCount ?? health.procedure_count);
    const roleIndexCount = positiveCount(health.roleIndexCount ?? health.role_index_count);
    const updated = health.lastUpdated ?? health.last_updated;
    const degraded = stale || health.status !== "ok" || !present ||
      procedureCount < 1 || roleIndexCount < 1;
    return {
      status: degraded ? "degraded" : "ok",
      last_updated: typeof updated === "string" ? updated : null,
      procedure_count: procedureCount, role_index_count: roleIndexCount,
      role_index_present: present, stale,
      reason: degraded
        ? (!present ? `role index for '${role}' missing/empty` : "role-memory cache stale/degraded")
        : undefined,
    };
  } catch {
    return unavailable("role-memory unreachable or invalid response");
  }
}
