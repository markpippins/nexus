# Mesh / registry candidate — review and recommended decisions for the architect

> **Status:** Engineer review input, accepted in substance by binding architect
> ruling record `42da3426-2d83-433d-a0ba-b8f598c3cd1f` (2026-12-20) and
> implemented in [`mesh-registry/`](mesh-registry/README.md) (port `:4102`,
> shadow mode, writes disabled by default). No production cutover was performed.
> The scope is in [`MESH-REGISTRY-CANDIDATE.md`](MESH-REGISTRY-CANDIDATE.md); this
> document answers its nine open questions.

## Follow-up status (verified on main)

All post-wave-1 follow-ups 2–11 and the mesh/registry candidate are implemented and merged on `main`. The only explicitly deferred open item is retirement execution, which requires a separate cutover and architect retirement decision under ruling `42da3426-2d83-433d-a0ba-b8f598c3cd1f` Q8.

| Item | Deliverable | Status | Merged PR / merge commit | Accepted tester attestation |
|---|---|---|---|---|
| Follow-up 2 | Staged write-cutover compare (`shadow_write.py`, `CUTOVER-WRITES.md`) | Implemented | PR #1268 / `8c7f7e7cfd1edf884e5499b93411c81a3c20fcb3` | `210e87a6-aa18-43f6-8ea3-0b91134e9dd0` |
| Follow-up 3 | CI twin matrix covers all Jest twins including `search` | Implemented | PR #1282 / `969f5ff481f74e8d61c23e802813e13d1465c356` (initial matrix in PR #1268) | `61db4b81-4de9-4fe5-9615-57b01ecc9b1a` |
| Follow-up 4 | Shared canary harness (`canary_harness.py`) | Implemented | PR #1268 / `8c7f7e7cfd1edf884e5499b93411c81a3c20fcb3`; regression fixes in PR #1271 / `6b6bdd3642786746d53597d3b0cad62123350d33` | `210e87a6-aa18-43f6-8ea3-0b91134e9dd0`; `ebeed2fd-ba4c-47ba-9e23-d1a5c4599b35` |
| Follow-up 5 | Shared dispatch-through-Express helper (`shared/dispatch.ts`, `sync_dispatch_express.py`) | Implemented | PR #1268 / `8c7f7e7cfd1edf884e5499b93411c81a3c20fcb3` | `210e87a6-aa18-43f6-8ea3-0b91134e9dd0` |
| Follow-up 6 | Cutover preconditions (`cutover-preconditions.yaml`, `CUTOVER-PRECONDITIONS.md`) | Implemented | PR #1268 / `8c7f7e7cfd1edf884e5499b93411c81a3c20fcb3` | `210e87a6-aa18-43f6-8ea3-0b91134e9dd0` |
| Follow-up 7 | Copied CodeQL backfill ledgers (`codeql-backfill-ledger.yaml`, security backfill ledger) | Implemented | PR #1268 / `8c7f7e7cfd1edf884e5499b93411c81a3c20fcb3` | `210e87a6-aa18-43f6-8ea3-0b91134e9dd0` |
| Follow-up 8 | Next-wave port assessment (`NEXT-WAVE.md`) | Implemented | PR #1268 / `8c7f7e7cfd1edf884e5499b93411c81a3c20fcb3` | `210e87a6-aa18-43f6-8ea3-0b91134e9dd0` |
| Follow-up 9 | Twin benchmark tool and first baseline (`benchmark_twin.py`, peb-kernel benchmark) | Implemented | PR #1268 / `8c7f7e7cfd1edf884e5499b93411c81a3c20fcb3` | `210e87a6-aa18-43f6-8ea3-0b91134e9dd0` |
| Follow-up 10 | Incumbent retirement checklist (`INCUMBENT-RETIREMENT.md`) | Checklist implemented; **retirement execution deferred** under ruling `42da3426-2d83-433d-a0ba-b8f598c3cd1f` Q8 (requires cutover, rollback window, and separate retirement decision) | PR #1268 / `8c7f7e7cfd1edf884e5499b93411c81a3c20fcb3` | `210e87a6-aa18-43f6-8ea3-0b91134e9dd0` |
| Follow-up 11 | Synthetic canary monitor (`canary_monitor.py`, docs, systemd templates) | Implemented | PR #1268 / `8c7f7e7cfd1edf884e5499b93411c81a3c20fcb3` | `210e87a6-aa18-43f6-8ea3-0b91134e9dd0` |
| Mesh/registry candidate | Shadow-mode `moleculer/mesh-registry/` app on `:4102`, own TypeSpec/OpenAPI contract | Implemented; writes off by default; no production cutover | Scope PR #1281 / `596e72f6714dd54941e2c688abbb65eabe0e90d3`; review PR #1298 / `14a661e0eb70ebcac5bc73be1265734cbefe91a5`; implementation PR #1300 / `7aaa9957e7d2be9061044af19bfcbd76ce69ae20` | `330a2044-bd02-47bf-8f7c-558ea1cbc515`; `9270fc02-edf2-4412-bc77-a8f43282d0e2`; `9ebb3745-5dff-474c-b58e-f2ef071158bf` |

