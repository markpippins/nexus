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

  it("keeps bare model_identifier for harn-agy-cli and harn-codex-cli while qualifying harn-opencode", async () => {
    pgMock.query.mockResolvedValueOnce({
      rows: [
        {
          priority: 0,
          model_identifier: "gemini-4-neon-high",
          model_status: "active",
          provider_id: "prov-google",
          provider_name: "Google",
          provider_type: "google",
          api_key: null,
          provider_config_json: '{"opencodeProvider":"google"}',
          endpoint_url: null,
          harness_id: "harn-agy-cli",
          harness_name: "Agy CLI",
          invocation_semantics: '{"binary":"agy"}',
          invocation_mode: "CLI",
        },
        {
          priority: 1,
          model_identifier: "gpt-5.6-luna",
          model_status: "active",
          provider_id: "prov-codex",
          provider_name: "Codex",
          provider_type: "codex",
          api_key: null,
          provider_config_json: '{"opencodeProvider":"codex"}',
          endpoint_url: null,
          harness_id: "harn-codex-cli",
          harness_name: "Codex CLI",
          invocation_semantics: '{"binary":"codex"}',
          invocation_mode: "CLI",
        },
        {
          priority: 2,
          model_identifier: "z-ai/glm-5.3-flash",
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
      ],
    });

    const resolved = await resolveRoleModel("dba");
    expect(resolved).not.toBeNull();
    expect(resolved?.harness_id).toBe("harn-agy-cli");
    expect(resolved?.opencode_model_id).toBe("gemini-4-neon-high");
    expect(resolved?.fallback_models[0]).toMatchObject({
      harness_id: "harn-codex-cli",
      model_identifier: "gpt-5.6-luna",
      opencode_model_id: "gpt-5.6-luna",
    });
    expect(resolved?.fallback_models[1]).toMatchObject({
      harness_id: "harn-opencode",
      model_identifier: "z-ai/glm-5.3-flash",
      opencode_model_id: "nvidia/z-ai/glm-5.3-flash",
    });
  });
});
