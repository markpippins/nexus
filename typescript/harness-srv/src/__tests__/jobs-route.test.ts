/**
 * jobs-route.test.ts — GET /jobs on the real app.
 *
 * The campaign gap was not only that the record was in memory: there was no
 * endpoint that listed jobs at all, so a job id could only be cited if the
 * caller had kept it. This test drives the route through the real express app
 * with the registry's listJobs mocked, and pins the two answers that matter:
 * a list when the table is readable, and 503 (not an empty list) when it is
 * not — silence is what hid the gap last time.
 */
import { describe, it, expect, beforeAll, afterAll, vi, beforeEach } from "vitest";
import http from "node:http";

vi.mock("../job-registry", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../job-registry")>();
  return { ...actual, listJobs: vi.fn() };
});

import app from "../app";
import { listJobs } from "../job-registry";

const listJobsMock = vi.mocked(listJobs);

let server: http.Server;
let baseUrl = "";

beforeAll(async () => {
  server = http.createServer(app);
  await new Promise<void>((resolve) => server.listen(0, "127.0.0.1", resolve));
  baseUrl = `http://127.0.0.1:${(server.address() as any).port}`;
});

afterAll(async () => {
  await new Promise<void>((resolve) => server.close(() => resolve()));
});

beforeEach(() => {
  listJobsMock.mockReset();
});

describe("GET /jobs", () => {
  it("returns the durable rows with the resolved limit and role", async () => {
    listJobsMock.mockResolvedValue([
      {
        job_id: "0b6f0d3e-1111-4222-8333-444455556666",
        role: "analyst",
        model: "opencode/deepseek-v4.1-flash-free",
        model_used: "opencode/deepseek-v4.1-flash-free",
        harness_id: "harness-1",
        state: "completed",
        exit_code: 0,
        duration_ms: 900,
        prompt_file: "/home/harness/prompts/0b6f0d3e.md",
        started_at: "2026-12-14T10:00:00.000Z",
        finished_at: "2026-12-14T10:00:00.900Z",
      },
    ]);

    const resp = await fetch(`${baseUrl}/jobs?role=analyst&limit=5`);
    const body = await resp.json() as any;

    expect(resp.status).toBe(200);
    expect(listJobsMock).toHaveBeenCalledWith({ limit: 5, role: "analyst" });
    expect(body.count).toBe(1);
    expect(body.limit).toBe(5);
    expect(body.role).toBe("analyst");
    expect(body.source).toBe("nebula.harness_jobs");
    expect(body.jobs[0].job_id).toBe("0b6f0d3e-1111-4222-8333-444455556666");
    expect(body.jobs[0].model).toBe("opencode/deepseek-v4.1-flash-free");
  });

  it("defaults the limit and passes no role when the query omits them", async () => {
    listJobsMock.mockResolvedValue([]);

    const resp = await fetch(`${baseUrl}/jobs`);
    const body = await resp.json() as any;

    expect(resp.status).toBe(200);
    expect(listJobsMock).toHaveBeenCalledWith({ limit: 50, role: null });
    expect(body.count).toBe(0);
    expect(body.jobs).toEqual([]);
  });

  it("answers 503, not an empty list, when the registry cannot be read", async () => {
    listJobsMock.mockRejectedValue(new Error('relation "nebula.harness_jobs" does not exist'));

    const resp = await fetch(`${baseUrl}/jobs`);
    const body = await resp.json() as any;

    expect(resp.status).toBe(503);
    expect(body.error).toBe("job registry unavailable");
    expect(body.detail).toContain("nebula.harness_jobs");
  });
});
