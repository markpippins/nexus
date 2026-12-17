/**
 * HTTP/DB adapters for PEB's external integration ports — port of the
 * resolution execution-claim admission path in
 * python/peb-kernel/src/peb_kernel/adapters.py.
 */
import { Client } from "pg";
import type { PoolClient } from "pg";
import { ExecutionClaimAdmission, claimAdmitted, claimRejected, parseUuid } from "./domain.js";

export interface ResolutionExecutionClaimPort {
  admitVerifiedExecutionClaim(
    pebTransactionId: string | null,
    input: any,
  ): Promise<ExecutionClaimAdmission>;
}

function firstText(node: any, ...names: string[]): string | null {
  if (!node || typeof node !== "object" || Array.isArray(node)) return null;
  for (const name of names) {
    const value = node[name];
    if (typeof value === "string" && value.trim()) return value;
  }
  return null;
}

function safeUuid(value: string | null): string | null {
  if (value === null) return null;
  try {
    return parseUuid(value);
  } catch {
    return null;
  }
}

export class ResolutionExecutionClaimAdapter implements ResolutionExecutionClaimPort {
  static readonly EXPECTED_SOURCE_SYSTEM = "git-verifier";
  static readonly EXPECTED_EVIDENCE_KIND = "git_ref_commit";
  private dsn?: string;

  constructor(dsn?: string | null) {
    this.dsn = dsn || undefined;
  }

  async admitVerifiedExecutionClaim(
    pebTransactionId: string | null,
    input: any,
  ): Promise<ExecutionClaimAdmission> {
    if (
      pebTransactionId === null ||
      pebTransactionId === undefined ||
      !input ||
      typeof input !== "object" ||
      Array.isArray(input)
    ) {
      return claimRejected("MISSING_EXECUTION_CLAIM_EVIDENCE_ENVELOPE");
    }
    if (
      !input.execution_claim ||
      typeof input.execution_claim !== "object" ||
      Array.isArray(input.execution_claim)
    ) {
      return claimRejected("MISSING_EXECUTION_CLAIM_EVIDENCE_ENVELOPE");
    }
    if (
      !input.execution_evidence ||
      typeof input.execution_evidence !== "object" ||
      Array.isArray(input.execution_evidence)
    ) {
      return claimRejected("MISSING_EXECUTION_CLAIM_EVIDENCE_ENVELOPE");
    }

    const claim = input.execution_claim;
    const evidence = input.execution_evidence;
    const context = input.execution_context &&
      typeof input.execution_context === "object" &&
      !Array.isArray(input.execution_context)
      ? input.execution_context
      : {};

    const claimId = safeUuid(firstText(claim, "resolution_claim_id", "id"));
    const evidenceId = safeUuid(firstText(evidence, "resolution_evidence_id", "id"));
    const policyHash =
      firstText(context, "policy_version_hash") ?? firstText(evidence, "policy_version_hash");
    const leaseId = firstText(context, "lease_id") ?? firstText(evidence, "lease_id");
    const grantId = firstText(context, "grant_id") ?? firstText(evidence, "grant_id");
    const attemptId = firstText(context, "attempt_id") ?? firstText(evidence, "attempt_id");

    if (!claimId || !evidenceId || !policyHash || !leaseId || !grantId || !attemptId) {
      return claimRejected("INVALID_EXECUTION_CLAIM_EVIDENCE_CONTEXT");
    }

    const dsn =
      this.dsn ||
      process.env.PEB_DATABASE_URL ||
      "postgresql://pguser:pgpass@localhost:5432/nexus";
    let row: any = null;
    const client = new Client({ connectionString: dsn });
    try {
      await client.connect();
      const res = await client.query(
        `SELECT admitted, reason, receipt_id
         FROM resolution.admit_verified_execution_claim($1, $2, $3, $4, $5, $6, $7, $8, $9)`,
        [
          String(pebTransactionId),
          String(claimId),
          String(evidenceId),
          policyHash,
          leaseId,
          grantId,
          attemptId,
          ResolutionExecutionClaimAdapter.EXPECTED_SOURCE_SYSTEM,
          ResolutionExecutionClaimAdapter.EXPECTED_EVIDENCE_KIND,
        ],
      );
      row = res.rows[0] ?? null;
    } catch {
      // resolution migration missing or DB unavailable: fail closed
      return claimRejected("RESOLUTION_ADMISSION_UNAVAILABLE");
    } finally {
      await client.end().catch(() => {});
    }

    if (!row) return claimRejected("RESOLUTION_ADMISSION_NO_RESULT");
    const admitted = Boolean(row.admitted);
    const reason = row.reason;
    const receiptId = row.receipt_id ? safeUuid(String(row.receipt_id)) : null;
    if (admitted) return claimAdmitted(reason || "", receiptId);
    return claimRejected(reason || "UNKNOWN");
  }
}

export type OutboxConnection = PoolClient;
