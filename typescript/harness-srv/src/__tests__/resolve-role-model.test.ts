import { describe, it, expect, vi, beforeEach } from "vitest";

const pgMock = vi.hoisted(() => ({
  query: vi.fn(),
}));

vi.mock("pg", () => ({
  Pool: class {
    query = pgMock.query;
  },
}));

vi.mock("ioredis", () => ({
  default: class {
    get = vi.fn(async () => null);
    ping = vi.fn(async () => "PONG");
  },
}));

import { resolveRoleModel } from "../db";

describe("resolveRoleModel — model_status and deprecation tie-break", () => {
  beforeEach(() => {
    pgMock.query.mockReset();
  });

  it("includes model_status and sorts non-deprecated fallbacks ahead of deprecated within the same priority", async () => {
    pgMock.query.mockResolvedValueOnce({
      rows: [
        {
          priority: 0,
          model_identifier: "nemotron-3.5-super-vl-120b-a12b",
          model_status: "active",
          provider_id: "prov-1783906359513",
          provider_name: "Nvidia",
          provider_type: "openai",
          api_key: null,
          provider_config_json: '{"opencodeProvider":"nvidia"}',
          endpoint_url: null,
          harness_id: "harn-opencode",
          harness_name: "OpenCode",
          invocation_semantics: '{"binary":"opencode"}',
          invocation_mode: "CLI",
        },
        {
          // Higher-ranked provider (Nvidia), same priority 1, but deprecated
          priority: 1,
          model_identifier: "old-nvidia-model",
          model_status: "deprecated",
          provider_id: "prov-1783906359513",
          provider_name: "Nvidia",
          provider_type: "openai",
          api_key: null,
          provider_config_json: '{"opencodeProvider":"nvidia"}',
          endpoint_url: null,
          harness_id: "harn-opencode",
          harness_name: "OpenCode",
          invocation_semantics: '{"binary":"opencode"}',
          invocation_mode: "CLI",
        },
        {
          // Lower-ranked provider (OpenCode), same priority 1, active
          priority: 1,
          model_identifier: "big-pickle",
          model_status: "active",
          provider_id: "prov-opencode",
          provider_name: "OpenCode",
          provider_type: "opencode",
          api_key: null,
          provider_config_json: "{}",
          endpoint_url: null,
          harness_id: "harn-opencode",
          harness_name: "OpenCode",
          invocation_semantics: '{"binary":"opencode"}',
          invocation_mode: "CLI",
        },
      ],
    });

    const resolved = await resolveRoleModel("engineer");
    expect(resolved).not.toBeNull();
    expect(resolved?.model_status).toBe("active");
    expect(resolved?.fallback_models.map((f) => [f.model_identifier, f.model_status])).toEqual([
      ["big-pickle", "active"],
      ["old-nvidia-model", "deprecated"],
    ]);
  });
});