## Requested rulings at a glance

| # | Question | Recommended decision | Why |
|---|---|---|---|
| 1 | Port and row type | **Option (c): non-canary `infra` row**, own app `moleculer/mesh-registry/`, port `:4102` only after ruling, own TypeSpec contract | No incumbent HTTP service exists; canary row semantics and cutover gates do not apply. Folding it into `nexus-broker` couples registry liveness to the worker process. |
| 2 | Catalog authority | **Registry is the single writer for application services; Terrain remains the single writer for infrastructure fixtures, host/port topology, and dependency edges (until the Registry dependency write path exists). No dual writes.** Use Registry HTTP APIs, not SQL upserts for application catalog writes. | Two writers recreate the stale/contradictory status that `mesh-reconcile.py` exists to detect. |
| 3 | Heartbeat identity at cutover | **New twin identity** (`moleculer-<ports.yaml name>`, e.g. `moleculer-nebula`), linked to the incumbent asset by a `semantics.asset_relation` equivalent-of edge. Do not reuse the incumbent name or service ID. | Registry keys registration, heartbeat, and deregister by name. Reusing the incumbent name lets two processes heartbeat one row and lets either process archive it. |
| 4 | Inventory and probing | Declarative inventory: `ports.yaml` for moleculer entries plus one versioned data file for non-moleculer/MCP entries. Read Terrain/Registry/sysadmin data only for reconciliation. Keep systemd/docker `health_cmd` probes host-local and out of container scope. | Avoids a circular dependency on the catalog being monitored and avoids granting a container host-shell access. |
| 5 | Contract and verification | Yes to its own TypeSpec contract and row ratification; no incumbent port receipt or falsification count. Verify with drift-gate checks against its own contract plus a behavioural test matrix and tester attestation. | There is no incumbent contract to falsify. The useful evidence is that probe, sync, reconcile, heartbeat, and deregister behave correctly. |
| 6 | Cadence and failure | Keep 5-minute probes and daily reconcile as defaults; heartbeat every 20 s (below the 60 s Redis TTL). Decouple loops. On Registry/PG failure: fail soft, keep serving health, retry with backoff; fail fast only on bad startup config/contract. | A crash on a transient dependency outage would stop heartbeats for every identity the app owns. |
| 7 | Reconciliation output | Read-only report plus `mesh.reconcile.contradiction` event. Optional Assembly notification only on new/changed contradictions; `config/sysadmin-config.json` is read-only comparison input. | Avoids daily duplicate alerts and keeps config ownership outside this app. |
| 8 | Retirement path | Retire legacy timers/sidecars only after cutover, a clean rollback window, and an architect retirement decision, per twin and per `INCUMBENT-RETIREMENT.md`. | Current scripts remain the working fallback until the replacement is proven in production. |
| 9 | Interaction with existing tools | Keep `mesh-register.py` and `mesh-reconcile.py` unchanged during the transition; run the new app in shadow/read-only mode first. Add `mesh.status` catalog state to canary reports as information, not as a pass/fail gate before cutover. | Preserves today's operational safety net and avoids breaking existing canary reports. |

---

## 1. Port and row type (ruling needed)

**Recommendation: option (c), a non-canary infrastructure row for a dedicated
`moleculer/mesh-registry/` app.** Do not use a canary row. Do not put the
loops inside `nexus-broker`.

