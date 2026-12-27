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
});
