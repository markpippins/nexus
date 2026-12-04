import { describe, it, expect, beforeEach, afterEach, vi } from "vitest";
import express from "express";
import request from "supertest";

// The route only needs the resolved config from tackle-srv; stub the client so
// the suite never opens an HTTP connection.
vi.mock("../tackle-client", () => ({
  getResolvedRoleConfig: vi.fn(),
}));

import { createResolveRouter } from "../routes/resolve";
import { getResolvedRoleConfig } from "../tackle-client";
import { decideResolveAuth, RESOLVE_TOKEN_HEADER } from "../resolve-auth";

const app = express();
app.use(express.json());
app.use(createResolveRouter());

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

describe("decideResolveAuth (tackle-mcp copy)", () => {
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
    expect(res.body.api_key).toBeUndefined();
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

  it("returns 404 for a role with no active bundle, still behind the gate", async () => {
    process.env.TACKLE_RESOLVE_TOKEN = "s3cret";
    vi.mocked(getResolvedRoleConfig).mockResolvedValue(null);

    const denied = await request(app).get("/config/ai/resolve/nobody");
    expect(denied.status).toBe(401);

    const authorized = await request(app)
      .get("/config/ai/resolve/nobody")
      .set(RESOLVE_TOKEN_HEADER, "s3cret");
    expect(authorized.status).toBe(404);
    expect(authorized.body.error).toMatch(/No config found for role 'nobody'/);
  });
});
