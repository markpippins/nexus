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

describe("GET /config/ai/resolve/:role gate", () => {
  it("answers 503 — never the config — when the service has no token", async () => {
    const res = await request(app).get("/config/ai/resolve/sysadmin");

    expect(res.status).toBe(503);
    expect(res.body.error).toMatch(/TACKLE_RESOLVE_TOKEN is not set/);
    expect(res.body.api_key).toBeUndefined();
    expect(getResolvedRoleConfig).not.toHaveBeenCalled();
  });

  it("answers 401 without the header, and 401 for a blank one", async () => {
    process.env.TACKLE_RESOLVE_TOKEN = "s3cret";

    for (const attempt of [
      request(app).get("/config/ai/resolve/sysadmin"),
      request(app).get("/config/ai/resolve/sysadmin").set("x-tackle-resolve-token", "   "),
    ]) {
      const res = await attempt;
      expect(res.status).toBe(401);
      expect(res.body.api_key).toBeUndefined();
    }
    expect(getResolvedRoleConfig).not.toHaveBeenCalled();
  });

  it("answers 403 for a wrong token, whatever its length", async () => {
    process.env.TACKLE_RESOLVE_TOKEN = "s3cret";

    for (const guess of ["guess", "s3cret-but-longer", "s3cre"]) {
      const res = await request(app)
        .get("/config/ai/resolve/sysadmin")
        .set("x-tackle-resolve-token", guess);
      expect(res.status).toBe(403);
      expect(res.body.error).toMatch(/Invalid x-tackle-resolve-token/);
      expect(res.body.api_key).toBeUndefined();
    }
    expect(getResolvedRoleConfig).not.toHaveBeenCalled();
  });

  it("serves the real config to an authorized caller and forbids caching", async () => {
    process.env.TACKLE_RESOLVE_TOKEN = "s3cret";
    const res = await request(app)
      .get("/config/ai/resolve/sysadmin")
      .set("x-tackle-resolve-token", "  s3cret  ");

    expect(res.status).toBe(200);
    expect(res.body.api_key).toBe("nvapi-live-secret");
    expect(res.headers["cache-control"]).toBe("no-store");
    expect(getResolvedRoleConfig).toHaveBeenCalledWith("sysadmin");
  });

  it("returns 404 for a role with no active bundle, and still refuses without the token", async () => {
    process.env.TACKLE_RESOLVE_TOKEN = "s3cret";
    vi.mocked(getResolvedRoleConfig).mockResolvedValue(null);

    expect((await request(app).get("/config/ai/resolve/nobody")).status).toBe(401);

    const authorized = await request(app)
      .get("/config/ai/resolve/nobody")
      .set("x-tackle-resolve-token", "s3cret");
    expect(authorized.status).toBe(404);
    expect(authorized.body.error).toMatch(/No config found for role 'nobody'/);
  });
});