Why not option (a), a canary row:

- Every canary row is defined as a twin of a contract-bearing incumbent:
  `ports.yaml` requires `incumbent`, `incumbent_port`, and a committed
  `<incumbent>/openapi.yaml`; `test_port_registry.py` enforces those fields and
  requires the canary set to equal `check_drift.MOLECULER_MIRRORS`; and every
  canary row must have a `cutover-preconditions.yaml` entry. This capability
  has no incumbent HTTP service, no incumbent `openapi.yaml`, and no
  incumbent to canary-diff or cut over. Forcing it into the canary schema
  would create a fake twin that the existing guards and semantics cannot
  describe honestly.
- The `infra` section already exists for moleculer capabilities without a
  contract-bearing incumbent (`search`, `solscript`, `nexus-broker`). A new
  `mesh-registry` row there matches the actual shape: a new platform
  capability, not a replacement of an existing HTTP contract.

Why not option (b), inside `nexus-broker`:

- `nexus-broker` is the worker tier for process-spawning services and has its
  own contract (`typespec/v1/nexus-broker/`) and release lifecycle. Registry
  heartbeats and reconciliation are platform-liveness functions; a broker
  crash or restart must not stop them, and a mesh-registry bug must not stop
  workers.
- A dedicated app gets its own unit, namespace, health surface, and clear
  ownership when cutover moves `cutover-preconditions.yaml` heartbeat
  exclusions away from "engineer, cutover step".

**Port:** `:4102` is the lowest unused port in the current `ports.yaml` set
(the 23 canary rows and 3 infra rows do not claim it). It is a proposal for
Ruling 4, not an allocation here. Before ratification, confirm nothing else
listens on `:4102` on the deployment host (`ss -ltn`); if occupied, use the
next free slot and record the derivation in the row.

**Contract and drift gate:** create a small contract for the app's own HTTP
surface under `typespec/v1/mesh-registry/` (health, status, and the REST
aliases opened for probe/sync/reconcile/heartbeat/deregister). Point the
`infra` row's `readme_gate` at that contract and have `check_drift.py` compare
the app against its own contract. It is not a `MOLECULER_MIRRORS` entry: the
internal broker actions and events are bus-level, not incumbent wire parity,
and there is no incumbent spec to mirror.

**Fallback if the architect refuses a new port:** add the actions and loops to
`nexus-broker` and extend its TypeSpec contract. Record explicitly that
`nexus-broker` is then the liveness owner and accept its restart blast radius.
Do not add a portless app entry: `ports.yaml` consumers and the port gate
assume every moleculer app has a declared port.

## 2. Catalog authority (ruling needed)

**Recommendation: Registry is the single write authority for application
service catalog and liveness; Terrain is the single write authority for
infrastructure fixtures, physical topology/host/port, and dependency edges for
now. Use a sequenced cutover, not dual writes.**

Ground facts checked in the repository:

- `docs/decisions/terrain-vs-registry-boundary.md` places application services
  in `registry.*`, infrastructure fixtures and "where does this run?" in
  `terrain.*`, and lists migration steps 4–7 as pending. Cross-cutting rule 1
  says no service should be defined in two places.
- `bin/mesh-register.py` still upserts `terrain.runnable_services`,
  `terrain.mcp_servers`, and `terrain.service_dependencies`.
- Registry exposes `POST /api/v1/registry/register` (idempotent by name with a
  transaction-scoped advisory lock, returns `serviceId`), `POST
  /api/v1/registry/heartbeat/{name}` (updates `lastHeartbeat` and Redis status;
  60 s TTL, 90 s stale threshold), and `POST
  /api/v1/registry/deregister/{name}/graceful` (sets `status=ARCHIVED` and
  `active_flag=false`). V090 auto-links every new `registry.services` row to a
  canonical asset and an `owns` edge.
- Registry does **not** implement dependency writes yet:
  `ExternalServiceRegistrationService.storeDependencies` logs "Dependency
  storage not implemented in new entity structure", and
  `/api/v1/dependencies` is a read-only passthrough. Moving dependency edges to
  Registry before that gap closes would lose data.

Recommended behaviour:

