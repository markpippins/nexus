/**
 * harness-srv — TypeSpec Operations
 *
 * Reverse-engineered from typescript/harness-srv/src/index.ts.
 * Generic execution harness: merges Tackle role context (prompt + tool ACL +
 * procedure cards) with Wind task context, then invokes an agent via the
 * configured harness (opencode CLI or ollama HTTP API).
 *
 * Convention (see typespec/v1/typescript-conventions.md):
 *   - one op per route
 *   - flat full-path `@route` decorators
 *   - Express `:param` mapped to TypeSpec `{param}`
 */
import "@typespec/http";
import "@typespec/rest";
import "./models.tsp";

using Http;
using Rest;

namespace org.nexus.harnesssrv {

  // ========================================================================
  // Execution
  // ========================================================================

  @route("/run")
  @post
  @doc("Resolve Wind task context and execute an agent via the configured harness. Optionally dry-run with resolve_only=true.")
  op run(@body body: RunRequest): RunResponse | HarnessErrorResponse;

  @route("/run-direct")
  @post
  @doc("Run an agent with a raw, pre-assembled prompt — no Wind task resolution. Used by interactive conversation turns (Duality/Plurality).")
  op runDirect(@body body: RunDirectRequest): RunDirectResponse | HarnessErrorResponse;

  @route("/resolve-context")
  @post
  @doc("Resolve Wind task context without executing (dry run for debugging).")
  op resolveContext(@body body: ResolveContextRequest): ResolveContextResponse | HarnessErrorResponse;

  // ========================================================================
  // Observability
  // ========================================================================

  @route("/sessions")
  @get
  @doc("List active harness sessions tracked by the runaway watchdog.")
  op sessions(): SessionsResponse;

  @route("/health")
  @get
  @doc("Health check; verifies PostgreSQL and Redis connectivity.")
  op health(): HealthResponse | HarnessErrorResponse;

  // ========================================================================
  // Portable Governed Jobs (JH-01..JH-03)
  // ========================================================================

  @route("/jobs")
  @post
  @doc("Submit a portable governed harness job (jh.v1). Returns 202 Accepted on admission, 200 OK on idempotent reconciliation, 403 ADMISSION_DENIED on policy/issuer refusal, or 429 CAPACITY_DENIED on atomic reservation denial.")
  op submitJob(@body body: HarnessJobRequest):
    | { @statusCode statusCode: 202; @body body: HarnessJobEnvelope; }
    | { @statusCode statusCode: 200; @body body: HarnessJobEnvelope; }
    | { @statusCode statusCode: 403; @body body: AdmissionDeniedResponse; }
    | { @statusCode statusCode: 429; @body body: CapacityDeniedResponse; }
    | HarnessErrorResponse;

  @route("/jobs")
  @get
  @doc("List governed harness jobs owned by the local installation.")
  op listJobs(): JobListResponse;

  @route("/jobs/{jobId}")
  @get
  @doc("Inspect the authoritative envelope of a governed harness job by durable job ID.")
  op getJob(@path jobId: string): HarnessJobEnvelope | HarnessErrorResponse;

  @route("/jobs/{jobId}/events")
  @get
  @doc("Replay monotonically sequenced lifecycle events for a job after an optional cursor.")
  op getJobEvents(
    @path jobId: string,
    @query afterSequence?: int64,
  ): JobEventsResponse | HarnessErrorResponse;

  @route("/jobs/{jobId}/interrupt")
  @post
  @doc("Interrupt an active governed harness job; terminal jobs remain immutable.")
  op interruptJob(
    @path jobId: string,
    @body body?: JobInterruptRequest,
  ): HarnessJobEnvelope | HarnessErrorResponse;
}
