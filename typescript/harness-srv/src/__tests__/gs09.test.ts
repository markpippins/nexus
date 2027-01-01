import { describe, expect, it, vi } from "vitest";
import type { Pool } from "pg";
import { reserveScoped, validLaunch } from "../gs09";

const grant = {
  lease_id: "41be3537-a72d-4bda-8f0e-6a3d1e25af97",
  holder_session_id: "a81fea36-6d35-4e6c-97b5-a169313fb092",
  job_id: "cf8d04ff-a30d-4176-a7d7-8599625ac41b",
  scope: "gs09-trial", model: "primary", consumed_before: 1,
};
const params = {
  role: "planner", providerModel: grant.model,
  reservation: { jobId: grant.job_id, harnessId: "harn-codex-cli", promptFile: "/fixture" },
};
function fixture(allowed = true, updated = true) {
  const query = vi.fn(async (text: string, _values?: unknown[]) => {
    if (text.includes("WITH decision")) return { rows: [{ allowed }] };
    if (text.includes("UPDATE tackle")) return { rows: updated ? [{ expires: 123456 }] : [] };
    return { rows: [] };
  });
  const release = vi.fn();
  const pool = { connect: vi.fn(async () => ({ query, release })) } as unknown as Pool;
  return { query, pool, release };
}

describe("GS09 scoped launches", () => {
  it.each([{scope:"default"}, {scope:"gs09-../x"}, {lease_id:""}, {holder_session_id:""},
           {job_id:"../x"}, {model:"fallback"}, {consumed_before:-1}, {consumed_before:0.1}])(
    "rejects invalid grant %o", change => {
      expect(validLaunch({...grant, ...change}, "planner", "primary", "harn-codex-cli")).toBe(false);
    });
  it("does not accept arbitrary role, harness, claim, or mismatched job", async () => {
    const { pool } = fixture();
    expect(validLaunch(grant, "engineer", "primary", "harn-codex-cli")).toBe(false);
    expect(validLaunch(grant, "planner", "primary", "harn-opencode")).toBe(false);
    expect(await reserveScoped(pool, grant, {...params, claimId: grant.job_id})).toBeNull();
    expect(await reserveScoped(pool, grant, {...params, reservation: undefined})).toBeNull();
    expect(await reserveScoped(pool, {...grant, job_id: grant.lease_id}, params)).toBeNull();
    expect(pool.connect).not.toHaveBeenCalled();
  });
  it("commits capacity reservation and exactly one scoped debit together", async () => {
    const { pool, query, release } = fixture();
    expect(await reserveScoped(pool, grant, params)).toEqual({ok:true, expires:123456});
    const calls = query.mock.calls;
    expect(calls[0][0]).toBe("BEGIN");
    expect(calls[2][0]).toContain("INSERT INTO nebula.harness_jobs");
    expect(calls[2][1]?.[10]).toBe(grant.job_id);
    expect(calls[3][1]).toEqual([grant.lease_id, "planner", grant.scope, grant.holder_session_id,
                                  grant.model, grant.consumed_before]);
    for (const fragment of ["consumed_units=$6", "consumed_units < budget_units", "expires_at",
                            "window_start", "window_end", "channel='workrequest'", "status='ACTIVE'"]) {
      expect(calls[3][0]).toContain(fragment);
    }
    expect(calls[4][0]).toBe("COMMIT");
    expect(release).toHaveBeenCalledOnce();
  });
  it("does not charge denied capacity", async () => {
    const { pool, query } = fixture(false);
    expect(await reserveScoped(pool, grant, params)).toMatchObject({ok:false,status:429});
    expect(query.mock.calls.some(([sql]) => sql.includes("UPDATE tackle"))).toBe(false);
    expect(query).toHaveBeenLastCalledWith("ROLLBACK");
  });
  it("rolls back an unchargeable reservation", async () => {
    const { pool, query, release } = fixture(true, false);
    expect(await reserveScoped(pool, grant, params)).toBeNull();
    expect(query).toHaveBeenLastCalledWith("ROLLBACK");
    expect(release).toHaveBeenCalledOnce();
  });
  it("cancels and releases on transport failure", async () => {
    const { pool, query, release } = fixture();
    query.mockRejectedValueOnce(new Error("offline"));
    await expect(reserveScoped(pool, grant, params)).rejects.toThrow("offline");
    expect(query).toHaveBeenLastCalledWith("ROLLBACK");
    expect(release).toHaveBeenCalledOnce();
  });
});