- `mesh.catalog.sync` for application services calls Registry HTTP APIs:
  `register` for catalog metadata and `heartbeat`/`deregister` for liveness.
  It must not issue direct SQL upserts into `registry.*`. Direct SQL bypasses
  the registration lock, asset linking, and the status-cache update.
- It must not write application rows into `terrain.runnable_services` or
  `terrain.mcp_servers`, and must not write duplicate dependency edges while
  Terrain remains the dependency authority. True infrastructure fixtures
  (PostgreSQL, Redis, MongoDB, NATS, Ollama) stay Terrain-owned, written
  through the Terrain API or an approved Terrain owner, not through Registry.
- **No dual-write period.** While boundary migration steps 4–7 are pending,
  existing `mesh-register.py` stays the sole writer of the current Terrain
  rows. `mesh-registry` starts in read-only/shadow mode (probe, reconcile,
  compare, report). Write ownership transfers once, at a named point:
  either after boundary steps 4–7 land, or in the same milestone as steps 4–7
  (Terrain query delegation in step 6, then disable `nexus-mesh-register.timer`
  and remove its app-row writes). Until then, `mesh.catalog.sync` may be
  implemented and tested against a test registry, but it must be disabled in
  production by configuration.
- When the Registry dependency write path is implemented (or an architect
  rules a different owner), move dependency edges in one change and remove the
  Terrain write in the same change. Do not dual-write edges in the meantime.

If the architect prefers immediate replacement without waiting for steps 4–7,
the ruling should include the consumer migration in the same scope; otherwise
Terrain readers (`terrain-mcp`, the JVM Terrain service, `nexus-console`, and
the sysadmin outage detector) will read stale application rows.

## 3. Heartbeat identity at cutover (ruling needed)

**Recommendation: use a new twin identity, not the incumbent's name or ID.**

- Register the twin under a stable moleculer name derived from its `ports.yaml`
  row, with the existing `moleculer-` prefix convention used by
  `moleculer-search`: for example, `moleculer-nebula` for the `nebula` twin.
  The registration payload carries `metadata.incumbent`, twin port, contract
  source, and cutover state so the relationship is visible.
- Do not reuse the incumbent service name or numeric `serviceId`. Registry
  keys `register`, `heartbeat/{name}`, and `deregister/{name}/graceful` by
  name, and the name is unique. If twin and incumbent share a name, both
  processes heartbeat one row, either process can archive the shared row on
  shutdown, and the registry cannot show which tier is actually alive.
- Link the incumbent asset and twin asset with a
  `semantics.asset_relation` equivalent-of edge (the V076 identity mechanism),
  not a shared registry row or shared `serviceId`. Dashboards, sysadmin config,
  and `mesh-reconcile` resolve one logical service through that identity edge,
  preserving history across the tier swap. Reuse of the incumbent ID is not
  available anyway: registration assigns a new ID and V090 auto-creates a new
  canonical asset on insert.
- **Canary-only state:** a twin must not heartbeat at all. This matches the
  current `cutover-preconditions.yaml` exclusions. At cutover, the binding
  decision grants heartbeat ownership for the new twin name to
  `mesh-registry`; the cutover step starts that ownership, then stops the
  incumbent sidecar/unit (or stops it in the same orchestrated step), and the
  incumbent name is gracefully deregistered and becomes `ARCHIVED`.
- **Double-heartbeat prevention:** because names are distinct, two tiers cannot
  overwrite the same heartbeat row. One writer per name is still enforced:
  `mesh-registry` only registers/heartbeats identities in an explicit
  ownership list granted by the cutover decision, and services that already
  self-heartbeat (`moleculer-search` via `registry-client.service.ts`, or a
  twin process that owns its own heartbeat) are not also heartbeated by
  `mesh-registry`. Rollback reverses the ownership list and re-enables the
  incumbent sidecar; the incumbent name can be re-registered without touching
  the twin row.
- **Timing note:** a probe loop every 5 minutes cannot keep a registry row
  healthy (60 s TTL, 90 s stale threshold). The 20 s heartbeat loop is separate
  from probing; only the heartbeat loop is liveness evidence to Registry.
  `mesh-registry` should not present a probe success as a substitute for a
  heartbeat.

## 4–9. Remaining questions

### 4. Inventory source and probing

Recommendation: a declarative inventory, versioned in git, with two inputs:

