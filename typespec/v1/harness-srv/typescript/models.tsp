/**
 * harness-srv — TypeSpec Models
 *
 * Reverse-engineered from typescript/harness-srv/src/index.ts.
 * Domain models for the generic execution harness. No route or verb decorators
 * live here; the reconciler scans this file and must find none.
 */
namespace org.nexus.harnesssrv {

  // ── POST /run ───────────────────────────────────────────────────────

  /** Request body for POST /run. */
  model RunRequest {
    /** wind.tasks.id to execute. */
    @format("uuid")
    wind_task_id: string;
    /** Additional context to merge into the task input spec. */
    context?: Record<unknown>;
    /** Working directory override. */
    work_dir?: string;
    /** Harness id override (default: harn-opencode). */
    harness_id?: string;
    /** Agent name override (for opencode). */
    agent?: string;
    /** Execution timeout in ms (default: 300000). */
    timeout_ms?: int32;
    /** Dry run: resolve context only, do not execute. */
    resolve_only?: boolean;
  }

  /** Outcome code as declared by the task. */
  model OutcomeSummary {
    /** Outcome code. */
    code: string;
    /** Outcome description. */
    description: string;
  }

  /** Parsed OUTCOME declaration from the agent's output. */
  model ParsedOutcome {
    /** Matched outcome code. */
    code: string;
    /** Matched outcome id. */
    id: string;
    /** Match confidence: exact | fuzzy | keyword. */
    confidence: string;
  }

  /** Task summary echoed back to the caller. */
  model TaskSummary {
    /** Wind task id. */
    @format("uuid")
    wind_task_id: string;
    /** Wind task name. */
    wind_task_name: string;
    /** Task slug. */
    task_slug: string;
    /** Task scope. */
    scope: string;
  }

  /** Response body for POST /run. */
  model RunResponse {
    /** Job id (uuid). */
    @format("uuid")
    job_id: string;
    /** Resolved agent role. */
    role: string;
    /** Task summary. */
    task: TaskSummary;
    /** Declared outcomes. */
    outcomes: OutcomeSummary[];
    /** Parsed outcome, or null if none declared. */
    outcome: ParsedOutcome | null;
    /** First 300 chars of the resolved prompt. */
    prompt_preview: string;
    /** Effective harness id. */
    harness_id: string;
    /** Process exit code (0 = success, 124 = timeout, 137 = signal-killed). */
    exit_code: int32;
    /** Captured stdout. */
    stdout: string;
    /** Captured stderr. */
    stderr: string;
    /** Wall-clock duration in ms. */
    duration_ms: int64;
    /** Emitted event ids keyed by stage. */
    events: RunEvents;
  }

  /** Emitted event ids. */
  model RunEvents {
    /** harness.started event id. */
    started: string;
  }

  // ── POST /run-direct ────────────────────────────────────────────────

  /** Request body for POST /run-direct. */
  model RunDirectRequest {
    /** Agent role (maps to tackle config_bundle). */
    role: string;
    /** Full prompt text (already assembled). */
    prompt: string;
    /** Model override (opencode-qualified id). */
    `model`?: string;
    /** Working directory override. */
    work_dir?: string;
    /** Agent name override. */
    agent?: string;
    /** Execution timeout in ms (default: 600000). */
    timeout_ms?: int32;
    /** Invocation channel (default: duality). */
    channel?: string;
  }

  /** Response body for POST /run-direct. */
  model RunDirectResponse {
    /** Job id (uuid). */
    @format("uuid")
    job_id: string;
    /** Agent role. */
    role: string;
    /** Process exit code (0 = success, 124 = timeout, 137 = signal-killed). */
    exit_code: int32;
    /** Captured stdout. */
    stdout: string;
    /** Captured stderr. */
    stderr: string;
    /** Wall-clock duration in ms. */
    duration_ms: int64;
    /** First 300 chars of the prompt. */
    prompt_preview: string;
    /** Effective harness id. */
    harness_id: string;
    /** Effective model, or null. */
    `model`: string | null;
    /** Emitted event ids keyed by stage. */
    events: RunEvents;
  }

  // ── POST /resolve-context ───────────────────────────────────────────

  /** Request body for POST /resolve-context. */
  model ResolveContextRequest {
    /** wind.tasks.id to resolve. */
    @format("uuid")
    wind_task_id: string;
  }

  /** Response body for POST /resolve-context. */
  model ResolveContextResponse {
    /** Resolved agent role. */
    role: string;
    /** Resolved task. */
    task: Record<unknown>;
    /** Resolved prompt length in chars. */
    prompt_length: int32;
    /** First 500 chars of the resolved prompt. */
    prompt_preview: string;
    /** Number of procedure cards referenced. */
    procedure_cards: int32;
    /** Resolved harness id. */
    harness_id: string;
    /** Resolved tool ACL. */
    tool_acl: Record<unknown>;
  }

