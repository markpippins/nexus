# Mesh / registry capability — moleculer-tier candidate scope

> **Status:** Implemented as the shadow-mode app [`mesh-registry/`](mesh-registry/README.md)
> (port `:4102`, infra row in `moleculer/ports.yaml`) under architect ruling
> record `42da3426-2d83-433d-a0ba-b8f598c3cd1f`, which accepted the review input
> in [`MESH-REGISTRY-RECOMMENDATION.md`](MESH-REGISTRY-RECOMMENDATION.md). The
> original scoping text is kept below as history; no production cutover was
> performed.

## Scope

Four capabilities today live only in `bin/` and are not represented in the
moleculer tier:

| Script | Trigger | What it does | Writes / state |
|---|---|---|---|
| `bin/mesh-register.py` | `config/systemd/nexus-mesh-register.timer` (every 5 min) | Probes 29 hardcoded candidates (`CANDIDATES`) over HTTP `/health` or a `health_cmd` (e.g. `systemctl --user is-active nebula-mcp.service`) and upserts status into the Terrain topology tables, plus 14 dependency edges. | `terrain.runnable_services`, `terrain.mcp_servers`, `terrain.service_dependencies`; requires `PGPASSWORD` and `psycopg2`/`psql`. |
| `bin/mesh-monitor.py` | Ad hoc (`--watch`, default 30 s; no systemd unit in `config/systemd`) | Probes the same candidates, diffs against `~/.mesh-monitor-state.json`, and invokes `mesh-register.py` when a candidate flips to ONLINE. | State file in the user home directory; subprocess call to `bin/mesh-register.py`. |
| `bin/mesh-reconcile.py` | `config/systemd/nexus-mesh-reconcile.timer` (daily 08:00, `--quiet --list`) | Read-only three-way compare of Terrain (`terrain.*`), Registry (`registry.services` + V076 `asset_relation` identity map), and `config/sysadmin-config.json`: coverage, port mismatches, status contradictions. | None (report only; exit 1 on contradiction). |
| `bin/heartbeat-sidecar.py` | Started alongside a systemd service (ExecStartPost) | POSTs `registry :8085 /api/v1/registry/heartbeat/{service_name}` every 20 s; on SIGTERM/SIGINT POSTs `/deregister/{service_name}/graceful`. | Log file under `logs/`; network calls to fixed `http://localhost:8085`. (`--service-id` is accepted but not used in the HTTP request.) |

All four are host-local: hardcoded `/home/codex/dev/nexus` paths, user-home
state, systemd user timers, and a local PostgreSQL password. Moleculer runs
containerized or on another host ("one distro per host"; titanium does not run
moleculer locally), so none of these travel with a twin.

## Gap at cutover

1. **Registry liveness has no twin-side owner.** `moleculer/cutover-preconditions.yaml`
   records "incumbent heartbeat / registry startHeartbeat / heartbeat-client"
   as an excluded background subsystem for conduit, assembly, knowledge,
   execution, peb, substance, shrapnel, resolution, lilac, tackle, and
   prompt-sync (owners: engineer, "cutover step"). Today the only moleculer
   code that talks to service-registry is
   `moleculer/search/services/registry-client.service.ts`, and it is
   hardcoded to register/heartbeat the single name `moleculer-search`.
   When an incumbent stops at cutover, its heartbeat sidecar stops with it.
   Nothing in the moleculer tier sends heartbeats or a graceful deregister for
   the replacement.
2. **The live catalog goes stale.** `mesh-register.py` probes an incumbent-side
   candidate list and keys rows by incumbent name/port. A twin on its 41xx
   port is not in that list. After cutover, the 5-minute timer keeps marking
   the stopped incumbent OFFLINE while the twin that now serves the traffic is
   invisible. `terrain-mcp`, the JVM Terrain service, nexus-console, and the
   sysadmin outage detector all read that data.
3. **Reconciliation loses its counterexample.** `mesh-reconcile.py` compares
   Terrain against Registry and `config/sysadmin-config.json`. With no
   twin-side registration or status update, the daily run reports the old
   incarnation's status and port, not the new one. Any contradiction it finds
   is about the retired process.
4. **No bring-up trigger in the moleculer tier.** `mesh-monitor.py` exists only
   as a local `--watch` script. A twin that starts (or a service that
   transitions OFFLINE→ONLINE) has no broker event or registration trigger.
5. **Identity handover is undefined.** Registry rows, Terrain rows, identity
   map (`asset_relation` equivalent edges / V076), and sysadmin config are all
   keyed to incumbent service names and IDs. A cutover needs one owner for
   mapping incumbent name/ID → twin name/port and keeping the three catalogs
   consistent during and after the swap.

## Proposed moleculer-tier candidate

**Name / namespace:** `mesh-registry` / `mesh` (working name).
**Proposed port:** `:4102` — the lowest free port in the reserved twin band
`4100–4199` (precedent: `4112`, `4113`, `4119` were all placed at the next
free slot). This is a proposal for an architect ruling, not an allocation.
Alternatives are listed under Open Questions.

**Shape:** a moleculer app under `moleculer/mesh-registry/`, modeled on the
existing twin layout, with internal scheduler loops started in `started()` and
stopped in `stopped()` (the pattern already used by the synthetic canary
monitor and the twin services). It does not claim `:8085`; service-registry
remains JVM-owned shared infrastructure (PORT-MAP "do not claim" table).

### Proposed actions (broker actions with REST aliases where useful)

