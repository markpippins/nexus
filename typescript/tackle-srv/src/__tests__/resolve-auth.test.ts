import { describe, it, expect, beforeEach, afterEach, vi } from "vitest";
import express from "express";
import request from "supertest";

// ai-config.ts imports the whole AI-config surface from ../db; the gate under
// test never touches it except for getResolvedRoleConfig, which is stubbed.
vi.mock("../db", () => ({
  getAIConfigSnapshot: vi.fn(),
  getAIProviders: vi.fn(),
  getAIProvider: vi.fn(),
  upsertAIProvider: vi.fn(),
  deleteAIProvider: vi.fn(),
  getAIHarnesses: vi.fn(),
  getAIHarness: vi.fn(),
  upsertAIHarness: vi.fn(),
  deleteAIHarness: vi.fn(),
  getAIModels: vi.fn(),
  getAIModel: vi.fn(),
  upsertAIModel: vi.fn(),
  deleteAIModel: vi.fn(),
  getAIRoleConfigs: vi.fn(),
  getAIRoleConfig: vi.fn(),
  upsertAIRoleConfig: vi.fn(),
  upsertConfigBundles: vi.fn(),
  upsertConfigBundle: vi.fn(),
  deleteConfigBundle: vi.fn(),
  getAllConfigBundles: vi.fn(),
  getConfigBundles: vi.fn(),
  getConfigBundle: vi.fn(),
  deleteAIRoleConfig: vi.fn(),
  seedDefaultAIConfig: vi.fn(),
  importAIConfig: vi.fn(),
  validateAIConfig: vi.fn(),
  getResolvedRoleConfig: vi.fn(),
  startSession: vi.fn(),
  updateSessionPid: vi.fn(),
  getSession: vi.fn(),
  endSession: vi.fn(),
  setModelVerified: vi.fn(),
  rearmBundlesForModel: vi.fn(),
  deactivateBundlesForUnverifiedModels: vi.fn(),
}));

import { aiConfigRouter } from "../routes/ai-config";
import { getResolvedRoleConfig } from "../db";
import { decideResolveAuth, RESOLVE_TOKEN_HEADER } from "../resolve-auth";

const app = express();
app.use(express.json());
app.use("/config/ai", aiConfigRouter);

const RESOLVED = {
  role: "sysadmin",
  model_identifier: "nvidia/nemotron",
  provider_name: "Nvidia",
  api_key: "nvapi-live-secret",
  fallback_models: [],
};

const savedToken = process.env.TACKLE_RESOLVE_TOKEN;

beforeEach(() => {
  vi.clearAllMocks();
  delete process.env.TACKLE_RESOLVE_TOKEN;
  vi.mocked(getResolvedRoleConfig).mockResolvedValue(RESOLVED as any);
});

afterEach(() => {
  if (savedToken === undefined) delete process.env.TACKLE_RESOLVE_TOKEN;
  else process.env.TACKLE_RESOLVE_TOKEN = savedToken;
});

describe("decideResolveAuth", () => {
  it("fails closed when the service has no token configured", () => {
    const decision = decideResolveAuth("anything", "");
    expect(decision.ok).toBe(false);
    if (!decision.ok) expect(decision.status).toBe(503);
  });

  it("rejects a missing token once one is configured", () => {
    for (const presented of [undefined, null, "", "   "]) {
      const decision = decideResolveAuth(presented, "s3cret");
      expect(decision.ok).toBe(false);
      if (!decision.ok) expect(decision.status).toBe(401);
    }
  });

  it("rejects a wrong token of either length", () => {
    for (const presented of ["wrong", "s3cret-but-longer", "s3cre"]) {
      const decision = decideResolveAuth(presented, "s3cret");
      expect(decision.ok).toBe(false);
      if (!decision.ok) expect(decision.status).toBe(403);
    }
  });

  it("accepts the configured token, ignoring surrounding whitespace", () => {
    expect(decideResolveAuth("s3cret", "s3cret")).toEqual({ ok: true });
    expect(decideResolveAuth("  s3cret\n", "s3cret")).toEqual({ ok: true });
  });
});

describe("GET /config/ai/resolve/:role gate", () => {
  it("returns 503 — never the config — when TACKLE_RESOLVE_TOKEN is unset", async () => {
    const res = await request(app).get("/config/ai/resolve/sysadmin");

    expect(res.status).toBe(503);
    expect(res.body.error).toMatch(/TACKLE_RESOLVE_TOKEN is not set/);
    expect(res.body.api_key).toBeUndefined();
    expect(getResolvedRoleConfig).not.toHaveBeenCalled();
  });

  it("returns 401 without the header, even when the role exists", async () => {
    process.env.TACKLE_RESOLVE_TOKEN = "s3cret";
    const res = await request(app).get("/config/ai/resolve/sysadmin");

    expect(res.status).toBe(401);
    expect(res.body.api_key).toBeUndefined();
    expect(getResolvedRoleConfig).not.toHaveBeenCalled();
  });

  it("returns 403 for a wrong token", async () => {
    process.env.TACKLE_RESOLVE_TOKEN = "s3cret";
    const res = await request(app)
      .get("/config/ai/resolve/sysadmin")
      .set(RESOLVE_TOKEN_HEADER, "guess");

    expect(res.status).toBe(403);
    expect(getResolvedRoleConfig).not.toHaveBeenCalled();
  });

  it("serves the real config to an authorized caller and forbids caching", async () => {
    process.env.TACKLE_RESOLVE_TOKEN = "s3cret";
    const res = await request(app)
      .get("/config/ai/resolve/sysadmin")
      .set(RESOLVE_TOKEN_HEADER, "s3cret");

    expect(res.status).toBe(200);
    expect(res.body.api_key).toBe("nvapi-live-secret");
    expect(res.headers["cache-control"]).toBe("no-store");
    expect(getResolvedRoleConfig).toHaveBeenCalledWith("sysadmin");
  });
});
