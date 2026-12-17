/**
 * PEB governance orchestration — port of
 * python/peb-kernel/src/peb_kernel/engine.py.
 */
import {
  AdmissionPath,
  AdmissionResponse,
  MalformedAdmissionRequest,
  PebAdmissionResult,
  PebTransaction,
  PebViolation,
  transactionOnCreate,
  violationSeverityFromMcp,
  violationTypeFromMcp,
  acceptedResponse,
  deniedResponse,
  newUuid,
  pyError,
  pythonIsoFromDate,
  utcNow,
} from "./domain.js";
import type { ResolutionExecutionClaimPort } from "./adapters.js";
import { PebHashService } from "./hashing.js";
import { PebKeychainsAdapter } from "./keychains.js";
import type { PebStore } from "./store.js";

function isMapping(value: unknown): value is Record<string, any> {
  return value !== null && typeof value === "object" && !Array.isArray(value);
}

export class InvariantValidator {
  validate(transaction: PebTransaction | null | undefined): boolean {
    if (!transaction) {
      console.warn("[peb-kernel] InvariantValidator: rejecting null transaction");
      return false;
    }
    if (!transaction.toolName || !transaction.toolName.trim()) {
      console.warn("[peb-kernel] InvariantValidator: rejecting blank toolName");
      return false;
    }
    if (AdmissionPath.fromToolName(transaction.toolName).is(AdmissionPath.UNKNOWN)) {
      console.warn(
        `[peb-kernel] InvariantValidator: rejecting unknown toolName ${JSON.stringify(transaction.toolName)}`,
      );
      return false;
    }
    if (!transaction.entityId || !transaction.entityId.trim()) {
      console.warn("[peb-kernel] InvariantValidator: rejecting blank entityId");
      return false;
    }
    if (transaction.input === null || transaction.input === undefined) {
      console.warn("[peb-kernel] InvariantValidator: rejecting null input");
      return false;
    }
    return true;
  }
}

export class PebTransactionEngine {
  constructor(
    private store: PebStore,
    public hashService: PebHashService = new PebHashService(),
  ) {}

  async beginTransaction(transaction: PebTransaction): Promise<PebTransaction> {
    if (transaction.beforeHash === null || transaction.beforeHash === undefined) {
      const states = await this.store.listStates();
      const latest = await this.store.latestDecision();
      transaction.beforeHash = this.hashService.computeSystemHash(states, latest).value;
    }
    return this.store.saveTransaction(transaction);
  }

  async commitTransaction(transaction: PebTransaction): Promise<PebTransaction> {
    transaction.committedAt = pythonIsoFromDate(utcNow());
    if (transaction.afterHash === null || transaction.afterHash === undefined) {
      const states = await this.store.listStates();
      const latest = await this.store.latestDecision();
      transaction.afterHash = this.hashService.computeSystemHash(states, latest).value;
    }
    return this.store.saveTransaction(transaction);
  }
}

export class PebViolationEngine {
  constructor(private store: PebStore) {}

  async ingest(transaction: PebTransaction): Promise<PebViolation> {
    if (!isMapping(transaction.input)) {
      throw new MalformedAdmissionRequest(
        "peb_report_violation requires a non-null input payload",
      );
    }
    const input = transaction.input;
    const violationTypeRaw = input.violation_type;
    const severityRaw = input.severity;
    if (typeof violationTypeRaw !== "string") {
      throw new MalformedAdmissionRequest(
        "peb_report_violation requires a textual 'violation_type' field",
      );
    }
    if (typeof severityRaw !== "string") {
      throw new MalformedAdmissionRequest(
        "peb_report_violation requires a textual 'severity' field",
      );
    }
    const violation: PebViolation = {
      id: newUuid(),
      transactionId: transaction.id,
      violationType: violationTypeFromMcp(violationTypeRaw),
      severity: violationSeverityFromMcp(severityRaw),
      entityId: transaction.entityId,
      capabilityAttempted:
        typeof input.capability_attempted === "string" ? input.capability_attempted : null,
      context: { ...input },
      resolution: "REJECTED",
      createdAt: pythonIsoFromDate(utcNow()),
    };
    return this.store.saveViolation(violation);
  }

  async recordExecutionAdmissionRejection(
    transaction: PebTransaction,
    reason: string | null,
  ): Promise<PebViolation> {
    const violation: PebViolation = {
      id: newUuid(),
      transactionId: transaction.id,
      violationType: "AUTHORITY_LEAKAGE",
      severity: "HARD",
      entityId: transaction.entityId,
      capabilityAttempted: "execution_claim_admission",
      context: { reason: reason || "UNKNOWN", input: transaction.input },
      resolution: "REJECTED",
      createdAt: pythonIsoFromDate(utcNow()),
    };
    return this.store.saveViolation(violation);
  }

  async recordCapabilityRejection(
    transaction: PebTransaction,
    reason: string,
  ): Promise<PebViolation> {
    const declared = isMapping(transaction.input)
      ? transaction.input.capability_attempted
      : null;
    const violation: PebViolation = {
      id: newUuid(),
      transactionId: transaction.id,
      violationType: "AUTHORITY_LEAKAGE",
      severity: "HARD",
      entityId: transaction.entityId,
      capabilityAttempted: typeof declared === "string" ? declared : "unknown",
      context: { reason, input: transaction.input },
      resolution: "REJECTED",
      createdAt: pythonIsoFromDate(utcNow()),
    };
    return this.store.saveViolation(violation);
  }
}

export interface GovernanceEngineOptions {
  validator?: InvariantValidator;
  transactionEngine?: PebTransactionEngine;
  violationEngine?: PebViolationEngine;
  resolutionClaimAdapter?: ResolutionExecutionClaimPort | null;
  keychainsAdapter?: PebKeychainsAdapter | null;
}

