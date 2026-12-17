# moleculer/lilac — twin of `typescript/lilac-srv`

Moleculer twin of the typed Lilac Resolution surface (:3172 → canary
**:4172**).

lilac-srv is the single typed, idempotent HTTP surface for Lilac Resolution
persistence over the canonical `resolution.*` tables: receipt issuance,
ticket lifecycle, ticket transitions, fanouts, ticket timeline, and parity
diagnostics — 8 registered routes. Every mutation must carry a provenance
envelope; it deliberately owns neither PEB admission nor Wind workflow
definitions, and is staged-inert (no live caller is repointed at it).

## Pattern: dispatch-through-Express

Same as the tackle/conduit/execution/harness/aegis/peb twins: the
incumbent's Express app is built verbatim in `services/express-app.ts` and
every gateway alias funnels through one `lilac.dispatch` action. There is
no per-route re-implementation — provenance-envelope refusals (422 typed
bodies), idempotent replay classification (`accepted` / `duplicate-equivalent`
/ `conflict`), error handling, and CORS/limiter ride along unchanged.

## Files

| File | Provenance |
|---|---|
| `services/{contract,repository,routes}.ts` | **Verbatim** from `typescript/lilac-srv/src/` (sole edit: `.js` import extensions) |
| `services/db.ts` | Verbatim + `pool` export for teardown (`.js` import extension) |
| `services/express-app.ts` | Incumbent `src/app.ts` (createApp) + default app bound to `poolDb()`; `.js` import extensions |
| `services/{api,lilac}.service.ts`, `services/dispatch.ts`, `services/index.ts` | Twin infrastructure (standard fleet template) |
| `test/lilac.test.ts`, `test/fake-db.ts` | Hermetic jest — `services/db.js` mocked with the incumbent's SQL-shape FakeDb |
| `tools/canary-diff.py`, `tools/canary-run.sh` | Canary parity harness (reads + validation negatives only) |

## Deliberate deviations

1. No `index.ts` listen/heartbeat/process handlers — the broker owns
   lifecycle; the HTTP surface is the parity target.
2. No schema preflight (`assertConnected` at startup) — the twin's pool
   connects lazily like the other twins.
3. The incumbent's rate limiter (600 req/min/IP) is kept verbatim in
   `createApp` — not added.

## Canary posture: reads + validation negatives ONLY

The four mutations write `resolution.*` rows. The canary exercises them
exclusively with bodies that fail required-field checks or supply an
incomplete/ambiguous provenance envelope — all refuse (422) before any SQL
runs. No `resolution.*` rows are created or mutated.

## Run

```bash
npm install && npm run build && npm test          # hermetic suite
SERVICE_PORT=4172 bash tools/canary-run.sh        # live canary vs :3172
python3 tools/api-docs/check_drift.py             # fleet drift gate
```

Standalone (no NATS): `moleculer.config.standalone.js` (twin root, fleet
convention — it is not compiled). Fleet mode: `moleculer.config.js` (NATS
transporter, `lilac` namespace, nodeID `lilac-twin-1`).
