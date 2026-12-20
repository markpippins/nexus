import { RegistryClient } from "../services/registry-client";

function jsonResponse(status: number, body: any) {
  return {
    ok: status >= 200 && status < 300,
    status,
    text: async () => JSON.stringify(body),
  };
}

describe("RegistryClient", () => {
  it("registers idempotently by service name and returns the same service id", async () => {
    const services = new Map<string, { id: number }>();
    let nextId = 100;
    const calls: Array<{ url: string; body: any }> = [];
    const fetchImpl = jest.fn(async (url: string, init?: any) => {
      const body = init?.body ? JSON.parse(init.body) : null;
      calls.push({ url, body });
      if (!services.has(body.serviceName)) {
        services.set(body.serviceName, { id: nextId++ });
      }
      return jsonResponse(200, { success: true, serviceId: services.get(body.serviceName)!.id });
    });
    const client = new RegistryClient({ baseUrl: "http://registry.test", fetchImpl });
    const payload = {
      serviceName: "moleculer-nebula",
      port: 4101,
      endpoint: "http://localhost:4101",
      healthCheck: "http://localhost:4101/health",
      framework: "Moleculer",
      version: "1.0.0",
      metadata: { incumbent: "typescript/nebula-srv", cutoverState: "cutover" },
    };
    const first = await client.register(payload);
    const second = await client.register(payload);
    expect(first).toMatchObject({ ok: true, serviceId: 100, status: 200 });
    expect(second).toMatchObject({ ok: true, serviceId: 100, status: 200 });
    expect(services.size).toBe(1);
    expect(calls[0].url).toBe("http://registry.test/api/v1/registry/register");
    expect(calls[0].body.metadata.incumbent).toBe("typescript/nebula-srv");
  });

  it("sends heartbeat to the encoded service name", async () => {
    const fetchImpl = jest.fn(async () => jsonResponse(200, { message: "ok" }));
    const client = new RegistryClient({ baseUrl: "http://registry.test/", fetchImpl });
    const result = await client.heartbeat("moleculer-nebula");
    expect(result).toMatchObject({ ok: true, status: 200 });
    expect(fetchImpl).toHaveBeenCalledWith(
      "http://registry.test/api/v1/registry/heartbeat/moleculer-nebula",
      expect.objectContaining({ method: "POST" })
    );
  });

  it("retries a failed heartbeat once, then succeeds", async () => {
    const fetchImpl = jest
      .fn()
      .mockResolvedValueOnce(jsonResponse(500, { message: "temporary" }))
      .mockResolvedValueOnce(jsonResponse(200, { message: "ok" }));
    const client = new RegistryClient({
      baseUrl: "http://registry.test",
      fetchImpl,
      retries: 1,
      retryDelayMs: 0,
    });
    const result = await client.heartbeat("moleculer-nebula");
    expect(result.ok).toBe(true);
    expect(fetchImpl).toHaveBeenCalledTimes(2);
  });

  it("fails soft when heartbeat fails every attempt or times out", async () => {
    const failing = jest.fn().mockRejectedValue(new Error("registry down"));
    const client = new RegistryClient({
      baseUrl: "http://registry.test",
      fetchImpl: failing,
      retries: 1,
      retryDelayMs: 0,
    });
    await expect(client.heartbeat("moleculer-nebula")).resolves.toMatchObject({
      ok: false,
      error: expect.stringContaining("registry down"),
    });
    expect(failing).toHaveBeenCalledTimes(2);

    const hanging = jest.fn((_url: string, init?: any) => {
      return new Promise((_resolve, reject) => {
        init?.signal?.addEventListener("abort", () => reject(new Error("aborted")));
      });
    });
    const timed = new RegistryClient({
      baseUrl: "http://registry.test",
      fetchImpl: hanging as any,
      retries: 0,
      timeoutMs: 20,
    });
    const timedResult = await timed.heartbeat("moleculer-nebula");
    expect(timedResult.ok).toBe(false);
    expect(timedResult.error).toMatch(/timeout/);
  });

  it("calls the graceful deregister route and fails soft", async () => {
    const fetchImpl = jest.fn(async () => jsonResponse(200, { message: "done" }));
    const client = new RegistryClient({ baseUrl: "http://registry.test", fetchImpl });
    const result = await client.deregister("moleculer-nebula");
    expect(result).toMatchObject({ ok: true, status: 200 });
    expect(fetchImpl).toHaveBeenCalledWith(
      "http://registry.test/api/v1/registry/deregister/moleculer-nebula/graceful",
      expect.objectContaining({ method: "POST" })
    );

    const failing = new RegistryClient({
      baseUrl: "http://registry.test",
      fetchImpl: jest.fn().mockResolvedValue(jsonResponse(400, { message: "not found" })),
    });
    await expect(failing.deregister("missing")).resolves.toMatchObject({
      ok: false,
      error: "not found",
    });
  });
});
