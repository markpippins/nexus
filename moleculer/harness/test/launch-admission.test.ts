import request from "supertest";
import { writeFile } from "fs/promises";
import { app, jobs } from "../services/harness-core";
import { pool } from "../services/db";

jest.mock("fs/promises", () => ({
  ...jest.requireActual("fs/promises"),
  appendFile: jest.fn(async () => undefined),
  mkdir: jest.fn(async () => undefined),
  writeFile: jest.fn(async () => { throw new Error("test setup failure"); }),
}));
jest.mock("../services/db", () => ({
  pool: { query: jest.fn() },
  checkConfigAdmission: async () => ({ valid: true }),
  resolveRoleModel: async () => ({
    invocation_mode: "CLI", harness_id: "harn-opencode",
    opencode_model_id: "test/model", fallback_models: [],
  }),
  resolveContext: async () => ({
    role: "planner", harness_id: "harn-opencode", task: { task_slug: "proof" },
    model: { opencode_model_id: "test/model" },
  }),
  emitEvent: async () => "event",
  emitGovernanceReceipt: async () => undefined,
}));

const query = pool.query as jest.Mock;
const claim = "22222222-2222-4222-8222-222222222222";
const direct = { role: "planner", prompt: "proof", work_request_claim_id: claim };
beforeEach(() => {
  jest.spyOn(global, "fetch").mockRejectedValue(new Error("offline"));
  query.mockReset();
  jest.clearAllMocks();
});
afterEach(() => jest.restoreAllMocks());

test.each([
  ["/run", { wind_task_id: "task" }, null],
  ["/run-direct", direct, claim],
  ["/run-direct", { role: "planner", prompt: "proof" }, null],
] as const)("capacity denial at %s precedes registration and execution", async (path, data, subject) => {
  query.mockResolvedValueOnce({ rows: [{ allowed: false, denied_dimension: "role" }] });
  const res = await request(app).post(path).send(data);
  expect(res.status).toBe(429);
  expect(res.body.error).toBe("capacity_denied");
  expect(query).toHaveBeenCalledTimes(1);
  const [sql, args] = query.mock.calls[0];
  expect(sql).toContain("work_request_admission_check");
  expect(sql).toContain("work_request_claim_bind_job");
  expect(sql).toContain("INSERT INTO nebula.harness_jobs");
  expect(args[0]).toBe("planner");
  expect(args.slice(9, 12)).toEqual([subject, res.body.job_id, "harn-opencode"]);
  expect(writeFile).not.toHaveBeenCalled();
  expect(jobs.size).toBe(0);
});

test("missing decision or unavailable authority cannot start a job", async () => {
  query.mockResolvedValueOnce({ rows: [] }).mockRejectedValueOnce(new Error("offline"));
  for (let i = 0; i < 2; i++) {
    const res = await request(app).post("/run-direct").send(direct);
    expect(res.status).toBe(503);
    expect(res.body.admission.reason).toBe("admission_unavailable");
  }
  expect(writeFile).not.toHaveBeenCalled();
});

test("malformed or previously bound claims cannot fall back to direct launches", async () => {
  const bad = await request(app).post("/run-direct").send({ ...direct, work_request_claim_id: "bad" });
  expect(bad.status).toBe(409);
  expect(query).not.toHaveBeenCalled();
  query.mockRejectedValueOnce(new Error("work_request_claim_bind_job: claim_already_bound"));
  const res = await request(app).post("/run-direct").send(direct);
  expect(res.status).toBe(409);
  expect(res.body.code).toBe("claim_already_bound");
  expect(writeFile).not.toHaveBeenCalled();
});

test("a pre-spawn error settles the reserved job", async () => {
  query.mockResolvedValueOnce({ rows: [{ allowed: true }] }).mockResolvedValueOnce({ rowCount: 1 });
  const res = await request(app).post("/run-direct").send(direct);
  expect(res.status).toBe(500);
  expect(writeFile).toHaveBeenCalledTimes(1);
  expect(query.mock.calls[1][0]).toContain("UPDATE nebula.harness_jobs");
  expect(query.mock.calls[1][1].slice(0, 2)).toEqual([res.body.job_id, "failed"]);
});
