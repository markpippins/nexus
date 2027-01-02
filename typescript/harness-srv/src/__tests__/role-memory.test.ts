import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { checkRoleMemoryReadiness } from "../role-memory";

const core = "http://127.0.0.1:18092";
const legacy = "http://127.0.0.1:3500";
const card = { slug: "contained-environment", summary: "Stay local", updatedAt: "2027-01-01T00:00:00Z" };
const index = { role: "reviewer", count: 1, procedures: [card] };
const legacyHealth = { status: "ok", stale: false, procedureCount: 63, roleIndexCount: 25 };

function probe(health: unknown, body: unknown) {
  const fetch = vi.fn().mockResolvedValueOnce(Response.json(health)).mockResolvedValueOnce(Response.json(body));
  vi.stubGlobal("fetch", fetch);
  return fetch;
}

beforeEach(() => {
  vi.stubEnv("NEXUS_CORE_URL", core + "/");
  vi.stubEnv("ROLE_MEMORY_URL", legacy);
});
afterEach(() => {
  vi.unstubAllGlobals();
  vi.unstubAllEnvs();
});

describe("role memory readiness", () => {
  it("uses one bounded JVM probe and records role-local counts", async () => {
    const fetch = probe({ status: "UP" }, index);
    expect(await checkRoleMemoryReadiness("reviewer", true)).toMatchObject({
      status: "ok", last_updated: "2027-01-01T00:00:00.000Z", procedure_count: 1,
      role_index_count: 1, role_index_present: true, stale: false,
    });
    const options = { signal: expect.any(AbortSignal), redirect: "error" };
    expect(fetch.mock.calls).toEqual([
      [core + "/actuator/health", options], [core + "/api/memory/procedures/reviewer", options],
    ]);
    expect(fetch.mock.calls[0][1].signal).toBe(fetch.mock.calls[1][1].signal);
  });

  it.each([
    { ...index, role: "planner" }, { ...index, count: 2 },
    { ...index, procedures: [], count: 0 }, { ...index, procedures: [null] },
    { ...index, procedures: [{ ...card, summary: " " }] },
    { ...index, procedures: [{ ...card, slug: "other" }] },
    { ...index, stale: true }, [card],
  ])("refuses unusable JVM responses %j", async bad => {
    probe({ status: "UP" }, bad);
    expect((await checkRoleMemoryReadiness("reviewer", true)).status).not.toBe("ok");
  });

  it("does not substitute legacy role memory when the JVM index fails", async () => {
    const fetch = vi.fn().mockResolvedValueOnce(Response.json({ status: "UP" }))
      .mockRejectedValueOnce(new Error("timeout"));
    vi.stubGlobal("fetch", fetch);
    expect((await checkRoleMemoryReadiness("reviewer", true)).status).toBe("unavailable");
    expect(fetch).toHaveBeenCalledTimes(2);
  });

  it("rejects unhealthy JVM status even with an intact index", async () => {
    probe({ status: "DOWN" }, index);
    expect((await checkRoleMemoryReadiness("reviewer", true)).status).toBe("degraded");
  });

  it("keeps the standalone service paths, array response, and global counters", async () => {
    vi.stubEnv("NEXUS_CORE_URL", undefined);
    const fetch = probe(legacyHealth, [card]);
    expect(await checkRoleMemoryReadiness("reviewer", false)).toMatchObject({
      status: "ok", procedure_count: 63, role_index_count: 25, role_index_present: true,
    });
    expect(fetch.mock.calls.map(([url]) => url)).toEqual([legacy + "/health", legacy + "/procedures/reviewer"]);
    probe({ ...legacyHealth, stale: true }, [card]);
    expect((await checkRoleMemoryReadiness("reviewer", true)).status).toBe("degraded");
  });
});