export class PebGovernanceEngine {
  readonly store: PebStore;
  readonly validator: InvariantValidator;
  readonly transactionEngine: PebTransactionEngine;
  readonly violationEngine: PebViolationEngine;
  readonly resolutionClaimAdapter: ResolutionExecutionClaimPort | null;
  readonly keychainsAdapter: PebKeychainsAdapter;

  constructor(store: PebStore, options: GovernanceEngineOptions = {}) {
    this.store = store;
    this.validator = options.validator ?? new InvariantValidator();
    this.transactionEngine = options.transactionEngine ?? new PebTransactionEngine(store);
    this.violationEngine = options.violationEngine ?? new PebViolationEngine(store);
    this.resolutionClaimAdapter = options.resolutionClaimAdapter ?? null;
    this.keychainsAdapter = options.keychainsAdapter ?? new PebKeychainsAdapter();
  }

  async process(request: PebTransaction): Promise<void> {
    if (this.validator.validate(request)) {
      await this.store.transaction(async () => {
        const transaction = await this.transactionEngine.beginTransaction(request);
        await this.transactionEngine.commitTransaction(transaction);
      });
    }
  }

  async processForPath(
    request: PebTransaction,
    path?: AdmissionPath | null,
  ): Promise<AdmissionResponse> {
    const effectivePath = path ?? AdmissionPath.fromToolName(request.toolName);
    const bypassValidator = effectivePath.is(AdmissionPath.REPORT_VIOLATION);
    const validatorPassed = bypassValidator || this.validator.validate(request);
    const carriesExecutionClaim = PebGovernanceEngine.carriesExecutionClaim(request);
    let executionAdmissionReason: string | null = null;
    let executionAdmissionPassed = true;

    if (validatorPassed && carriesExecutionClaim) {
      // Assign the PEB identity before resolution admission so the
      // resolution-side receipt correlates to the persisted transaction.
      transactionOnCreate(request);
    }

    request.admissionResult =
      bypassValidator || !validatorPassed
        ? "REJECTED"
        : effectivePath.defaultAdmissionResult();

    let transaction!: PebTransaction;
    let capabilityDenominatedReason: string | null = null;
    let capabilityDenied = false;

    await this.store.transaction(async () => {
      transaction = await this.transactionEngine.beginTransaction(request);

      if (validatorPassed && carriesExecutionClaim) {
        if (!this.resolutionClaimAdapter) {
          executionAdmissionPassed = false;
          executionAdmissionReason = "RESOLUTION_ADMISSION_UNAVAILABLE";
        } else {
          const assessment = await this.resolutionClaimAdapter.admitVerifiedExecutionClaim(
            transaction.id,
            transaction.input,
          );
          executionAdmissionPassed = assessment.admitted;
          executionAdmissionReason = assessment.reason;
        }
        if (!executionAdmissionPassed) {
          transaction.admissionResult = "REJECTED";
          await this.violationEngine.recordExecutionAdmissionRejection(
            transaction,
            executionAdmissionReason,
          );
        }
      }

      const capabilityDenialReason = await this.capabilityGate(request);
      capabilityDenominatedReason = capabilityDenialReason;
      if (
        capabilityDenialReason !== null &&
        transaction.admissionResult !== "REJECTED"
      ) {
        transaction.admissionResult = "REJECTED";
        capabilityDenied = true;
        await this.violationEngine.recordCapabilityRejection(
          transaction,
          capabilityDenialReason,
        );
      }

      try {
        await this.store.recordKernelEvent(transaction);
      } catch (err) {
        console.warn(
          `[peb-kernel] Kernel event linkage failed for transaction ${transaction.id}: ${pyError(err)}`,
        );
      }

      await this.transactionEngine.commitTransaction(transaction);
      if (bypassValidator) {
        await this.violationEngine.ingest(transaction);
      }
      const connection = this.store.connection();
      if (connection !== null) {
        await this.keychainsAdapter.emitTransaction(connection, transaction);
      }
    });

    if (bypassValidator) return acceptedResponse("Violation recorded as REJECTED");
    if (!validatorPassed) return deniedResponse("Admission denied by invariant validator");
    if (!executionAdmissionPassed) {
      return deniedResponse(
        `Execution claim admission denied: ${executionAdmissionReason}`,
      );
    }
    if (capabilityDenied) {
      return deniedResponse(
        `Admission denied by capability registry: ${capabilityDenominatedReason}`,
      );
    }
    const message =
      effectivePath.is(AdmissionPath.VALIDATE)
        ? "Validation processed"
        : effectivePath.is(AdmissionPath.MUTATE)
          ? "Mutation processed"
          : effectivePath.is(AdmissionPath.UNKNOWN)
            ? "Routed (unknown tool)"
            : "Transaction processed";
    return acceptedResponse(message);
  }

  static carriesExecutionClaim(request: PebTransaction): boolean {
    return (
      request !== null &&
      request !== undefined &&
      isMapping(request.input) &&
      isMapping(request.input.execution_claim)
    );
  }

  private async capabilityGate(request: PebTransaction): Promise<string | null> {
    let registered: Awaited<ReturnType<PebStore["listCapabilities"]>>;
    try {
      registered = await this.store.transaction(() => this.store.listCapabilities());
    } catch {
      console.warn("[peb-kernel] Capability registry read failed; skipping gate");
      return null;
    }
    if (!registered.length || !isMapping(request.input)) return null;
    const active = new Set(
      registered.filter((c) => c.active).map((c) => c.capability),
    );
    const declared = request.input.capability_attempted;
    if (typeof declared !== "string" || !declared) return null;
    if (active.has(declared)) return null;
    return `CAPABILITY_NOT_GRANTED:${declared}`;
  }
}
