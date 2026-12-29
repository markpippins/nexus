const queryMock = jest.fn();

jest.mock("pg", () => ({
  Pool: jest.fn().mockImplementation(() => ({
    query: queryMock,
  })),
}));

jest.mock("ioredis", () => ({
  __esModule: true,
  default: jest.fn().mockImplementation(() => ({
    get: jest.fn(async () => null),
    ping: jest.fn(async () => "PONG"),
  })),
}));

import { resolveRoleModel } from "../services/db";

describe("moleculer/harness resolveRoleModel — model_status and deprecation tie-break", () => {
  beforeEach(() => {
    queryMock.mockReset();
  });

  test("sorts active fallbacks ahead of deprecated fallbacks within the same priority", async () => {
    queryMock.mockResolvedValueOnce({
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

  test("returns bare model_identifier for harn-agy-cli and harn-codex-cli while qualifying harn-opencode", async () => {
    queryMock.mockResolvedValueOnce({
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

  test("preserves Codex-first priority order (0=codex -> 1=opencode -> 2=agy) without letting agy jump ahead", async () => {
    queryMock.mockResolvedValueOnce({
      rows: [
        {
          priority: 2,
          model_identifier: "gemini-4-carbon-medium",
          model_status: "active",
          provider_id: "prov-google",
          provider_name: "Google Gemini",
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
          priority: 0,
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
          priority: 1,
          model_identifier: "big-pickle",
          model_status: "active",
          provider_id: "prov-opencode",
          provider_name: "OpenCode",
          provider_type: "opencode",
          api_key: null,
          provider_config_json: '{"opencodeProvider":"opencode"}',
          endpoint_url: null,
          harness_id: "harn-opencode",
          harness_name: "Opencode CLI",
          invocation_semantics: '{"binary":"opencode"}',
          invocation_mode: "CLI",
        },
      ],
    });

    const resolved = await resolveRoleModel("engineer");
    expect(resolved).not.toBeNull();
    expect(resolved?.harness_id).toBe("harn-codex-cli");
    expect(resolved?.opencode_model_id).toBe("gpt-5.6-luna");
    expect(resolved?.fallback_models.map((f) => `${f.priority}:${f.harness_id}:${f.opencode_model_id}`)).toEqual([
      "1:harn-opencode:opencode/big-pickle",
      "2:harn-agy-cli:gemini-4-carbon-medium",
    ]);
  });
});
