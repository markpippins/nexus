/**
 * job-registry.test.ts — the durable half of the harness job registry.
 *
 * The in-memory `jobs` Map in app.ts dies with the process, which is why the
 * 2026-12-14 stalled-plan campaign could not cite three of its harness runs
 * after a restart. These tests pin the statements that write and read
 * `harness.jobs` (migration 075) without a database: the query function is
 * injected, so a change to a column, a parameter order or the fail-soft
 * behaviour fails here.
 */
import { describe, it, expect, vi } from "vitest";

import {
  DEFAULT_LIST_LIMIT,
  FINISH_JOB_SQL,
  LIST_JOBS_SQL,
  MAX_LIST_LIMIT,
  UPSERT_JOB_SQL,
  clampLimit,
  listJobs,
  recordJobFinish,
  recordJobStart,
  safeRecordJobFinish,
  safeRecordJobStart,
  type QueryFn,
} from "../job-registry";

function fakeQuery(rows: any[] = []) {
  const calls: Array<{ text: string; values?: unknown[] }> = [];
  const query: QueryFn = async (text, values) => {
    calls.push({ text, values });
    return { rows };
  };
  return { query, calls };
}

const START = {
  job_id: "0b6f0d3e-1111-4222-8333-444455556666",
  role: "architect",
  model: "nvidia/nvidia/nemotron-3.5-super-vl-120b-a12b",
  harness_id: "harness-1",
  // A prompt path the service would really write: not a shared temp directory
  // (Sonar S5443 hotspot), and irrelevant to what this test pins.
  prompt_file: "/home/harness/prompts/0b6f0d3e.md",
  started_at: "2026-12-14T10:00:00.000Z",
};

const FINISH = {
  job_id: START.job_id,
  state: "completed",
  model_used: START.model,
  exit_code: 0,
  duration_ms: 1234,
  finished_at: "2026-12-14T10:00:01.234Z",
};

describe("recordJobStart", () => {
  it("inserts the identity a campaign needs: job id, role, model", async () => {
    const { query, calls } = fakeQuery();
    await recordJobStart(START, query);

    expect(calls).toHaveLength(1);
    expect(calls[0].text).toBe(UPSERT_JOB_SQL);
    expect(calls[0].values).toEqual([
      START.job_id,
      "architect",
      START.model,
      "harness-1",
      START.prompt_file,
      START.started_at,
    ]);
  });

  it("is idempotent on a repeated job id and never resets a terminal row", async () => {
    // Insert-if-absent: a second start for the same job id writes nothing, so
    // a terminal row keeps its state. No ON CONFLICT arbiter is involved.
    expect(UPSERT_JOB_SQL).toContain("WHERE NOT EXISTS");
    expect(UPSERT_JOB_SQL).not.toContain("ON CONFLICT");
    expect(UPSERT_JOB_SQL).not.toMatch(/\bUPDATE\b/);
    expect(UPSERT_JOB_SQL).not.toMatch(/\bfinished_at\b/);
  });
});

describe("recordJobFinish", () => {
  it("writes the terminal state and the model that actually ran", async () => {
    const { query, calls } = fakeQuery();
    await recordJobFinish(FINISH, query);

    expect(calls[0].text).toBe(FINISH_JOB_SQL);
    expect(calls[0].values).toEqual([
      FINISH.job_id,
      "completed",
      START.model,
      0,
      1234,
      FINISH.finished_at,
    ]);
  });

  it("updates by job id and does not touch the start identity", async () => {
    expect(FINISH_JOB_SQL).toContain("WHERE job_id = $1");
    const setClause = FINISH_JOB_SQL.split("SET")[1].split("WHERE")[0];
    expect(setClause).not.toMatch(/\brole\s*=/);
    expect(setClause).not.toMatch(/\bmodel\s*=/);
  });
});

describe("listJobs", () => {
  it("filters by role when one is given and maps rows to the wire shape", async () => {
    const { query, calls } = fakeQuery([
      {
        job_id: START.job_id,
        role: "architect",
        model: START.model,
        model_used: START.model,
        harness_id: "harness-1",
        state: "completed",
        exit_code: 0,
        duration_ms: 1234,
        prompt_file: START.prompt_file,
        started_at: new Date("2026-12-14T10:00:00.000Z"),
        finished_at: new Date("2026-12-14T10:00:01.234Z"),
      },
    ]);

    const rows = await listJobs({ role: "architect", limit: 5 }, query);

    expect(calls[0].text).toBe(LIST_JOBS_SQL);
    expect(calls[0].values).toEqual(["architect", 5]);
    expect(rows[0]).toEqual({
      job_id: START.job_id,
      role: "architect",
      model: START.model,
      model_used: START.model,
      harness_id: "harness-1",
      state: "completed",
      exit_code: 0,
      duration_ms: 1234,
      prompt_file: START.prompt_file,
      started_at: "2026-12-14T10:00:00.000Z",
      finished_at: "2026-12-14T10:00:01.234Z",
    });
  });

  it("passes NULL for an absent or blank role so the SQL filter is a no-op", async () => {
    for (const role of [null, undefined, "", "   "]) {
      const { query, calls } = fakeQuery();
      await listJobs({ role }, query);
      expect(calls[0].values?.[0]).toBeNull();
    }
  });

  it("orders newest first", async () => {
    expect(LIST_JOBS_SQL).toContain("ORDER BY started_at DESC");
  });
});

describe("clampLimit", () => {
  it("defaults when the value is missing or not a positive number", () => {
    for (const value of [undefined, null, "", "abc", 0, -3, NaN]) {
      expect(clampLimit(value)).toBe(DEFAULT_LIST_LIMIT);
    }
  });

  it("caps a large value and floors a fraction", () => {
    expect(clampLimit(10_000)).toBe(MAX_LIST_LIMIT);
    expect(clampLimit("7.9")).toBe(7);
  });
});

describe("fail-soft wrappers", () => {
  it("swallows a start failure and warns, so a run is never failed by the registry", async () => {
    const warn = vi.spyOn(console, "warn").mockImplementation(() => {});
    const query: QueryFn = async () => {
      throw new Error('relation "nebula.harness_jobs" does not exist');
    };

    await expect(safeRecordJobStart(START, query)).resolves.toBeUndefined();
    expect(warn).toHaveBeenCalledTimes(1);
    expect(String(warn.mock.calls[0][0])).toContain(START.job_id);

    // The strict function still rejects: the swallow belongs to the wrapper,
    // not to the statement.
    await expect(recordJobStart(START, query)).rejects.toThrow("does not exist");
    warn.mockRestore();
  });

  it("retries a transient failure with the same terminal fact", async () => {
    const query = vi.fn().mockRejectedValueOnce(new Error("offline")).mockResolvedValue({ rows: [] });
    await safeRecordJobFinish(FINISH, query, [0, 0]);
    expect(query).toHaveBeenCalledTimes(2);
    expect(query.mock.calls[1]).toEqual(query.mock.calls[0]);
    expect(FINISH_JOB_SQL).toContain("state IN ('accepted', 'running')");
  });

  it("swallows a finish failure and warns", async () => {
    const warn = vi.spyOn(console, "warn").mockImplementation(() => {});
    const query: QueryFn = async () => {
      throw new Error("connection terminated");
    };

    await expect(safeRecordJobFinish(FINISH, query, [0])).resolves.toBeUndefined();
    expect(warn).toHaveBeenCalledTimes(1);
    expect(String(warn.mock.calls[0][0])).toContain(FINISH.job_id);

    await expect(recordJobFinish(FINISH, query)).rejects.toThrow("terminated");
    warn.mockRestore();
  });
});
