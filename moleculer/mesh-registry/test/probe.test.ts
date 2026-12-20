import { diffTransitions, probeEntry, probeInventory } from "../services/probe";
import { InventoryEntry, ProbeResult } from "../services/types";

function entry(overrides: Partial<InventoryEntry> = {}): InventoryEntry {
  return {
    name: "terrain",
    registryName: "terrain",
    port: 8084,
    healthPath: "/health",
    healthUrl: "http://localhost:8084/health",
    kind: "application",
    probeScope: "http",
    source: "inventory.json",
    ...overrides,
  };
}

describe("probe behaviour", () => {
  it("reports online for a reachable health endpoint", async () => {
    const fetchImpl = jest.fn().mockResolvedValue({ ok: true, status: 200 });
    const result = await probeEntry(entry(), { fetchImpl });
    expect(result.status).toBe("online");
    expect(result.httpStatus).toBe(200);
    expect(fetchImpl).toHaveBeenCalledWith(
      "http://localhost:8084/health",
      expect.objectContaining({ method: "GET" })
    );
  });

  it("reports offline for a non-2xx response", async () => {
    const fetchImpl = jest.fn().mockResolvedValue({ ok: false, status: 503 });
    const result = await probeEntry(entry(), { fetchImpl });
    expect(result.status).toBe("offline");
    expect(result.httpStatus).toBe(503);
    expect(result.error).toContain("HTTP 503");
  });

  it("reports offline when the fetch rejects", async () => {
    const fetchImpl = jest.fn().mockRejectedValue(new Error("connection refused"));
    const result = await probeEntry(entry(), { fetchImpl });
    expect(result.status).toBe("offline");
    expect(result.error).toContain("connection refused");
  });

  it("reports offline on timeout without hanging", async () => {
    const fetchImpl = jest.fn(
      (_url: string, init?: any) =>
        new Promise((_resolve, reject) => {
          init?.signal?.addEventListener("abort", () => reject(new Error("aborted")));
        })
    );
    const started = Date.now();
    const result = await probeEntry(entry(), { fetchImpl, timeoutMs: 25 });
    expect(Date.now() - started).toBeLessThan(1000);
    expect(result.status).toBe("offline");
    expect(result.error).toMatch(/timeout/);
  });

  it("skips host-scoped systemd/docker probes with an explicit status", async () => {
    const fetchImpl = jest.fn();
    const result = await probeEntry(
      entry({
        name: "redis",
        kind: "infrastructure",
        probeScope: "host",
        healthUrl: "",
        healthCmd: "redis-cli ping",
      }),
      { fetchImpl }
    );
    expect(result.status).toBe("unsupported_from_host");
    expect(fetchImpl).not.toHaveBeenCalled();
  });

  it("probes an inventory concurrently and keeps each result", async () => {
    const fetchImpl = jest.fn(async (url: string) => ({
      ok: url.includes("8084"),
      status: url.includes("8084") ? 200 : 500,
    }));
    const report = await probeInventory(
      [entry(), entry({ name: "other", registryName: "other", healthUrl: "http://x:1/health" })],
      { fetchImpl }
    );
    expect(report.results.map((r) => `${r.name}:${r.status}`)).toEqual([
      "terrain:online",
      "other:offline",
    ]);
  });
});

describe("transition diff", () => {
  const result = (status: ProbeResult["status"]): ProbeResult => ({
    name: "terrain",
    registryName: "terrain",
    kind: "application",
    probeScope: "http",
    status,
    checkedAt: "2026-12-20T00:00:00Z",
  });

  it("emits nothing on first observation and emits each transition once", () => {
    let state = new Map<string, ProbeResult>();
    let diff = diffTransitions(state, [result("online")]);
    expect(diff.online).toHaveLength(0);
    expect(diff.offline).toHaveLength(0);
    state = diff.nextState;

    diff = diffTransitions(state, [result("online")]);
    expect(diff.online).toHaveLength(0);
    expect(diff.offline).toHaveLength(0);
    state = diff.nextState;

    diff = diffTransitions(state, [result("offline")]);
    expect(diff.offline.map((r) => r.name)).toEqual(["terrain"]);
    expect(diff.online).toHaveLength(0);
    state = diff.nextState;

    diff = diffTransitions(state, [result("offline")]);
    expect(diff.offline).toHaveLength(0);
    state = diff.nextState;

    diff = diffTransitions(state, [result("online")]);
    expect(diff.online.map((r) => r.name)).toEqual(["terrain"]);
    expect(diff.offline).toHaveLength(0);
  });
});