| Action | Replaces | Behaviour |
|---|---|---|
| `mesh.probe` | `mesh-register.py --probe-only` | Probe the declared service inventory; per-service reachable/status/excerpt. No writes. |
| `mesh.catalog.sync` | `mesh-register.py` upsert pass | Upsert catalog rows from the latest probe result. Target tables depend on Open Question 2 (Terrain and/or Registry). |
| `mesh.reconcile` | `mesh-reconcile.py` | Read-only three-way compare (Terrain / Registry / sysadmin config); returns coverage, drift, contradictions. |
| `mesh.status` | `mesh-register.py --mesh` | Human/JSON mesh snapshot from the catalog tables. |
| `mesh.heartbeat.send` | `heartbeat-sidecar.py` periodic POST | Send one heartbeat for a named service to `:8085` (`POST /api/v1/registry/heartbeat/{name}`). Internal timer calls it every 20 s for each owned identity; also callable for a single check. |
| `mesh.deregister` | `heartbeat-sidecar.py` SIGTERM/SIGINT path | `POST /api/v1/registry/deregister/{name}/graceful` on service stop. |

### Proposed events

| Event | Emitted when | Replaces / consumers |
|---|---|---|
| `mesh.service.online` | A probed service transitions to reachable | `mesh-monitor.py` transition trigger; subscribers can trigger `mesh.catalog.sync`. |
| `mesh.service.offline` | A probed service transitions to unreachable | Same. |
| `mesh.catalog.synced` | Catalog upserts complete | Observability / audit; carries counts and any failed statements. |
| `mesh.reconcile.contradiction` | `mesh.reconcile` finds a port mismatch or status contradiction | Replaces the exit-1 signal of the daily timer; consumer can post to the Assembly change-log/issues or alert (Open Question 7). |

Lifecycle: `started()` registers/loads the candidate inventory and starts the
probe + heartbeat loops; `stopped()` sends graceful deregister for every owned
identity, replacing the sidecar's signal handlers. The candidate inventory
should be declarative, not a 29-entry hardcoded list: derive twin entries from
`moleculer/ports.yaml` and keep non-twin/MCP entries in one data file
(Open Question 4).

**Cutover wiring:** for each twin, the `excluded` heartbeat/registry items in
`moleculer/cutover-preconditions.yaml` would be reassigned from "engineer,
cutover step" to this app, and the cutover record would name the identity
(incumbent name or twin name) it heartbeats. The existing
`registry-client.service.ts` in `moleculer/search` can stay as-is or be folded
into this app later.

## Open questions

1. **Port and row type.** Every canary row today is a twin of a
   contract-bearing incumbent service, and this capability has no incumbent
   HTTP service (it is four host scripts). Should it (a) get a new canary-style
   row and port (`:4102` proposed) under an architect ruling, (b) ship as
   actions/timers inside existing `nexus-broker` (`:4080`) with no new port,
   or (c) use a non-canary infrastructure row like `search`/`solscript`? What
   contract (OpenAPI/TypeSpec) does the drift gate compare?
2. **Catalog authority.** `docs/decisions/terrain-vs-registry-boundary.md`
   says application services belong in `registry.*`, that
   `mesh-register.py` currently writes `terrain.runnable_services` and should
   target `registry.*` instead, and that migration steps 4–7 are still pending.
   Should the moleculer capability keep dual writes for now, write only
   `terrain.*` as today, or wait for the boundary migration? Should writes go
   through Terrain/Registry APIs (`POST /api/v1/registry/register`, terrain-mcp
   tools) or direct SQL upserts?
3. **Heartbeat identity at cutover.** Should the twin heartbeat under the
   incumbent's service name/ID (keeps registry rows, sysadmin config,
   dashboards, and 8085 fan-out stable; hides the tier swap) or under a new
   twin name (clean identity; splits history and needs catalog updates)? Who
   owns double-heartbeat prevention while a canary and its incumbent both run?
4. **Inventory source and probing.** Keep a ported candidate list, or derive it
   from `ports.yaml` + `terrain`/`registry` tables + `config/sysadmin-config.json`?
   How should stdio/systemd candidates (`health_cmd: systemctl --user is-active
   …`) be probed from a containerized or remote moleculer host — or are those
   kept host-local and out of scope?
5. **Contract and verification.** The bin scripts have no OpenAPI contract;
   they have probe unit tests only (`.github/workflows/mesh-pytest.yml`). Does
   this candidate need a new contract and port receipt with a falsification
   count, and what is its canary case set (probe, reconcile, heartbeat
   idempotence, graceful deregister)?
6. **Cadence and ordering.** Keep 5-minute registration and daily
   reconciliation as defaults, or make the loops event-driven? What happens
   when the registry API or PostgreSQL is unreachable — buffer, skip, or fail
   the service?
7. **Reconciliation output.** Is the read-only report plus
   `mesh.reconcile.contradiction` event enough, or should drift also post to
   the Assembly forum (as `pipeline-health-sweep.py` does)? Is
   `config/sysadmin-config.json` in scope at all?
8. **Retirement path.** After a twin owns registration and reconciliation,
   when are `nexus-mesh-register.timer`, `nexus-mesh-reconcile.timer`,
   `mesh-monitor.py`, and per-service `heartbeat-sidecar.py` invocations
   disabled and moved to `legacy/` per `INCUMBENT-RETIREMENT.md`?
9. **Interaction with existing tools.** Should `mesh-register.py` and
   `mesh-reconcile.py` keep working unchanged during the transition, and
   should `moleculer/tools/canary_harness.py` / `canary_monitor.py` consume the
   new app's status (so canary reports include catalog state)?

## Out of scope for this document

- No code, no `moleculer/ports.yaml` row, no `PORT-MAP.md` regeneration.
- No changes to timers, sidecars, systemd units, or `config/sysadmin-config.json`.
- No decision on the Terrain/Registry boundary migration.
