import { describe, it, expect, vi } from "vitest";
import express from "express";
import request from "supertest";

vi.mock("../tackle-client", () => ({
  getResolvedRoleConfig: vi.fn(),
}));

import { createResolveRouter } from "../routes/resolve";

// Own app instance: this suite exhausts the per-window counter, so it must not
// share the limiter with the gate suite.
const app = express();
app.use(createResolveRouter());

describe("resolve route rate limiter", () => {
  it("advertises the window and returns 429 past the ceiling", async () => {
    const first = await request(app).get("/config/ai/resolve/sysadmin");
    expect(first.headers["ratelimit-policy"]).toMatch(/300/);
    expect(first.status).toBe(503); // no TACKLE_RESOLVE_TOKEN in this test env

    let saw429 = false;
    for (let i = 0; i < 320; i++) {
      const res = await request(app).get("/config/ai/resolve/sysadmin");
      if (res.status === 429) {
        saw429 = true;
        expect(res.body).toEqual({ error: "tackle-mcp resolve rate limit exceeded" });
        break;
      }
    }
    expect(saw429).toBe(true);
  });
});