- twin entries derived from `moleculer/ports.yaml` (name, port, incumbent,
  contract path);
- one data file for non-twin, MCP, and infrastructure entries (name, kind,
  health URL/path, source, `probe_scope`).

Terrain, Registry, and `config/sysadmin-config.json` are reconciliation
inputs, not the source of the probe inventory: the catalog being monitored
must not define its own monitor. Mark systemd/docker `health_cmd` entries
`probe_scope: host`. A containerized or remote `mesh-registry` skips them with
an explicit `unsupported_from_host` result; the host-local `mesh-register.py`
keeps probing them until those services move to HTTP or a host-side probe
agent is separately ruled in. Do not add remote shell execution to this
candidate.

### 5. Contract and verification

Own TypeSpec contract as in §1, but no incumbent port receipt or falsification
count: those belong to a twin being diffed against an incumbent contract.
Replace them with:

- contract drift gate green against the app's own contract;
- a behavioural test matrix: probe reachable/unreachable/timeout, inventory
  derivation, online/offline transition event exactly once, register
  idempotence, heartbeat success/retry/fail-soft, graceful deregister on stop
  and no deregister in canary-only, reconcile coverage/port/status/contradiction
  with fixtures, and authority guards (no Terrain app writes, Registry API
  only, no direct SQL);
- tester attestation at the PR head.

Do not invent a falsification count now; the port row records ratification,
and the test matrix records the actual proof.

### 6. Cadence and ordering

Keep 5-minute probes, 20 s heartbeats, and daily reconciliation as defaults,
plus on-demand actions. Probe transitions emit `mesh.service.online/offline`
and can trigger an immediate catalog sync; the heartbeat loop stays
independent. On Registry or PostgreSQL failure: fail soft, log and emit a
failure event/metric, retry with bounded backoff on the next tick, keep the
process and local health endpoint alive, and never report healthy status from
stale data. Fail fast only on invalid startup configuration or contract
mismatch. Do not buffer unbounded state on disk.

### 7. Reconciliation output

Read-only report plus `mesh.reconcile.contradiction` is sufficient as the
baseline. Add an optional Assembly notifier that posts only on new or changed
contradictions (with dedupe/state), not on every daily run.
`config/sysadmin-config.json` stays read-only comparison input; this app does
not edit it.

### 8. Retirement path

After a binding cutover decision, a clean rollback window, and an architect
retirement decision: stop and disable the incumbent sidecar/unit for that
identity, disable `nexus-mesh-register.timer` only when no consumer depends on
its Terrain app-row writes and Registry owns the writes, disable
`nexus-mesh-reconcile.timer` after `mesh.reconcile` has matched the expected
result for the agreed window, and retire `mesh-monitor.py` when transition
events cover its trigger role. Move scripts and units to `legacy/` per
`INCUMBENT-RETIREMENT.md`. Do none of this while the twin is canary-only.

### 9. Interaction with existing tools

Keep `mesh-register.py`, `mesh-monitor.py`, `mesh-reconcile.py`, and per-service
`heartbeat-sidecar.py` invocations working unchanged during the transition.
Run the new app in shadow/read-only mode and compare its output with the
existing scripts before transferring any write. After transfer, keep the old
scripts as the rollback reference until the retirement decision moves them to
`legacy/`. `canary_harness.py` / `canary_monitor.py` can consume `mesh.status`
and include catalog registration and heartbeat age in reports, but it must be
an informational section, not a pass/fail gate, until cutover makes the
catalog state a precondition.

## What the architect needs to rule first

1. **Row type:** approve a non-canary `infra` row for `moleculer/mesh-registry`
   on a dedicated port (proposed `:4102`, subject to host port check) with its
   own TypeSpec contract, or direct the work into `nexus-broker`.
2. **Catalog authority:** confirm Registry as sole writer for application
   services through HTTP APIs, Terrain as sole writer for infrastructure,
   host/port, and current dependency edges, with no dual writes and a sequenced
   transfer tied to boundary migration steps 4–7.
3. **Heartbeat identity:** confirm new `moleculer-<name>` identities linked by
   `semantics.asset_relation` equivalent edges, no incumbent name/ID reuse,
   heartbeat ownership granted only by cutover decision, and no canary
   heartbeats.
