import { beforeEach, expect, it, vi } from "vitest";
import { resolveRoleModel } from "../db";

const query = vi.hoisted(() => vi.fn());
vi.mock("pg", () => ({ Pool: class { query = query; } }));
vi.mock("ioredis", () => ({ default: class {} }));

const codex = {
  harness_id: "harn-codex-cli", model_identifier: "codex/test", verified: true, model_status: "active",
  provider_id: "prov-codex", invocation_mode: "CLI", invocation_semantics: '{"binary":"codex"}',
};
const ordinary = {
  harness_id: "harn-opencode", model_identifier: "ordinary", model_status: "active",
  invocation_mode: "CLI", invocation_semantics: '{"binary":"opencode"}',
  metadata: '{"gs09_model_id":"model-pin"}', priority: 1,
};
beforeEach(() => query.mockReset());

it("keeps ordinary roles on the full Tackle ladder", async () => {
  query.mockResolvedValueOnce({ rows: [ordinary, { ...ordinary, priority: 2 }] });
  const config = await resolveRoleModel("planner");
  expect(config?.harness_id).toBe("harn-opencode");
  expect(config?.fallback_models).toHaveLength(1);
  expect(query).toHaveBeenCalledTimes(1);
});

it.each(["planner", "reviewer"])("resolves %s only from the active primary pin", async role => {
  query.mockResolvedValueOnce({ rows: [ordinary, { ...codex, priority: 2 }] })
    .mockResolvedValueOnce({ rows: [codex] });
  expect(await resolveRoleModel(role, true)).toMatchObject({
    harness_id: "harn-codex-cli", opencode_model_id: "test", fallback_models: [],
  });
  expect(query).toHaveBeenLastCalledWith(expect.stringContaining("m.verified"), ["model-pin"]);
});

it("retains an existing Codex primary without any fallback", async () => {
  query.mockResolvedValueOnce({ rows: [codex, { ...ordinary, priority: 2 }] });
  expect(await resolveRoleModel("planner", true)).toMatchObject({ opencode_model_id: "test", fallback_models: [] });
});

it.each(["{}", "bad", "null", '{"gs09_model_id":""}', ordinary.metadata])(
  "fails closed for an absent, invalid or unavailable pin %s", async metadata => {
    query.mockResolvedValueOnce({ rows: [{ ...ordinary, metadata }, { ...codex, priority: 2 }] })
      .mockResolvedValueOnce({ rows: [] });
    expect(await resolveRoleModel("planner", true)).toBeNull();
  });

it("does not accept a changed executor", async () => {
  query.mockResolvedValueOnce({ rows: [ordinary] }).mockResolvedValueOnce({
    rows: [{ ...codex, invocation_semantics: ordinary.invocation_semantics }],
  });
  expect(await resolveRoleModel("planner", true)).toBeNull();
});

it.each([{verified: false}, {model_status: "deprecated"}, {model_identifier: "codex/"},
  {invocation_semantics: "invalid"}, {provider_id: "unrelated"}])(
  "rejects an unusable Codex primary %o before reservation", async change => {
    query.mockResolvedValueOnce({ rows: [{...codex, ...change}] });
    expect(await resolveRoleModel("reviewer", true)).toBeNull();
  });
