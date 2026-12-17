# moleculer/shrapnel — twin of `typescript/shrapnel`

Moleculer twin of the Shrapnel Relational Object Store / EAV REST API
(:3118 → canary **:4119**).

typescript/shrapnel serves the `shrapnel.*` schema: health counts, field-type
registry, field metadata, object encode/decode/list/delete, conformance and
classification, stereotypes (chain/contract/revisions), and the full sheet
surface (V166 phase 1; 503 `SHEETS-SCHEMA` while the draft migration is
pending) — with a global `/api` rate limiter and a stricter write limiter.

## Pattern: dispatch-through-Express

The incumbent's Express app is built verbatim in `services/express-app.ts`
and every gateway alias funnels through one `shrapnel.dispatch` action.
There is no per-route re-implementation: query parsing, `{error:{message}}`
envelopes, `ApiError` / PG-error mapping, the rate-limit headers, and the
JSON catch-all 404 ride along unchanged.

## Files

| File | Provenance |
|---|---|
| `services/routes/*.ts` (8), `services/lib/*.ts` (3), `services/{db,errors,error-handler}.ts` | **Verbatim** from `typescript/shrapnel/src/` (sole edit: `.js` → `.ts` rename) |
| `services/express-app.ts` | Incumbent `index.js` minus `listen`/heartbeat/process handlers; imports get `.js` extensions; keeps incumbent limiters verbatim |
| `services/{api,shrapnel}.service.ts`, `services/dispatch.ts`, `services/index.ts` | Twin infrastructure (standard fleet template) |
| `test/shrapnel.test.ts` | Hermetic jest — `db.js` mocked at the module boundary + live-gateway harness on an ephemeral port |
| `tools/canary-diff.py`, `tools/canary-run.sh` | Canary parity harness (26 cases) |

## Deliberate deviations

1. No `listen`, heartbeat (`heartbeat-client`), or process handlers — the
   broker owns lifecycle.
2. `SHRAPNEL_SRV_PORT` / `SERVICE_PORT` choose the port reported in the
   `/health` body; when unset the incumbent default (`3110`/twin `4119`) is
   used. The canary scrubs the `/health.port` field for this reason.
3. The `/api/sheets` routes are included in the gateway alias map because the
   incumbent serves them (currently 503 until V166 is applied).

## Canary posture: reads + validation negatives ONLY

Write routes are exercised only with malformed bodies/ids that reject before
any DB work (`POST /api/fields {}`, `POST /api/stereotypes/revisions {}`,
`DELETE /api/objects/abc`). No `shrapnel.*` rows are created or mutated.

## Run

```bash
npm install && npm run build && npm test          # hermetic suite
SERVICE_PORT=4119 bash tools/canary-run.sh        # live canary vs :3118
python3 tools/api-docs/check_drift.py             # fleet drift gate
```

Standalone (no NATS): `moleculer.config.standalone.js` (twin root, fleet
convention — it is not compiled). Fleet mode: `moleculer.config.js` (NATS
transporter, `shrapnel` namespace, nodeID `shrapnel-twin-1`).