  // ── GET /sessions ───────────────────────────────────────────────────

  /** An active harness session tracked by the runaway watchdog. */
  model ActiveSession {
    /** Job id. */
    @format("uuid")
    jobId: string;
    /** Agent role. */
    role: string;
    /** Model in use, or null. */
    `model`: string | null;
    /** Session start time. */
    startedAt: utcDateTime;
    /** Elapsed seconds since start. */
    elapsedSeconds: int32;
  }

  /** Response body for GET /sessions. */
  model SessionsResponse {
    /** Active sessions. */
    sessions: ActiveSession[];
    /** Number of active sessions. */
    count: int32;
  }

  // ── GET /health ─────────────────────────────────────────────────────

  /** Response body for GET /health. */
  model HealthResponse {
    /** Health status, normally "ok". */
    status: string;
    /** Listening port. */
    port: int32;
    /** Process uptime in seconds. */
    uptime: float64;
  }

  // ── Errors ──────────────────────────────────────────────────────────

  /** Error body returned for malformed requests or failures. */
  model HarnessErrorResponse {
    /** Job id when a job was started. */
    @format("uuid")
    job_id?: string;
    /** Machine-readable error code when available. */
    code?: string;
    /** Human-readable error message. */
    error: string;
    /** Wall-clock duration in ms when a job ran. */
    duration_ms?: int64;
  }

  // ── JH-01 Portable Versioned JVM Job & Evidence Contract ────────────

  /** Execution mode declared by a portable harness job request. */
  enum ExecutionMode {
    DIRECT_MODEL: "DIRECT_MODEL",
    SUPERVISED_CLI: "SUPERVISED_CLI",
    MEDIATED_AGENT: "MEDIATED_AGENT",
  }

  /** Distinguishes real model providers from synthetic test stubs. */
  enum ProviderClass {
    REAL_PROVIDER: "REAL_PROVIDER",
    SYNTHETIC_STUB: "SYNTHETIC_STUB",
  }

  /** Lifecycle state of a governed harness job. */
  enum HarnessJobState {
    ACCEPTED: "ACCEPTED",
    RUNNING: "RUNNING",
    COMPLETED: "COMPLETED",
    FAILED: "FAILED",
    CANCELLED: "CANCELLED",
    TIMED_OUT: "TIMED_OUT",
    DENIED: "DENIED",
    INDETERMINATE: "INDETERMINATE",
  }

  /** Bounded execution budget for a single harness job attempt. */
  model JobBudget {
    /** Requested wall-clock limit in ms (clamped to [1000, 7200000]). */
    maxDurationMs: int64;
    /** Maximum provider token allowance. */
    maxTokens: int32;
    /** Maximum cost ceiling in micro-USD. */
    maxCostMicros: int64;
    /** Scoped lease units required for admission. */
    maxLeaseUnits: int32;
  }

  /** Portable versioned job submission request (contractVersion = "jh.v1"). */
  model HarnessJobRequest {
    /** Contract version identifier (currently "jh.v1"). */
    contractVersion: string;
    /** Optional caller-stable job identifier. */
    jobId?: string;
    /** Caller-supplied idempotency key for safe reconciliation. */
    idempotencyKey: string;
    /** Issuing installation identity (must match local acting instance). */
    issuer: string;
    /** Requester principal / lease holder identity. */
    requester: string;
    /** Target role bound under local Tackle policy. */
    role: string;
    /** Authorization scope for role and lease verification. */
    scope: string;
    /** Scoped role lease identifier. */
    leaseId: string;
    /** Requested execution mode. */
    mode: ExecutionMode;
    /** Context reference (never raw secrets or caller URLs). */
    contextRef?: string;
    /** Canonical SHA-256 input digest ("sha256:<hex>"). */
    inputDigest: string;
    /** Optional expected result schema identifier. */
    expectedResultSchema?: string;
    /** Requested execution budget. */
    budget: JobBudget;
  }

