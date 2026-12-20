/**
 * Unit test: shared concurrency admission governor seam (src/capacity-admission.ts).
 *
 * Usage: npx tsx tests/capacity-admission.test.ts
 */
import {
  CAPACITY_ADMISSION_SQL,
  RESERVE_CAPACITY_SQL,
  checkCapacityAdmission,
} from "../src/capacity-admission";

let passed = 0;
let failed = 0;

function assert(cond: boolean, label: string): void {
  if (cond) {
    passed++;
    console.log(`  ✓ ${label}`);
  } else {
    failed++;
    console.error(`  ✗ ${label}`);
  }
}

async function main(): Promise<void> {
  console.log("== allowed ==");
  {
    const calls: Array<{ sql: string; values?: unknown[] }> = [];
    const query = async (sql: string, values?: unknown[]) => {
      calls.push({ sql, values });
      return { rows: [{ allowed: true, reason: "allowed" }] };
    };
    const result = await checkCapacityAdmission(
      {
        role: "devops",
        requestId: "req-1",
        providerModel: "provider/model",
        campaign: "camp-1",
        resource: "gpu",
        lineage: "root-1",
        priority: "normal",
        writer: "writer-1",
        timeWindow: "2026-12-18T10",
        claimId: "claim-1",
      },
      query
    );
    assert(result.ok === true, "allowed decision returns ok");
    assert(calls.length === 1 && calls[0].sql === CAPACITY_ADMISSION_SQL, "SQL authority called");
    assert(calls[0].values?.[0] === "devops", "role passed first");
    assert(calls[0].values?.[9] === "claim-1", "claim id passed tenth");
  }

  console.log("== omitted optional dimensions ==");
  {
    const calls: Array<{ sql: string; values?: unknown[] }> = [];
    const query = async (sql: string, values?: unknown[]) => {
      calls.push({ sql, values });
      return { rows: [{ allowed: true }] };
    };
    const result = await checkCapacityAdmission({ role: "  builder  " }, query);
    assert(result.ok === true, "allowed without optional dimensions");
    assert(calls[0].values?.[0] === "builder", "role is trimmed");
    assert(
      JSON.stringify(calls[0].values?.slice(1)) === JSON.stringify([null, null, null, null, null, null, null, null, null]),
      "missing dimensions pass null"
    );
  }

  console.log("== unclaimed launch reservation ==");
  {
    const calls: Array<{ sql: string; values?: unknown[] }> = [];
    const query = async (sql: string, values?: unknown[]) => {
      calls.push({ sql, values });
      return { rows: [{ allowed: true }] };
    };
    const result = await checkCapacityAdmission(
      {
        role: "devops",
        reservation: {
          jobId: "job-1",
          harnessId: "harn-opencode",
          promptFile: "/tmp/prompt-1.md",
        },
      },
      query
    );
    assert(result.ok === true, "reservation decision returns ok");
    assert(calls.length === 1 && calls[0].sql === RESERVE_CAPACITY_SQL, "reservation SQL called");
    assert(calls[0].values?.length === 13, "reservation params appended");
    assert(calls[0].values?.[10] === "job-1", "job id passed eleventh");
    assert(calls[0].values?.[11] === "harn-opencode", "harness id passed twelfth");
    assert(calls[0].values?.[12] === "/tmp/prompt-1.md", "prompt file passed thirteenth");
  }

  console.log("== denial mapping ==");
  {
    const query = async () => ({
      rows: [
        {
          allowed: false,
          denied_dimension: "role",
          denied_key: "devops",
          limit_value: 1,
          active_count: 1,
          reason: "capacity_denied",
          event_id: "evt-1",
        },
      ],
    });
    const result = await checkCapacityAdmission({ role: "devops" }, query);
    assert(result.ok === false, "denied decision returns not ok");
    if (!result.ok) {
      assert(result.status === 429, "denial is HTTP 429");
      assert(result.code === "capacity_denied", "code is capacity_denied");
      assert(result.outcome === "CAPACITY_DENIED", "outcome is CAPACITY_DENIED");
      assert(result.dimension === "role", "dimension preserved");
      assert(result.dimension_key === "devops", "dimension key preserved");
      assert(result.limit === 1 && result.active === 1, "limit and active preserved");
    }
  }

  console.log("== queue on outage ==");
  {
    const empty = await checkCapacityAdmission(
      { role: "devops" },
      async () => ({ rows: [] })
    );
    assert(!empty.ok && empty.status === 503, "missing decision row queues");
    const broken = await checkCapacityAdmission(
      { role: "devops" },
      async () => {
        throw new Error("db down");
      }
    );
    assert(!broken.ok && broken.status === 503, "query error queues");
  }

  console.log(`\n${passed} passed, ${failed} failed`);
  if (failed > 0) process.exit(1);
}

main().catch((err) => {
  console.error(err);
  process.exit(1);
});
