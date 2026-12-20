# moleculer/timeclock — twin of `python/timeclock`

First moleculer twin of a Python FastAPI incumbent: the Agent Timeclock
service (:3600 → canary **:4112**).

`python/timeclock` tracks agent sessions over `tackle.agent_timeclock`:
clock-in (superseding any active row for the same role/model/session identity),
clock-out (most recent active row, optionally narrowed by model/session_id),
heartbeat (`valid_until` + `recorded_on_dt` touch), active sessions, session
log, aggregate stats, and timeout cleanup.

## Pattern: FastAPI-equivalent dispatch-through-Express

The gateway's nine literal aliases funnel through one `timeclock.dispatch`
action into `services/app.ts`, an Express implementation of the FastAPI
surface. The contract of record is `typespec/v1/timeclock/python/operations.tsp`.
Envelopes reproduce the incumbent:

- validation failures: HTTP 422 `{"detail":[{type, loc, msg, input[, ctx]}]}`
  (Pydantic v2 `missing`, `string_type`, `dict_type`, `int_parsing`,
  `json_invalid`, `model_attributes_type`)
- `HTTPException`: 404 `{"detail": "No active session found for role=..."}`
- unknown route: 404 `{"detail":"Not Found"}`
- wrong method: 405 `{"detail":"Method Not Allowed"}` with `Allow`
- success envelopes: `{success, record, message}`, `{count, sessions}`,
  stats `{total_sessions, active_sessions, time_by_role, sessions_by_model}`

Timestamps are kept as raw PostgreSQL strings and rendered in Python
`datetime.isoformat()` shape (`+00:00`, microsecond precision). DSN
precedence mirrors `db.py`: `CONDUIT_PG_DSN` (URI or keyword style), then
`postgresql://pguser:pgpass@localhost:5432/nexus`. The twin never calls
`init_db`/`create_all` — schema lifecycle stays incumbent-owned.

## Files

| File | Purpose |
|---|---|
| `services/app.ts` | Express equivalent of the FastAPI app (routes + validation + envelopes) |
| `services/db.ts` | `pg` Pool boundary (DSN builder, raw timestamp parsers) |
| `services/time.ts` | Python isoformat / duration / row serialization helpers |
| `services/{api,timeclock}.service.ts`, `services/dispatch.ts`, `services/index.ts` | Twin infrastructure (fleet template) |
| `test/timeclock.test.ts` | Hermetic jest — `db.js` mocked at the module boundary |
| `tools/canary-diff.py`, `tools/canary-run.sh` | Read + validation-negative canary (20 cases) |

## Deliberate deviations (documented)

1. **Day-one rate limiter**: 300 req/min/IP global limiter (PR #575 fleet
   posture). The FastAPI incumbent has none; envelopes are unchanged below
   the 429 ceiling.
2. **Generated docs not served**: FastAPI auto-serves `/docs`, `/redoc` and
   `/openapi.json`; the twin serves only the nine contract routes.
3. **500 envelope**: unhandled errors return `{"detail":"Internal Server Error"}`
   rather than FastAPI's plain-text 500.
4. **JSON parse error detail text**: `ctx.error` carries the Node parser's
   message instead of CPython's `json` message; the 422 envelope shape is
   identical.
5. **CORS allowlist**: both twin and incumbent read comma-separated
   `TIMECLOCK_CORS_ORIGINS` (default `*`, preserving any-origin echo) and do
   not enable credentials, avoiding the permissive `origin: true` form
   flagged by `js/cors-permissive-configuration`.

## Canary posture: reads + validation negatives ONLY

No `tackle.agent_timeclock` rows are created, updated or deleted. Write routes
are probed only with malformed bodies or an unknown role, which reject before
any SQL write. `/stats` values are live and may move between the two fetches,
so its numeric values are normalized; keys, types and structure are compared
exactly.

## Run

```bash
npm install && npm run build && npm test          # hermetic suite
SERVICE_PORT=4112 bash tools/canary-run.sh        # live canary vs :3600
```

Standalone (no NATS): `moleculer.config.standalone.js` (twin root, fleet
convention — it is not compiled). Fleet mode: `moleculer.config.js` (NATS
transporter, `timeclock` namespace, nodeID `timeclock-twin-1`).
