# Moleculer — Port Map (mirror of the ratified convergence artifact)

> **Status: RATIFIED** — mirror side of the architect-owned port map (Ruling 4,
> decision `8ae4761b`; operator endorsement 2026-09-22). The canonical table
> lives in `jvm/ARCHITECTURE.md` (Port Allocation); this file is the moleculer
> distribution's view of the same ownership map. The registry
> (terrain-mcp / terrain :8084) is the authoritative "what runs where" surface.
>
> **Moleculer tier alignment (Rule 5):** moleculer services register on the
> NATS mesh (`:4222`) in their own namespace and expose REST via moleculer-web
> on their deployment port. They do NOT claim JVM-band ports (8080-8099), the
> shared service-registry 8085, or any TS-owned surface.

## Moleculer-deployed services (REST via moleculer-web)

| Port | Service | Namespace | Legacy counterpart | Registry status |
|------|---------|-----------|--------------------|-----------------|
<!-- GENERATED: moleculer-port-registry BEGIN portmap-table -->
| 4050 | `api` gateway + `google-search` (`simpleSearch`, `health`) | `search` | `broker-gateway :8081` op-dispatch (`googlePublicSearch`); search-service embedded, no HTTP surface of its own | ONLINE — live per M1 (slice 1 parity proven 2026-09-11) |
| 4060 | `solscript` facade (resolution-domain evaluation API) | `solscript` | JVM `@nexus/solscript` (no direct legacy HTTP twin) | OFFLINE (systemd `moleculer-solscript.service`; built, not running) |
| 4080 | `nexus-broker` worker tier (`worker.harness`, `worker.pty`, `worker.execution`, `keychain-snapshot`) | `broker` | `harness-srv :3420`, `execution-srv :3110`, `pty-srv :3121` (**retired M3** → `worker.pty-transport` WS `:3130`) | ONLINE — partial cutovers |
| 4102 | `mesh-registry` (`mesh.*` broker actions + `api` gateway) | `mesh-registry` | — (no incumbent; replaces bin-only mesh/registry scripts capability-by-capability) | SHADOW — implemented under architect ruling 42da3426, writes off by default, **not cut over** |
| 4100 | `kernel` (canary twin of `typescript/kernel-srv`) | `kernel` | `typescript/kernel-srv :8100` (resolution kernel: transitions, receipts, pg_notify SSE; contract pinned to incumbent `openapi.yaml`) | CANARY — merged (PR #463), canary-diffed byte-identical, **not cut over / not deployed** |
| 4101 | `nebula` (canary twin of `typescript/nebula-srv`) | `nebula` | `typescript/nebula-srv :3101` (the agent-record backbone: agent_records, harvests, plans, agendas, systems, attestations, role-leases; Redis inbox-pointer + block-segmentation cache tier; segment-set evidence reads proxied READ-ONLY to substance (SUBSTANCE_BASE_URL — point at the substance twin :4115 for the full canary chain or at incumbent :3115); contract pinned to incumbent `openapi.yaml` (231 endpoints / 182 paths), Paged envelopes pass through verbatim; twin ships a day-one global rate limiter (incumbent carries only the narrow attestations limiter) and deliberately excludes runMigrations (the twin NEVER mutates the schema — fail-closed migrate gate stays incumbent-owned) and the 10-min sweepRoleLeases self-call (state mutation; incumbent enforces lease expiry regardless of which process serves reads)) | CANARY — submitted with this row (PR for the port), dispatch-through-Express, churn-stable reads + proven-safe validation negatives canary ONLY, **not cut over / not deployed** |
| 4104 | `conduit` (canary twin of `typescript/conduit-srv`) | `conduit` | `typescript/conduit-srv :3104` (WorkRequest pipeline REST: workflows, ticket detection/lineage, tokens, config, SSE session logs, governance replay/events, vision requests/receipts, projection drift; contract pinned to incumbent `openapi.yaml`) | CANARY — submitted with this row (PR for the port), dispatch-through-Express with reads/validation-negative canary only, **not cut over / not deployed** |
| 4106 | `cascade` (canary twin of `typescript/cascade-srv`) | `cascade` | `typescript/cascade-srv :3106` (pipeline telemetry + lineage; contract pinned to incumbent `openapi.yaml`; first ported write path — PATCH subscriber toggle gated for cutover) | CANARY — merged (PR #457), canary-diffed byte-identical, **not cut over / not deployed** |
| 4107 | `assembly` (canary twin of `typescript/assembly-srv`) | `assembly` | `typescript/assembly-srv :3107` (the deliberation/social layer over nebula domain objects: forums, threads, comments, feed, work-requests, plans, agendas, decisions, users, counts/search/refresh-stats; nebula-domain reads proxied to nebula-srv (NEBULA_SRV_BASE_URL :3101 — the nebula twin :4101 serves the same contract for the full canary chain) and segment-set evidence proxied READ-ONLY to substance (SUBSTANCE_BASE_URL :3115 — the substance twin :4115 likewise; substance owns nebula.segment_sets AND its Redis read-through cache); contract pinned to incumbent `openapi.yaml` (88 endpoints / 73 paths); the custom zlib gzip middleware and AppError envelopes pass through verbatim; twin ships a day-one global rate limiter (incumbent carries none) and deliberately excludes runMigration (the twin NEVER mutates the schema) and startHeartbeat (registry :8085, serviceId 110)) | CANARY — submitted with this row (PR for the port), dispatch-through-Express, reads + validation negatives canary ONLY, **not cut over / not deployed** |
| 4109 | `knowledge` (canary twin of `typescript/knowledge-srv`) | `knowledge` | `typescript/knowledge-srv :3109` (knowledge graph REST; sole caller knowledge-mcp REST proxy; no auth gate on incumbent — CORS only; contract pinned to incumbent `openapi.yaml`) | CANARY — PR #480, canary-diffed byte-identical, **not cut over / not deployed** |
| 4110 | `execution` (canary twin of `typescript/execution-srv`) | `execution` | `typescript/execution-srv :3110` (Execution Observability: read-only REST over the `execution` schema — paginated request/lease/attempt/receipt catalogs, lifecycle state, lease integrity, cross-table integrity scan, fleet views, witnessed-run projections + diagnostics, pipeline-origin lineage; no auth gate on incumbent; contract pinned to incumbent `openapi.yaml`. Note: the moleculer broker tier (:4080 `worker.execution`) already mirrors a SUBSET for the UI — this twin mirrors the FULL legacy REST surface) | CANARY — submitted with this row (PR for the port), dispatch-through-Express, full-surface read-only canary, **not cut over / not deployed** |
| 4111 | `peb` (canary twin of `typescript/peb-srv`) | `peb` | `typescript/peb-srv :3111` (Push Event Bus: ADR decision lifecycle + supersede chains, transaction ledger/lineage, fleet health circuit-breakers/entropy/violations, governance events + replayable SSE stream, entity capability projections, state versions/diff, trace trees; caller peb-ui; no auth gate on incumbent — CORS only; contract pinned to incumbent `openapi.yaml`; twin ships a day-one rate limiter — incumbent carries 23 open rate-limiting alerts, remediation tracked separately) | CANARY — submitted with this row (PR for the port), canary-diffed reads + validation negatives (write routes 400-before-DB only), **not cut over / not deployed** |
| 4112 | `timeclock` (canary twin of `python/timeclock`) | `timeclock` | `python/timeclock :3600` (Agent timeclock FastAPI surface: clock-in/clock-out/heartbeat, active sessions, session log, stats, timeout cleanup; table tackle.agent_timeclock; FastAPI envelopes (422 validation, {detail} 404) reproduced; contract pinned via python/timeclock/openapi.yaml (typespec/v1/timeclock/python, 9 routes)) | CANARY — submitted with this row (PR for the port), FastAPI-parity Express gateway, reads + validation negatives canary ONLY, **not cut over / not deployed**; re-banded to 4112 (4600 outside twin band) |
| 4113 | `peb-kernel` (canary twin of `python/peb-kernel`) | `peb-kernel` | `python/peb-kernel :8098` (PEB governance kernel FastAPI surface: transaction admission, actuator health, Merkle state hash, capability register/list; Python engine (validation, admission routing, audit lifecycle, hashing, in-memory + PostgreSQL stores) reimplemented in TypeScript; FastAPI envelopes reproduced; contract pinned via python/peb-kernel/openapi.yaml (typespec/v1/peb-kernel/python, 5 routes)) | CANARY — submitted with this row (PR for the port), FastAPI-parity Express gateway, reads + validation negatives canary ONLY, **not cut over / not deployed**; re-banded to 4113 (9098 outside twin band) |
| 4114 | `voyager` (canary twin of `typescript/voyager-srv`) | `voyager` | `typescript/voyager-srv :3114` (read-only filesystem/entity voyager; contract pinned to incumbent `openapi.yaml`) | CANARY — merged (PR #453), canary-diffed byte-identical, **not cut over / not deployed** |
| 4115 | `substance` (canary twin of `typescript/substance-srv`) | `substance` | `typescript/substance-srv :3115` (segment-set resolution over nebula.segment_sets (TS port of the Python FastAPI service): CRUD, members add/remove, domain links (candidates | requirements), from-segments strict-atomic transcript ingest, Redis-cached resolve with TTL-bound staleness; contract pinned to incumbent `openapi.yaml`; FastAPI-shaped envelopes ({detail}, 422 validation) pass through verbatim; twin ships a day-one global rate limiter (incumbent carries none) and deliberately excludes the registry heartbeat (:8085, id 117) and the segment_expired pg-notify cache invalidation listener — process subsystems, not HTTP contract; the Redis TTL remains the staleness safety net) | CANARY — submitted with this row (PR for the port), dispatch-through-Express, reads + validation negatives canary ONLY, **not cut over / not deployed** |
| 4116 | `aegis` (canary twin of `typescript/aegis-srv`) | `aegis` | `typescript/aegis-srv :3116` (TLA+ state-machine registry over `aegis.*`: registry CRUD + revisions, Phase-A validate, TLC model-check via bundled tla2tools.jar, wind compilation plans, and CRUD families for constants/variables/states/transitions/invariants/properties/temporal-properties/mappings/execution-log; no auth gate on incumbent — CORS only; contract pinned to incumbent `openapi.yaml`; twin ships a day-one rate limiter + TLC timeout clamp — incumbent has 1 open resource-exhaustion alert, remediation tracked separately) | CANARY — submitted with this row (PR for the port), canary-diffed reads + validation negatives (write routes reject before DB/spawn work), **not cut over / not deployed**; also carries the incumbent spec-gap fix (`GET /model-check-results` was served but absent from the committed contract) |
| 4150 | `role-memory` (canary twin of `typescript/role-memory-srv`) | `role-memory` | `typescript/role-memory-srv :3500` (Role Memory Procedure Registry: PG→Redis sync + cache reads; callers tackle-srv memory.ts, harness-srv, operator-svc, mesh-register; no auth gate on incumbent; contract pinned to incumbent `openapi.yaml`) | CANARY — submitted with this row (PR for the port), canary-diffed byte-identical, **not cut over / not deployed**; 4150 row submitted for Ruling 4 ratification |
| 4160 | `semantics` (canary twin of `typescript/semantics-srv`) | `semantics` | `typescript/semantics-srv :3160` (Semantics Topology Legend: REST over `semantics.*` — table-driven CRUD via stored procs, T02 asset identity spine, evidence filters, drift lifecycle; caller `semantics-ui`; no auth gate on incumbent — CORS only; contract pinned to incumbent `openapi.yaml`) | CANARY — merged (PR #509), canary-diffed byte-identical (12/12 read/negative + 6/6 live-data envelope routes), **not cut over / not deployed** |
| 4170 | `draft` (canary twin of `typescript/draft-srv`) | `draft` | `typescript/draft-srv :3170` (DB workbench API behind `data-explorer-ui`'s server-to-server proxy; fail-closed `X-Nexus-Internal` gate replicated; contract pinned to incumbent `openapi.yaml`) | CANARY — PR #479, canary-diffed byte-identical, **not cut over / not deployed** |
| 4118 | `wind` (canary twin of `typescript/wind-srv`) | `wind` | `typescript/wind-srv :3300` (scheduling/DAG orchestration: workflows, nodes + requirements resolver, edges, instances (advance/execute/pause/resume/run/stop), execution-requests + attempts + dispatch + receipts, events + event-types, tickets, offices, titles, v-roles, provider-contracts, tasks, outcomes, validate; contract pinned to incumbent `openapi.yaml`; twin ships a day-one global rate limiter (incumbent rate-limits only 3 write surfaces) and deliberately excludes the incumbent's background subsystems (rover scheduler, events processor, NATS/pg-notify listeners) so a canary cannot double-publish harvest.created or double-poll wind.events) | CANARY — submitted with this row (PR for the port), dispatch-through-Express, reads + validation negatives canary ONLY, **not cut over / not deployed**; re-banded 4300→4118 pre-merge (port collision with nebula-operations-ui on :4300, deviation in port_derivation) |
| 4119 | `shrapnel` (canary twin of `typescript/shrapnel`) | `shrapnel` | `typescript/shrapnel :3118` (shrapnel Relational Object Store / EAV system REST API: field types + fields, objects (values/conformance/classify), EAV encode, stereotypes revisions/chain/contract, and sheet views; rate limiters copied verbatim from incumbent; contract pinned via typescript/shrapnel/openapi.yaml (typespec/v1/shrapnel generated contract plus the incumbent's /health and /api/sheets surface)) | CANARY — submitted with this row (PR for the port), dispatch-through-Express, reads + validation negatives canary ONLY, **not cut over / not deployed**; re-banded 4118→4119 (wind occupies 4118) |
| 4171 | `resolution` (canary twin of `typescript/resolution-srv`) | `resolution` | `typescript/resolution-srv :3171` (READ-ONLY registry-driven surface over the canonical resolution.* schema: /api/meta, GET /api/{table} + GET /api/{table}/{id} for all 48 tables registered in src/tables.ts, uniform 405 read_only guard on every non-GET (per-table write exposure requires an authorization decision, To Do 6b3ca700); contract of record is the UNION of the compiled TypeSpec contract (typespec/v1/resolution-srv/generated/schema/openapi.yaml — sdk-drift-guarded) and the tables.ts enumeration, per Decision 32 Option 3; the twin generates one LITERAL alias per table (no :table param route — surface stays enumerable, no shadowing) and carries a verbatim tables.ts copy pinned by the registry-closure test; governance-canonical rows are never mutated — the canary write family is the 405 boundary itself (Decision 32 Ruling 3)) | CANARY — submitted with this row (PR for the port), dispatch-through-Express, reads + boundary negatives canary ONLY, **not cut over / not deployed** |
| 4172 | `lilac` (canary twin of `typescript/lilac-srv`) | `lilac` | `typescript/lilac-srv :3172` (typed Lilac Resolution persistence surface: health, /v1/meta, receipt issuance, ticket issuance/transition/fanout, ticket timeline, parity diagnostics; mutations require provenance; incumbent 600/min rate limiter kept verbatim; contract pinned to incumbent openapi.yaml (8 routes)) | CANARY — submitted with this row (PR for the port), dispatch-through-Express, reads + validation negatives canary ONLY, **not cut over / not deployed** |
| 4410 | `tackle` (canary twin of `typescript/tackle-srv`) | `tackle` | `typescript/tackle-srv :3410` (roundtable read/write backbone: AI config, roles, prompts, tasks, scheduler, memory registry, projections, sessions, logs, audit; dispatch-through-Express — verbatim incumbent app behind `tackle.dispatch`, 86 aliases; callers tackle-ui proxy chain + role-memory twin; real writes (sessions kill, projections render, config mutations) stay incumbent-owned; contract pinned to incumbent `openapi.yaml`) | CANARY — submitted with this row (PR for the port), canary-diffed byte-identical (54/54 read/negative + SSE header parity), **not cut over / not deployed** |
| 4420 | `harness` (canary twin of `typescript/harness-srv`) | `harness` | `typescript/harness-srv :3420` (Generic agent execution harness: POST /run + /run-direct spawn opencode/ollama with failover ladders + runaway watchdog, /resolve-context dry-run, async job registry with replayable SSE; 8 routes; contract pinned to incumbent `openapi.yaml`. Note: nexus-broker `worker.harness` on :4080 mirrors a subset — same pattern as execution/worker.execution) | CANARY — submitted with this row (PR for the port), dispatch-through-Express, reads + validation negatives canary ONLY (execute routes spawn agents/mutate state), **not cut over / not deployed** |
| 4501 | `prompt-sync` (canary twin of `typescript/tackle-prompt-sync-srv`) | `prompt-sync` | `typescript/tackle-prompt-sync-srv :3501` (Prompt Registry: PG→Redis sync — tackle.prompts/tackle.tasks → prompt:proc/idx, task:idx, prompt:meta; callers tackle-prompt-bridge, tackle-cli; no auth gate on incumbent; contract pinned to incumbent `openapi.yaml`) | CANARY — submitted with this row (PR for the port), canary-diffed byte-identical (44/44 incl. POST /refresh convergence), **not cut over / not deployed** |
<!-- GENERATED: moleculer-port-registry END portmap-table -->

## Shared infrastructure (NOT moleculer-owned — do not claim)

| Port | Owner | Why moleculer must not touch it |
|------|-------|--------------------------------|
| 8085 | service-registry (JVM) | shared infrastructure across distributions (Ruling 3) |
| 8081 | broker-gateway (JVM) | live until its moleculer twin reaches zero-traffic cutover; M1 owns "zero SEARCH traffic" not "zero broker traffic" |
| 8082 | nexus-control-edge (TS) | TS-owned |
| 8092 | thallium-search (JVM nexus-core lane on **thallium** `192.168.1.131:8092`, `/search/api`) | thallium hosts JVM nexus-core (Ruling 1); helium JVM retired |
| 8098 | peb-kernel (Python) | Python owns 8098; JVM peb-bootstrap defers to 8099 |

## NATS mesh

| Component | Address |
|-----------|---------|
| NATS broker | `nats://localhost:4222` (services default via `NATS_URL` env, `nats://localhost:4222`) |
| Namespaces | one per service family: `search`, `solscript`, `broker`, `voyager`, `cascade`, `kernel`, `draft`, `knowledge`, `role-memory`, `semantics`, `tackle`, `prompt-sync`, `execution`, `conduit`, `peb`, `harness`, `aegis` |

## Host posture on titanium (DBA gate, 2026-09-23)

Moleculer does **not run locally** on titanium — enforced, not assumed:

- The candidate-tier lane runs **containerized** (`cand-broker` on host
  `:14080`, NATS mesh on `:4222`) — outside the moleculer band.
- Both launch units (`moleculer-search.service`, `moleculer-solscript.service`)
  are **disabled-by-default**; there are no system-level moleculer units.
- The gate is executable: `bin/assert_moleculer_ports.sh` fails loudly if any
  mapped port above is bound, a moleculer runner is on the host (containerized
  runners are detected via `/proc/<pid>/cgroup` and permitted), or a unit is
  enabled. Wire it into canary runs and CI before anything that depends on
  "no local moleculer" being true.
- Exception path (documented, time-boxed): a locally-running canary app needs
  an operator-approved exception — point
  `NEXUS_MOLECULER_EXCEPTION_DOC` at a file containing
  `EXCEPTION-UNTIL: <ISO date>`; the gate passes with a loud notice inside
  the window and fails again the day after. Canary evidence produced under
  an exception must cite the window.

## Freeze discipline

- The M1 cutover manifest (`M1-SERVICE-MANIFEST.md`, frozen 2026-09-09) is the
  single inventory M1 gates cutover against; this port map records present
  ownership, not cutover authorization.
- Any port change ratified in `jvm/ARCHITECTURE.md` must be mirrored here and
  in the owning service's config + launch units in the same change; the
  terrain registry entry follows at the next registration heartbeat.
  - Canary/deployment ports (4100/4101/4104/4106/4107/4109/4110/4111/4112/4113/4114/4115/4116/4150/4160/4170/4118/4119/4171/4172/4410/4420/4501) are the exception to  one-live-authority: a canary twin may co-listen on its 41xx twin while its
  incumbent stays live, and must be removed from the map when cutover completes
  (dead routes die). <!-- GENERATED: moleculer-port-registry BEGIN ratification-ledger -->
- Canary rows in this table require architect ratification under Ruling 4
  (port map is architect-owned). Per-port status, from the registry
  (`moleculer/ports.yaml` — a port is declared once; this ledger is generated):
  - 4100 (kernel): 2026-09-23 — RATIFIED 2026-09-23 (architect decision on the port-band)
  - 4101 (nebula): PENDING — follows the pattern (+1000 translation band; submitted with the nebula port PR)
  - 4104 (conduit): PENDING — follows the 4114/4100/4106/4170 ratification pattern (conduit, submitted with the conduit port PR)
  - 4106 (cascade): 2026-09-23 — RATIFIED 2026-09-23 (architect decision on the port-band)
  - 4107 (assembly): PENDING — follows the pattern (+1000 translation band; submitted with the assembly port PR)
  - 4109 (knowledge): PENDING — follows the same pattern (PR #480), submitted for ratification in the same pass
  - 4110 (execution): PENDING — follows the pattern (+1000 band, submitted with the execution port PR)
  - 4111 (peb): 2026-09-30 — RATIFIED nunc pro tunc by architect Decision 25 (record 2e71530f, 2026-09-30) — governed canary twin; clause issued retroactively after the port arrived with merged PR #579 (operator merge 2026-09-26) ahead of the prose ratification pass. Cutover preconditions per Decision 25 §3: fresh tester attestation at the then-current head (outstanding for #579 — flagged for cutover time, not a current blocker; canary = no production exposure), canary re-diff at then-current main, Ruling 2 titanium-PG promotion gate. Cutover itself requires a separate future binding decision.
  - 4112 (timeclock): 2026-12-17 — RATIFIED 2026-12-17 by architect ruling record 1d96cac1-a2e9-4428-9a91-4ba3a06e9e08 (port 4112 approved, re-banded from 4600 into twin band)
  - 4113 (peb-kernel): 2026-12-17 — RATIFIED 2026-12-17 by architect ruling record 1d96cac1-a2e9-4428-9a91-4ba3a06e9e08 (port 4113 approved, re-banded from 9098 into twin band)
  - 4114 (voyager): 2026-09-22 — originally ratified exception (decision 8ae4761b / port-map ping 422bc879)
  - 4115 (substance): PENDING — follows the pattern (4115 fills the free slot in the ratified 41xx band between 4114 and 4116; submitted with the substance port PR)
  - 4116 (aegis): 2026-09-30 — RATIFIED nunc pro tunc by architect Decision 25 (record 2e71530f, 2026-09-30) — governed canary twin; clause issued retroactively after the port arrived with merged PR #581 (operator merge 2026-09-27) ahead of the prose ratification pass. Tester-attested at the exact head (b33f6e8a @ debf233d, 15/15 jest, 60/60 CI); the incumbent spec-gap fix (GET /model-check-results) is ratified as part of the row. Cutover preconditions per Decision 25 §3: fresh attestation at the then-current head, canary re-diff at then-current main, Ruling 2 titanium-PG promotion gate. Cutover itself requires a separate future binding decision.
  - 4150 (role-memory): PENDING — ratified with its merge (PR for the port)
  - 4160 (semantics): PENDING — ratified with its merge (PR for the port)
  - 4170 (draft): 2026-09-23 — RATIFIED 2026-09-23 (architect decision on the port-band)
  - 4118 (wind): PENDING — follows the reserved twin band (4100–4199); initial +1000 derivation (3300+1000=4300) deviated pre-merge — :4300 is occupied by nebula-operations-ui, deviation recorded in port_derivation; submitted with the wind port PR
  - 4119 (shrapnel): 2026-12-17 — RATIFIED 2026-12-17 by architect ruling record 1d96cac1-a2e9-4428-9a91-4ba3a06e9e08 (port 4119 approved; 4118 occupied by wind)
  - 4171 (resolution): PENDING — PENDING — ratified with this port PR per Decision 32 Ruling 5 (Ruling-4 clause convention; 4171 confirmed by Decision 32 Ruling 2)
  - 4172 (lilac): 2026-12-17 — RATIFIED 2026-12-17 by architect ruling record 1d96cac1-a2e9-4428-9a91-4ba3a06e9e08 (port 4172 approved, +1000 band)
  - 4410 (tackle): PENDING — extends the same scheme (+1000 band, submitted with the tackle PR)
  - 4420 (harness): PENDING — follows that pattern (harness, submitted with the harness port PR)
  - 4501 (prompt-sync): PENDING — extends the same scheme (+1000 band, submitted with the prompt-sync PR)
<!-- GENERATED: moleculer-port-registry END ratification-ledger -->
