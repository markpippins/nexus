import {
  dispenseWorkRequest,
  claimIdPrefixOf,
  recommendedWorktreeFor,
} from "../src/workrequest-dispense";
import { readFileSync } from "fs";
import { join } from "path";

const REQUEST_ID = "11111111-1111-4111-8111-111111111111";
const CLAIM_ID = "abcdef12-3456-4789-8abc-def012345678";
const LEASE_ID = "99999999-9999-4999-8999-999999999999";

const claimRow = {
  claim_id: CLAIM_ID,
  request_id: REQUEST_ID,
  role: "engineer",
  title: "Pull-side dispense parity",
  description: "Claim next work request for stateless worker",
  context: { objective: "Verify parity", campaign: "track-4" },
  constraints: {},
  request_kind: "build",
  prior_business_status: "APPROVED",
  lease_expires_at: "2026-12-29T22:00:00.000Z",
};

test("dispense implementation is byte-identical to nebula-srv", () => {
  expect(readFileSync(join(__dirname, "../src/workrequest-dispense.ts"))).toEqual(
    readFileSync(join(__dirname, "../../../typescript/nebula-srv/src/workrequest-dispense.ts"))
  );
});

test("returns HTTP 200 dispensed=false queue_empty when queue has no eligible work", async () => {
  const query = jest.fn().mockResolvedValue({ rows: [] });
  const result = await dispenseWorkRequest({ query }, { role: "engineer" });
  expect(result).toEqual({
    status: 200,
    body: {
      dispensed: false,
      reason: "queue_empty",
      role: "engineer",
      scope: "default",
    },
  });
  expect(query).toHaveBeenCalledTimes(1);
  expect(query.mock.calls[0][0]).toContain("resolution.work_request_claim_next($1, $2)");
  expect(query.mock.calls[0][1]).toEqual(["engineer", 900]);
});

test("dispenses next claim with recommendedWorktree and outcomeEndpoint", async () => {
  const query = jest.fn().mockResolvedValue({ rows: [claimRow] });
  const result = await dispenseWorkRequest(
    { query },
    { role: "engineer", leaseSeconds: 600, scope: "pool" }
  );
  expect(result.status).toBe(200);
  expect(result.body.dispensed).toBe(true);
  expect(result.body.scope).toBe("pool");
  expect(result.body.recommendedWorktree).toBe(
    "/home/codex/dev/nexus-worktrees/wr-abcdef12-345"
  );
  expect(result.body.recommendedBranch).toBe("wr/abcdef12-345");
  expect(result.body.outcomeEndpoint).toBe(`/api/work-requests/${REQUEST_ID}/outcome`);
  expect(result.body.claim.claimId).toBe(CLAIM_ID);
});

test("filters by campaign using static parameterized CTE", async () => {
  const query = jest.fn().mockResolvedValue({ rows: [claimRow] });
  const result = await dispenseWorkRequest(
    { query },
    { role: "engineer", campaign: "track-4" }
  );
  expect(result.status).toBe(200);
  expect(result.body.dispensed).toBe(true);
  expect(result.body.campaign).toBe("track-4");
  expect(query.mock.calls[0][0]).toContain(
    "COALESCE(NULLIF(wr.context->>'campaign', ''), 'default') = $3"
  );
  expect(query.mock.calls[0][1]).toEqual(["engineer", 900, "track-4"]);
});

test("fails closed with 409 LEASE_REQUIRED when consumeRoleLease=true and no active lease exists", async () => {
  const query = jest.fn().mockResolvedValue({ rows: [] });
  const result = await dispenseWorkRequest(
    { query },
    { role: "engineer", consumeRoleLease: true }
  );
  expect(result.status).toBe(409);
  expect(result.body.error).toBe("LEASE_REQUIRED");
  expect(query).toHaveBeenCalledTimes(1);
});

test("fails closed with 409 BUDGET_EXHAUSTED when lease budget is already consumed", async () => {
  const query = jest.fn().mockResolvedValue({
    rows: [{ id: LEASE_ID, role: "engineer", budget_units: 2, consumed_units: 2 }],
  });
  const result = await dispenseWorkRequest(
    { query },
    { role: "engineer", consumeRoleLease: true }
  );
  expect(result.status).toBe(409);
  expect(result.body.error).toBe("BUDGET_EXHAUSTED");
  expect(query).toHaveBeenCalledTimes(1);
});

test("consumes 1 lease unit and binds holderSessionId on successful dispense", async () => {
  const query = jest
    .fn()
    .mockResolvedValueOnce({
      rows: [{ id: LEASE_ID, role: "engineer", budget_units: 3, consumed_units: 1 }],
    })
    .mockResolvedValueOnce({ rows: [claimRow] })
    .mockResolvedValueOnce({
      rows: [{ id: LEASE_ID, role: "engineer", budget_units: 3, consumed_units: 2 }],
    })
    .mockResolvedValueOnce({ rows: [] });

  const result = await dispenseWorkRequest(
    { query },
    {
      role: "engineer",
      consumeRoleLease: true,
      holderSessionId: "codex-worker-7",
    }
  );
  expect(result.status).toBe(200);
  expect(result.body.dispensed).toBe(true);
  expect(result.body.roleLease).toEqual({
    leaseId: LEASE_ID,
    consumed: 2,
    budget: 3,
    exhausted: false,
  });
  expect(result.body.claim.harnessJobId).toBe("codex-worker-7:abcdef12-345");
});

test("rejects invalid role with HTTP 400 before querying", async () => {
  const query = jest.fn();
  const result = await dispenseWorkRequest({ query }, { role: "invalid role!" });
  expect(result.status).toBe(400);
  expect(result.body.error).toBe("invalid_role");
  expect(query).not.toHaveBeenCalled();
  expect(claimIdPrefixOf(CLAIM_ID)).toBe("abcdef12-345");
  expect(recommendedWorktreeFor(CLAIM_ID)).toBe(
    "/home/codex/dev/nexus-worktrees/wr-abcdef12-345"
  );
});
