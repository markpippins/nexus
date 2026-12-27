import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import { registerToolHandlers, toolDefinitions } from "../tools";

describe("tackle-mcp model deprecation tools", () => {
  const fetchMock = vi.fn();
  const origFetch = globalThis.fetch;

  beforeEach(() => {
    fetchMock.mockReset();
    globalThis.fetch = fetchMock as any;
  });

  afterEach(() => {
    globalThis.fetch = origFetch;
  });

  it("exposes deprecate_ai_model, undeprecate_ai_model, and list_ai_models filter params", () => {
    const names = toolDefinitions.map((t) => t.name);
    expect(names).toContain("deprecate_ai_model");
    expect(names).toContain("undeprecate_ai_model");

    const listTool = toolDefinitions.find((t) => t.name === "list_ai_models");
    expect(listTool?.inputSchema.properties).toHaveProperty("include_deprecated");
    expect(listTool?.inputSchema.properties).toHaveProperty("lifecycle_status");
    expect(listTool?.inputSchema.properties).toHaveProperty("model_type");
    expect(listTool?.inputSchema.properties).toHaveProperty("provider_id");
  });

  it("forwards list_ai_models filters as query parameters", async () => {
    fetchMock.mockResolvedValueOnce({
      ok: true,
      status: 200,
      json: async () => [{ id: "mod-1", lifecycle_status: "deprecated", deprecated: true }],
    });

    const handlers = registerToolHandlers();
    const res = await handlers.list_ai_models({
      include_deprecated: true,
      lifecycle_status: "deprecated",
      model_type: "chat",
      provider_id: "prov-opencode",
    });

    expect(res.count).toBe(1);
    const [url] = fetchMock.mock.calls[0];
    expect(url).toContain("/config/ai/models?");
    expect(url).toContain("include_deprecated=true");
    expect(url).toContain("lifecycle_status=deprecated");
    expect(url).toContain("model_type=chat");
    expect(url).toContain("provider_id=prov-opencode");
  });

  it("calls POST /config/ai/model/:id/deprecate and /undeprecate", async () => {
    fetchMock
      .mockResolvedValueOnce({
        ok: true,
        status: 200,
        json: async () => ({ id: "mod-old", lifecycle_status: "deprecated", deprecated: true, deactivated_bundles: 2 }),
      })
      .mockResolvedValueOnce({
        ok: true,
        status: 200,
        json: async () => ({ id: "mod-old", lifecycle_status: "active", deprecated: false }),
      });

    const handlers = registerToolHandlers();
    const dep = await handlers.deprecate_ai_model({
      id: "mod-old",
      reason: "404 on probe",
      source: "probe_404",
      replacement_model_id: "mod-new",
    });
    expect(dep.deprecated).toBe(true);
    expect(fetchMock.mock.calls[0][0]).toContain("/config/ai/model/mod-old/deprecate");

    const undep = await handlers.undeprecate_ai_model({ id: "mod-old" });
    expect(undep.deprecated).toBe(false);
    expect(fetchMock.mock.calls[1][0]).toContain("/config/ai/model/mod-old/undeprecate");
  });
});
