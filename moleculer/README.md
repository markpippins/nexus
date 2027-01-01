# atomic-moleculer

Moleculer apps — the broker-tier reimplementation track for `nexus/typescript`
services ("one distro per machine": TypeSpec *or* Moleculer *or* JVM). A port
lives beside its incumbent and is cut over only behind a contract gate.

| App | Port | Counterpart | Parity gate | Status |
|---|---|---|---|---|
<!-- GENERATED: moleculer-port-registry BEGIN readme-twin-table -->
| `search/` | 4050 | broker search service (JVM `service-broker/search-service`) | `typespec/v1/moleculer/typescript/` (route-count only) | M1 slices 1 done; 2–4 open |
| `solscript/` | 4060 | — (facade over `@nexus/solscript`) | `typespec/v1/solscript/typescript/operations.tsp` | app built; no manifest row |
| `nexus-broker/` | 4080 | worker tier (`worker.pty` retired pty-srv) | `typespec/v1/nexus-broker/typescript/` (known drift) | partial cutovers |
| `mesh-registry/` | 4102 | — (new platform service; no incumbent) | `typespec/v1/mesh-registry/typescript/` + own `openapi.yaml` via `tools/api-docs/check_drift.py` | shadow-mode app implemented; writes disabled by default; no production cutover |
| `kernel/` | 4100 | `typescript/kernel-srv` (:8100) | **`typescript/kernel-srv/openapi.yaml`** via `tools/api-docs/check_drift.py` | port complete, canary-diffed 25/25, not cut over |
| `nebula/` | 4101 | `typescript/nebula-srv` (:3101) | **`typescript/nebula-srv/openapi.yaml`** via `tools/api-docs/check_drift.py` | port complete, dispatch-through-Express (verbatim 9.5k-line routes.ts under CommonJS, as the incumbent compiles); canary is churn-stable reads + proven-safe validation negatives only — the POST negatives reject BEFORE any DB work by the incumbent's own validation order; not cut over (migrate gate + lease sweep stay incumbent-owned) |
| `conduit/` | 4104 | `typescript/conduit-srv` (:3104) | **`typescript/conduit-srv/openapi.yaml`** via `tools/api-docs/check_drift.py` | port complete, dispatch-through-Express; canary is reads + validation negatives only because four routes mutate shared pipeline state; not cut over |
| `cascade/` | 4106 | `typescript/cascade-srv` (:3106) | **`typescript/cascade-srv/openapi.yaml`** via `tools/api-docs/check_drift.py` | port complete, canary-diffed 24/24, not cut over |
| `assembly/` | 4107 | `typescript/assembly-srv` (:3107) | **`typescript/assembly-srv/openapi.yaml`** via `tools/api-docs/check_drift.py` | port complete, dispatch-through-Express (verbatim plain-JS ESM route stack under the peb-lineage CommonJS compile with a documented import.meta patch — dead migration code); canary is reads + validation negatives only — forums write negatives reject BEFORE any DB work by the incumbent's own validation order; not cut over |
| `knowledge/` | 4109 | `typescript/knowledge-srv` (:3109) | **`typescript/knowledge-srv/openapi.yaml`** via `tools/api-docs/check_drift.py` | port complete, canary-diffed 28/28, not cut over (no auth gate on incumbent — CORS only; registry heartbeat deliberately not ported) |
| `execution/` | 4110 | `typescript/execution-srv` (:3110) | **`typescript/execution-srv/openapi.yaml`** via `tools/api-docs/check_drift.py` | port complete, dispatch-through-Express; incumbent is read-only so the canary exercises every endpoint live; not cut over (moleculer broker tier already carries a partial `worker.execution` subset on :4080 — this twin mirrors the FULL legacy REST surface) |
| `peb/` | 4111 | `typescript/peb-srv` (:3111) | **`typescript/peb-srv/openapi.yaml`** via `tools/api-docs/check_drift.py` | port complete (dispatch-through-Express, plain-JS verbatim routes under `allowJs`), canary-diffed reads + validation negatives, not cut over (Push Event Bus: ADR decisions, transactions, fleet health, events + SSE, entities, state, traces; **day-one rate limiter** — incumbent carries 23 rate alerts, see twin README) |
| `timeclock/` | 4112 | `python/timeclock` (:3600) | **`python/timeclock/openapi.yaml`** via `tools/api-docs/check_drift.py` | port complete, dispatch-through-Express (FastAPI-equivalent Express app behind timeclock.dispatch); day-one 300 req/min limiter; canary is reads + validation negatives only — writes mutate tackle.agent_timeclock; not cut over |
| `peb-kernel/` | 4113 | `python/peb-kernel` (:8098) | **`python/peb-kernel/openapi.yaml`** via `tools/api-docs/check_drift.py` | port complete, dispatch-through-Express (FastAPI-equivalent Express app behind kernel.dispatch); day-one 300 req/min limiter; canary is reads + boundary validation negatives only; not cut over |
| `voyager/` | 4114 | `typescript/voyager-srv` (:3114) | **`typescript/voyager-srv/openapi.yaml`** via `tools/api-docs/check_drift.py` | port complete, canary-diffed, not cut over |
| `substance/` | 4115 | `typescript/substance-srv` (:3115) | **`typescript/substance-srv/openapi.yaml`** via `tools/api-docs/check_drift.py` | port complete, dispatch-through-Express (verbatim TS route stack); canary is reads + validation negatives only — writes mutate nebula.segment_sets and invalidate Redis cache entries; not cut over (heartbeat + pg-notify listener stay incumbent-owned) |
| `aegis/` | 4116 | `typescript/aegis-srv` (:3116) | **`typescript/aegis-srv/openapi.yaml`** via `tools/api-docs/check_drift.py` | port complete (dispatch-through-Express), canary-diffed reads + validation negatives, not cut over (TLA+ state-machine registry: registries/revisions/validate/TLC model-check/wind compilations + 8 CRUD families; **day-one rate limiter + TLC timeout clamp** — incumbent has 1 resource-exhaustion alert, see twin README; also carries the incumbent spec-gap fix: model-check-results route now in the committed contract) |
| `role-memory/` | 4150 | `typescript/role-memory-srv` (:3500) | **`typescript/role-memory-srv/openapi.yaml`** via `tools/api-docs/check_drift.py` | port complete, canary-diffed 30/30, not cut over (shared Redis/PG parity — refresh converges the same cache; no auth gate on incumbent) |
| `semantics/` | 4160 | `typescript/semantics-srv` (:3160) | **`typescript/semantics-srv/openapi.yaml`** via `tools/api-docs/check_drift.py` | port complete, canary-diffed 12/12 + live-data envelopes, not cut over (table-driven CRUD via stored procs + T02 asset spine; no auth gate on incumbent — CORS only) |
| `draft/` | 4170 | `typescript/draft-srv` (:3170) | **`typescript/draft-srv/openapi.yaml`** via `tools/api-docs/check_drift.py` | port complete, canary-diffed 15/15, not cut over (drivers copied verbatim; X-Nexus-Internal gate replicated) |
| `wind/` | 4118 | `typescript/wind-srv` (:3300) | **`typescript/wind-srv/openapi.yaml`** via `tools/api-docs/check_drift.py` | port complete, dispatch-through-Express (verbatim plain-JS route stack under allowJs); canary is reads + validation negatives only — instance lifecycle and dispatch routes drive execution state; not cut over (rover scheduler / events processor / listeners stay incumbent-owned) |
| `shrapnel/` | 4119 | `typescript/shrapnel` (:3118) | **`typescript/shrapnel/openapi.yaml`** via `tools/api-docs/check_drift.py` | port complete, dispatch-through-Express (verbatim incumbent app behind one shrapnel.dispatch action); canary is reads + validation negatives only (writes mutate shrapnel.* EAV rows); not cut over |
| `resolution/` | 4171 | `typescript/resolution-srv` (:3171) | **`typescript/resolution-srv/openapi.yaml`** via `tools/api-docs/check_drift.py` | port complete, dispatch-through-Express (verbatim TS route stack incl. the incumbent's own global limiter); canary is reads + unknown-table/unknown-id negatives + POST-must-405 probes only; not cut over (env-gated heartbeat stays incumbent-owned) |
| `lilac/` | 4172 | `typescript/lilac-srv` (:3172) | **`typescript/lilac-srv/openapi.yaml`** via `tools/api-docs/check_drift.py` | port complete, dispatch-through-Express (verbatim Lilac route stack, repository and contract); canary is reads + validation negatives only — writes mutate canonical resolution.* rows; not cut over |
| `tackle/` | 4410 | `typescript/tackle-srv` (:3410) | **`typescript/tackle-srv/openapi.yaml`** via `tools/api-docs/check_drift.py` | port complete, canary-diffed 54/54, not cut over (dispatch-through-Express: verbatim incumbent app behind one `tackle.dispatch` action, 86 aliases; real writes stay incumbent-owned) |
| `harness/` | 4420 | `typescript/harness-srv` (:3420) | **`typescript/harness-srv/openapi.yaml`** via `tools/api-docs/check_drift.py` | port complete, dispatch-through-Express (verbatim app/db/model/admission/governance); canary is reads + validation negatives only — execute routes spawn agents and write receipts/events; not cut over (nexus-broker `worker.harness` relationship mirrors the execution/:4080 pattern) |
| `prompt-sync/` | 4501 | `typescript/tackle-prompt-sync-srv` (:3501) | **`typescript/tackle-prompt-sync-srv/openapi.yaml`** via `tools/api-docs/check_drift.py` | port complete, canary-diffed 44/44, not cut over (Prompt Registry PG→Redis sync — role-memory twin pattern, shared-cache convergence; no auth gate on incumbent) |
<!-- GENERATED: moleculer-port-registry END readme-twin-table -->

## Follow-up tooling and docs (wave 2 prep)

| Area | File | Purpose | Status |
|---|---|---|---|
| Shared write-cutover compare (follow-up 2) | `moleculer/tools/shadow_write.py`, `CUTOVER-WRITES.md` | Spec-driven A/B + shadow write comparison with cleanup, normalization, and fail-fast reports (follow-up 2). | Implemented (PR #1268) |
| CI twin matrix (follow-up 3) | `.github/workflows/broker-e2e.yml`, `bin/tests/test_moleculer_followup_guards.py` | `moleculer-twins` matrix runs all Jest twins, including `search` (follow-up 3). | Implemented (PR #1268; completed with `search` in PR #1282) |
| Shared canary harness (follow-up 4) | `moleculer/tools/canary_harness.py` | Discover twins from `ports.yaml`, run each app's canary script, write one JSON report (follow-up 4). | Implemented (PR #1268; regression fixes in PR #1271) |
| Shared dispatch helper (follow-up 5) | `moleculer/shared/dispatch.ts`, `moleculer/tools/sync_dispatch_express.py` | Canonical dispatch-through-Express source; `--check` guards byte-identical copies in every twin (follow-up 5). | Implemented (PR #1268) |
| Cutover preconditions (follow-up 6) | `moleculer/cutover-preconditions.yaml`, `CUTOVER-PRECONDITIONS.md` | Per-twin excluded-subsystem owners and standard cutover gates (follow-up 6). | Implemented (PR #1268) |
| Copied CodeQL backfill ledgers (follow-up 7) | `moleculer/codeql-backfill-ledger.yaml`, `tools/security/backfill-ledger.yaml`, `bin/tests/test_moleculer_followup_guards.py` | `substance` / `assembly` / `nebula` backfills marked `backfilled` with landed evidence; security ledger updated (follow-up 7). | Implemented (PR #1268) |
| Next-wave assessment (follow-up 8) | `NEXT-WAVE.md` | Remaining unported services ranked by cutover value (follow-up 8). | Implemented (PR #1268) |
| Mesh/registry app (candidate) | `moleculer/mesh-registry/`, `typespec/v1/mesh-registry/`, `MESH-REGISTRY-CANDIDATE.md`, `MESH-REGISTRY-RECOMMENDATION.md` | Shadow-mode implementation of the mesh/registry candidate under architect ruling `42da3426-2d83-433d-a0ba-b8f598c3cd1f`: `mesh.probe`, owned `mesh.catalog.sync`, read-only `mesh.reconcile`, `mesh.status`, and owned heartbeat/deregister loops; own TypeSpec/OpenAPI contract; writes disabled by default; no production cutover. Candidate scope and decision review are resolved by this implementation. | Implemented (PR #1300; shadow mode only) |
| Benchmark (follow-up 9) | `moleculer/tools/benchmark_twin.py`, `benchmarks/2026-12-17-peb-kernel.md` | Twin vs incumbent latency/RSS comparison and the first measured baseline (follow-up 9). | Implemented (PR #1268) |
| Voyager storage profile (follow-up 9 baseline extension) | `moleculer/benchmarks/2027-01-01-voyager-storage-profile.md` | NATS/metrics/log storage profile sized from the prod-config Voyager twin measurement; companion to the follow-up 6 Voyager heartbeat exclusion. | Implemented |
| Incumbent retirement (follow-up 10) | `INCUMBENT-RETIREMENT.md` | Checklist to retire an incumbent after cutover (follow-up 10). | Checklist implemented (PR #1268); **retirement execution deferred** — architect ruling `42da3426-2d83-433d-a0ba-b8f598c3cd1f` Q8 (no production cutover authorized) |
| Synthetic canary monitor (follow-up 11) | `moleculer/tools/canary_monitor.py`, `CANARY-MONITOR.md`, `moleculer/tools/systemd/` | Scheduled parity sweep with JSONL history and systemd templates (follow-up 11). | Implemented (PR #1268) |

## Contract coverage

`tools/api-docs/check_drift.py` treats a moleculer app as a second
implementation of an existing contract when it appears in
`MOLECULER_MIRRORS` (key → incumbent service): the app carries no
`openapi.yaml` of its own, its gateway alias map is compared against the
incumbent's committed spec, and `--update` refuses to "fix" the port by
rewriting that spec. `voyager/` is the first app wired this way.

Two traps when porting another service — both cost debugging time and are easy
to repeat:

1. **Whitelist masks do not span dots.** moleculer-web matches `whitelist`
   entries as *paths*, so `["svc.*"]` allows `svc.health` but rejects
   `svc.grouped.action` — as a 404 `ServiceNotFoundError`, which looks like a
   missing action rather than a policy denial. Use `svc.**`.
2. **`TRANSPORTER=null` does not disable the transporter.** moleculer-runner
   parses that variable itself and passes the literal string `"null"`
   (`Invalid transporter type 'null'`). Use a config file: see
   `voyager/moleculer.config.standalone.js`.
3. **Dispatch-through-Express for wide Express incumbents.** When the
   incumbent is many Express routers with verbatim middleware semantics
   (query parsing, SSE, finalhandler HTML 404s), do not hand-shim handlers:
   host the incumbent's real `app` behind one action (`tackle.dispatch`)
   and point every alias at it — `ctx.meta.$req/$res` stashed in
   `onBeforeCall` gives the gateway the real req/res; local callers pass
   meta by reference. See `tackle/services/express-app.ts`.

## CodeQL alerts on twins: copied vs novel (Ruling 1/4)

Twin and incumbent are **one service for security purposes**: an alert on a
twin whose rule is also open at the incumbent is *copied* debt — it does not
block the port PR, but it must be recorded in
[`codeql-backfill-ledger.yaml`](codeql-backfill-ledger.yaml) keyed
`(service, rule_id, incumbent_path)` with an owner and a timebox. A *novel*
alert (rule not open at the incumbent) blocks the PR: fix in the twin and
backfill to the incumbent in the same change. The classification runs in CI
(`codeql-twin-classification.yml`, after the default-setup CodeQL analysis)
via `bin/classify_codeql_alerts.py` — silence is not classification. Copied
criticals block that service's cutover until Priority-1 entries are
backfilled.

## Commands

```bash
cd moleculer/<app>
npm install
npm test                  # jest (hermetic where the app allows it)
npm start                 # moleculer-runner, services/**/*.service.ts
python3 ../../tools/api-docs/check_drift.py   # from the repo root
```

No CI workflow currently runs a moleculer app's `npm test`; the apidocs drift
gate is what CI enforces for contract-bearing ports.

## Twin CodeQL policy (rulings 1/4/6)

Every CodeQL alert on a twin path (`moleculer/<app>/…`) is classified against
the incumbent named in `ports.yaml` by `tools/security/classify_twin_alerts.py`
(enforced on PRs by `.github/workflows/twin-security-gate.yml`):

- **copied** — the same rule is open on the incumbent subtree. Does not block,
  but requires a time-boxed entry in **`tools/security/backfill-ledger.yaml`**
  — the single source of truth for copied findings awaiting backfill, dedup
  keyed `(service, rule_id, incumbent_path)`. Hardening in a twin is normative:
  it must reach the incumbent (architect consolidated queue item 7). A copied
  classification without a ledger entry fails the gate.
- **novel** — no matching incumbent alert. Blocks the PR.
- **unclassified** — alert outside the registry-resolvable twin surface.
  Fails; silence is not classification.

The dated snapshot `tools/security/codeql-baseline.json` (regenerate with
`python3 tools/security/capture_baseline.py`) records main's open alerts as a
diff input. It is **not a suppression**: nothing is excluded and no threshold
is bumped; the incumbent alert backlog is stewarded as the accepted-risk entry
(DBA-owned, quarterly review — ruling 6 split).
