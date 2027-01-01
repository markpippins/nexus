// GS-09 opt-in: a single model attempt, a scoped budget and a caller-persisted
// job UUID. The durable job reservation and lease debit commit together.
import type { Pool } from "pg";
import { checkCapacityAdmission, type CapacityAdmissionParams, type CapacityAdmissionResult } from "./capacity-admission";

export interface ScopedLaunch {
  lease_id: string;
  holder_session_id: string;
  scope: string;
  model: string;
  consumed_before: number;
  job_id: string;
}

const UUID = /^[\da-f]{8}-[\da-f]{4}-[\da-f]{4}-[\da-f]{4}-[\da-f]{12}$/;
export function validLaunch(grant: ScopedLaunch, role: string, model: string, harness: string): boolean {
  return Boolean(grant && (role === "planner" || role === "reviewer") &&
    harness === "harn-codex-cli" && grant.model === model && model &&
    typeof grant.scope === "string" && /^gs09-[a-z0-9-]{1,64}$/.test(grant.scope) &&
    [grant.lease_id, grant.holder_session_id, grant.job_id].every(
      id => typeof id === "string" && UUID.test(id)) &&
    Number.isSafeInteger(grant.consumed_before) && grant.consumed_before >= 0);
}

export async function reserveScoped(
  pool: Pool, grant: ScopedLaunch, params: CapacityAdmissionParams,
): Promise<(CapacityAdmissionResult & { expires?: number }) | null> {
  if (params.claimId || !params.reservation || params.reservation.jobId !== grant.job_id ||
      !validLaunch(grant, params.role, params.providerModel ?? "", params.reservation.harnessId)) {
    return null;
  }
  const client = await pool.connect();
  try {
    await client.query("BEGIN");
    await client.query("SET LOCAL lock_timeout = '2s'");
    const capacity = await checkCapacityAdmission(params, (text, values) => client.query(text, values));
    if (!capacity.ok) {
      await client.query("ROLLBACK");
      return capacity;
    }
    // Compare-and-swap fences delayed retries even when the budget exceeds one.
    const { rows } = await client.query(`
      UPDATE tackle.role_leases SET consumed_units=consumed_units+1, updated_at=clock_timestamp()
      WHERE id=$1 AND role=$2 AND scope=$3 AND holder_session_id=$4
        AND channel='workrequest' AND status='ACTIVE' AND model=$5
        AND window_start <= clock_timestamp() AND clock_timestamp() < window_end
        AND clock_timestamp() < expires_at AND consumed_units=$6 AND consumed_units < budget_units
      RETURNING extract(epoch FROM least(window_end, expires_at))::float8 * 1000 AS expires
    `, [grant.lease_id, params.role, grant.scope, grant.holder_session_id,
        grant.model, grant.consumed_before]);
    if (rows.length !== 1 || !Number.isFinite(rows[0].expires)) {
      await client.query("ROLLBACK");
      return null;
    }
    await client.query("COMMIT");
    return { ok: true, expires: rows[0].expires };
  } catch (error) {
    await client.query("ROLLBACK");
    throw error;
  } finally {
    client.release();
  }
}
