/**
 * mesh-registry — TypeSpec Operations
 *
 * Own contract for the non-canary infrastructure app moleculer/mesh-registry.
 * Every op maps 1:1 to a moleculer-web alias in services/api.service.ts.
 */
import "@typespec/http";
import "./models.tsp";

using Http;

namespace org.nexus.meshregistry {

  @route("/api/health")
  @get
  @doc("Status: implemented. Liveness probe.")
  op health(): HealthResponse;

  @route("/api/status")
  @get
  @doc("Status: implemented. Mesh registry snapshot.")
  op status(): StatusResponse;

  @route("/api/probe")
  @post
  @doc("Status: implemented. Probe the declared service inventory (read-only).")
  op probe(@body body?: ProbeRequest): ProbeResponse;

  @route("/api/catalog/sync")
  @post
  @doc("""
    Status: implemented. Register owned identities through Registry HTTP APIs.
    Shadow mode (writes disabled) by default.
  """)
  op catalogSync(): SyncResponse;

  @route("/api/reconcile")
  @post
  @doc("Status: implemented. Read-only three-way reconciliation report.")
  op reconcile(): ReconcileReport;

  @route("/api/heartbeat")
  @post
  @doc("Status: implemented. Send one heartbeat for an owned identity (fail-soft).")
  op heartbeatSend(@body body: IdentityRequest): IdentityResult;

  @route("/api/deregister")
  @post
  @doc("Status: implemented. Gracefully deregister an owned identity (fail-soft).")
  op deregister(@body body: IdentityRequest): IdentityResult;
}
