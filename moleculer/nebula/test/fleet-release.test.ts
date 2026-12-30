import request from "supertest";
import { Pool } from "pg";

/**
 * Hermetic contract tests for `/api/fleet/*` on the Moleculer nebula twin (:4101).
 * Proves the twin mounts the exact same fleet control-plane routes, validation,
 * and drain-status fail-closed behavior as `typescript/nebula-srv`.
 */
jest.mock("pg", () => {
  const mPool: any = { query: jest.fn(), end: jest.fn() };
  mPool.connect = jest.fn(async () => ({ query: mPool.query, release: jest.fn() }));
  return { Pool: jest.fn(() => mPool) };
});

import app from "../services/express-app.js";

const poolMock = (Pool as unknown as jest.Mock).mock.results[0].value as {
  query: jest.Mock;
  end: jest.Mock;
};

const SHA = "abcdef1234567890abcdef1234567890abcdef12";
const REL_ID = "11111111-1111-4111-8111-111111111111";

beforeEach(() => {
  poolMock.query.mockReset();
  poolMock.query.mockResolvedValue({ rows: [], rowCount: 0 });
});

describe("moleculer/nebula fleet release control-plane parity", () => {
  it("GET /api/fleet/releases validates state filter before hitting DB", async () => {
    const res = await request(app).get("/api/fleet/releases?status=bogus");
    expect(res.status).toBe(400);
    expect(res.body.error).toBe("validation_failed");
    expect(poolMock.query).not.toHaveBeenCalled();
  });

  it("POST /api/fleet/releases creates a draft release and echoes merged/approved blocks", async () => {
    const now = new Date("2026-12-29T00:00:00Z");
    poolMock.query
      .mockResolvedValueOnce({ rows: [] }) // idempotency lookup
      .mockResolvedValueOnce({
        rows: [
          {
            release_id: REL_ID,
            release_key: "main@abcdef123456",
            repository: "markpippins/nexus",
            branch: "main",
            merged_sha: SHA,
            desired_sha: SHA,
            min_migration_label: "V246__deploy_release_control_plane",
            ci_run_id: "ci-1",
            state: "draft",
            requested_by: "devops",
            approved_by: null,
            approved_at: null,
            reason: null,
            idempotency_key: "key-1",
            rollback_of_release_id: null,
            wave_policy: {},
            halted_reason: null,
            created_at: now,
            updated_at: now,
          },
        ],
      });

    const res = await request(app)
      .post("/api/fleet/releases")
      .set("Idempotency-Key", "key-1")
      .send({ source: { sha: SHA }, ciRunId: "ci-1", requestedBy: "devops" });

    expect(res.status).toBe(201);
    expect(res.body.id).toBe(REL_ID);
    expect(res.body.state).toBe("draft");
    expect(res.body.merged.state).toBe("VERIFIED");
    expect(res.body.approved.state).toBe("PENDING");
  });

  it("GET /api/fleet/release-status returns clean empty composite payload when no releases exist", async () => {
    poolMock.query
      .mockResolvedValueOnce({ rows: [] }) // target release
      .mockResolvedValueOnce({ rows: [] }); // service specs

    const res = await request(app).get("/api/fleet/release-status");
    expect(res.status).toBe(200);
    expect(res.body.release).toBeNull();
    expect(res.body.merged.state).toBe("UNKNOWN");
    expect(res.body.approved.state).toBe("PENDING");
    expect(res.body.running.state).toBe("NOT_STARTED");
    expect(res.body.halt.active).toBe(false);
    expect(res.body.actions.canPromote).toBe(false);
  });

  it("GET /api/fleet/drain-status queries real tables and fails closed on DB error", async () => {
    poolMock.query
      .mockResolvedValueOnce({ rows: [{ active_count: 0 }] })
      .mockResolvedValueOnce({ rows: [{ active_count: 0 }] })
      .mockResolvedValueOnce({ rows: [{ active_count: 0, stale_count: 0 }] });

    const ok = await request(app).get("/api/fleet/drain-status");
    expect(ok.status).toBe(200);
    expect(ok.body.safeToDrain).toBe(true);
    expect(String(poolMock.query.mock.calls[0][0])).toContain("nebula.harness_jobs");
    expect(String(poolMock.query.mock.calls[1][0])).toContain("execution.attempts");
    expect(String(poolMock.query.mock.calls[2][0])).toContain("execution.leases");

    poolMock.query.mockRejectedValueOnce(new Error("db offline"));
    const fail = await request(app).get("/api/fleet/drain-status");
    expect(fail.status).toBe(503);
    expect(fail.body.safeToDrain).toBe(false);
  });

  it("GET /api/fleet/service-specs?host=... excludes RETIRED endpoints and matches bare unit names", async () => {
    const now = new Date("2026-12-29T00:00:00Z");
    poolMock.query.mockResolvedValueOnce({
      rows: [
        {
          service_name: "assembly-srv",
          enabled: true,
          build_command: "cd typescript/assembly-srv && npm ci --prefer-offline --no-audit --no-fund && npm run typecheck",
          unit_name: "assembly-srv.service",
          wave: 1,
          dependencies: ["db-migrations", "nebula-srv"],
          restart_policy: "halt_on_failure",
          health_url: "http://localhost:3107/health",
          health_timeout_ms: 15000,
          health_retries: 3,
          contract_probe: {},
          drain_metadata: {},
          metadata_json: {},
          created_at: now,
          updated_at: now,
        },
      ],
    });

    const res = await request(app).get("/api/fleet/service-specs?host=cesium");
    expect(res.status).toBe(200);
    expect(res.body.total).toBe(1);
    expect(res.body.items[0].serviceName).toBe("assembly-srv");

    const sql = String(poolMock.query.mock.calls[0][0]);
    const params = poolMock.query.mock.calls[0][1];
    expect(sql).toContain("ep.status <> 'RETIRED'");
    expect(sql).toContain("ep.unit = ss.service_name");
    expect(sql).toContain("regexp_replace(ss.unit_name, '\\.service$', '')");
    expect(params).toEqual([null, null, null, "cesium"]);
  });

  it("PUT /api/fleet/service-specs/:service rejects out-of-range wave before DB", async () => {
    const res = await request(app)
      .put("/api/fleet/service-specs/nebula-srv")
      .send({ wave: 4 });
    expect(res.status).toBe(400);
    expect(res.body.error).toBe("validation_failed");
    expect(poolMock.query).not.toHaveBeenCalled();
  });

  it("POST /api/fleet/receipts validates outcome vocabulary before DB", async () => {
    const res = await request(app)
      .post("/api/fleet/receipts")
      .send({ release_id: REL_ID, host: "titanium", service: "nebula-srv", to_sha: SHA, outcome: "unknown" });
    expect(res.status).toBe(400);
    expect(res.body.error).toBe("validation_failed");
    expect(poolMock.query).not.toHaveBeenCalled();
  });
});