  /** Authoritative job envelope returned on admission, status lookup, or reconciliation. */
  model HarnessJobEnvelope {
    /** Contract version identifier ("jh.v1"). */
    contractVersion: string;
    /** Durable job identifier. */
    jobId: string;
    /** Idempotency key bound to this job. */
    idempotencyKey: string;
    /** Issuing installation identity. */
    issuer: string;
    /** Local acting installation identity. */
    actingInstance: string;
    /** Resolved agent role. */
    role: string;
    /** Authorization scope. */
    scope: string;
    /** Scoped lease identifier. */
    leaseId: string;
    /** Execution mode. */
    mode: ExecutionMode;
    /** Current job lifecycle state. */
    state: HarnessJobState;
    /** Resolved model identifier, or null when denied before resolution. */
    resolvedModelId: string | null;
    /** Resolved provider identifier, or null when denied before resolution. */
    resolvedProviderId: string | null;
    /** Provider provenance class, or null when denied. */
    providerClass: ProviderClass | null;
    /** Local Tackle policy revision used at admission. */
    policyRevision: string | null;
    /** Canonical input digest bound to this job. */
    inputDigest: string;
    /** Effective clamped budget. */
    effectiveBudget: JobBudget;
    /** Job creation timestamp. */
    createdAt: utcDateTime;
    /** Last state transition timestamp. */
    updatedAt: utcDateTime;
    /** Enforced wall-clock deadline. */
    deadlineAt: utcDateTime;
    /** Number of execution attempts reserved (never exceeds 1 for idempotent replays). */
    attemptCount: int32;
    /** Terminal or denial reason, or null while active. */
    terminalReason: string | null;
    /** True when returned via idempotent reconciliation without spawning new work. */
    reconciled: boolean;
  }

  /** Immutable evidence receipt recorded for every admission, denial, interrupt, or outcome. */
  model HarnessEvidenceReceipt {
    /** Unique receipt identifier. */
    receiptId: string;
    /** Contract version identifier ("jh.v1"). */
    contractVersion: string;
    /** Associated job identifier. */
    jobId: string;
    /** Associated idempotency key. */
    idempotencyKey: string;
    /** Issuing installation identity. */
    issuer: string;
    /** Local acting installation identity. */
    actingInstance: string;
    /** Target role. */
    role: string;
    /** Authorization scope. */
    scope: string;
    /** Job state recorded by this receipt. */
    outcomeState: HarnessJobState;
    /** Machine-readable reason code (ADMITTED, ISSUER_MISMATCH, CAPACITY_DENIED, etc.). */
    reasonCode: string;
    /** Redacted human-readable explanation. */
    reasonDetail: string;
    /** Provider provenance class, or null if denied prior to binding. */
    providerClass: ProviderClass | null;
    /** Resolved model identifier, or null if denied. */
    resolvedModelId: string | null;
    /** Policy revision at decision time. */
    policyRevision: string | null;
    /** Canonical input digest. */
    inputDigest: string;
    /** Lease units debited by this event (0 for denials and reconciliations). */
    leaseUnitsDebited: int32;
    /** Elapsed wall-clock ms at receipt time. */
    elapsedMs: int64;
    /** Receipt timestamp. */
    recordedAt: utcDateTime;
  }

  /** Monotonically sequenced job lifecycle event for cursor replay. */
  model HarnessStreamEvent {
    /** Contract version identifier ("jh.v1"). */
    contractVersion: string;
    /** Associated job identifier. */
    jobId: string;
    /** Monotone sequence number (>= 1). */
    sequence: int64;
    /** Event type (JOB_ACCEPTED, JOB_RUNNING, JOB_INTERRUPTED, etc.). */
    eventType: string;
    /** Job state at event emission. */
    state: HarnessJobState;
    /** Redacted event detail. */
    detail: string;
    /** Event timestamp. */
    occurredAt: utcDateTime;
  }

  /** Response body for GET /jobs. */
  model JobListResponse {
    /** Contract version identifier ("jh.v1"). */
    contractVersion: string;
    /** Jobs owned by the local installation. */
    jobs: HarnessJobEnvelope[];
    /** Total job count. */
    count: int32;
  }

  /** Response body for GET /jobs/{jobId}/events. */
  model JobEventsResponse {
    /** Contract version identifier ("jh.v1"). */
    contractVersion: string;
    /** Associated job identifier. */
    jobId: string;
    /** Monotonically ordered events after the requested cursor. */
    events: HarnessStreamEvent[];
    /** Highest sequence number returned, or 0 if empty. */
    lastSequence: int64;
  }

  /** Request body for POST /jobs/{jobId}/interrupt. */
  model JobInterruptRequest {
    /** Optional reason for interrupting the job. */
    reason?: string;
  }

  /** HTTP 403 refusal when admission or local Tackle policy rejects a job. */
  model AdmissionDeniedResponse {
    /** Machine-readable refusal code (ADMISSION_DENIED, ISSUER_MISMATCH, etc.). */
    code: string;
    /** Redacted explanation of the refusal. */
    error: string;
    /** Immutable denial receipt recorded in the local ledger. */
    receipt?: HarnessEvidenceReceipt;
  }

  /** HTTP 429 refusal when local capacity or lease budget cannot be atomically reserved. */
  model CapacityDeniedResponse {
    /** Machine-readable refusal code ("CAPACITY_DENIED"). */
    code: string;
    /** Redacted explanation of the capacity refusal. */
    error: string;
    /** Immutable denial receipt recorded with zero lease debit. */
    receipt?: HarnessEvidenceReceipt;
  }
}
