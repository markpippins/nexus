# moleculer/peb-kernel — twin of `python/peb-kernel`

First Python-incumbent moleculer twin: the PEB governance kernel
(python FastAPI :8098 -> canary **:4113**).

`python/peb-kernel` is the Python-native implementation of the Persistent
Engineering Brain governance kernel over the `peb.*` schema. It exposes five
routes pinned by `typespec/v1/peb-kernel/python/operations.tsp`:

| Method | Path | Purpose |
|---|---|---|
| POST | `/api/v1/peb/transaction` | Admission: validate/mutate/report-violation paths, idempotent replay, execution-claim admission, capability gate |
| GET | `/actuator/health` | Liveness + DB health (`catalog` in the postgres envelope) |
| GET | `/api/v1/peb/state/hash` | Deterministic sorted-leaf Merkle state hash + document hashes + latest decision hash + thought-context hash |
| POST | `/api/v1/peb/capabilities` | Grant a capability in the PEB registry |
| GET | `/api/v1/peb/capabilities` | List registered capabilities |

## Pattern: Express parity surface (no FastAPI auto-docs)

Unlike the TS twins, the incumbent is a FastAPI app, so there is no Express
router to copy verbatim. The twin instead re-implements the FastAPI boundary
in TypeScript with the same Starlette envelopes:

- compact `application/json` bodies (no charset), exact field order;
- FastAPI `dict_type` 422 detail for non-object JSON bodies and raw
  non-JSON bodies;
- 405 `{"detail":"Method Not Allowed"}` with the `Allow` header; 404
  `{"detail":"Not Found"}`; unhandled errors as plain-text 500;
- Python-style timestamps (`2026-08-23T13:11:53.089205+00:00`) preserved by
  reading PostgreSQL timestamptz as text (six-digit microseconds).

Deliberate deviations (documented, additive):

1. **Day-one rate limiter** — 300 req/min/IP, the PR #575 fleet posture. The
   Python incumbent carries none; envelopes below the ceiling are unchanged.
2. **5MB body cap** (413 `{"detail":"Request Entity Too Large"}`) — the Python
   kernel does not cap bodies; the cap bounds twin memory.
3. **No FastAPI auto-documentation routes** (`/docs`, `/redoc`,
   `/openapi.json`) — the contract surface is the five operations above.
4. **Malformed-JSON 422 detail `loc`** is approximated (`["body",0]`) rather
   than Pydantic's parser byte offset; status, type, msg, and ctx shape match.

## Files

| File | Provenance |
|---|---|
| `services/domain.ts` | Port of `domain.py` (enums, UUID/canonical JSON helpers, transaction/capability/violation/state/decision types, admission result envelope) |
| `services/hashing.ts` | Port of `hashing.py` (sorted-leaf Merkle root) |
| `services/store.ts` | Port of `store.py` (`InMemoryPebStore`, `PostgresPebStore`, `storeFromEnvironment`) |
| `services/engine.ts` | Port of `engine.py` (InvariantValidator, transaction/violation engines, PebGovernanceEngine) |
| `services/controller.ts` | Port of `AdmissionController` in `api.py` |
| `services/adapters.ts` | Port of `ResolutionExecutionClaimAdapter` in `adapters.py` |
| `services/keychains.ts`, `services/doctrine.ts` | Port of `keychains.py` / `doctrine.py` outbox provenance |
| `services/express-app.ts` | Twin FastAPI-parity Express surface |
| `services/api.service.ts`, `services/peb-kernel.service.ts`, `services/{dispatch,index}.ts` | Standard moundeles fleet infrastructure |
| `test/peb-kernel.test.ts` | Hermetic jest suite (in-memory store, no live DB) |
| `tools/canary-diff.py`, `tools/canary-run.sh` | Canary parity harness (19 cases: reads + boundary validation negatives) |

## Store modes

Mirrors Python `store_from_environment()`: `PEB_STORE=memory` selects the
in-memory store; default is `postgres` using `PEB_DATABASE_URL`
(default `postgresql://pguser:pgpass@localhost:5432/nexus`). The postgres store
writes the same `peb.transactions` / `peb.violations` / `peb.capabilities`
rows, links `kernel.sys_transition` events, and enqueues the
`resolution.keychain_event_outbox` row inside the admission transaction.

## Canary posture: reads + boundary negatives ONLY

The incumbent is the single-writer postgres kernel. The canary never sends an
accepted transaction or a capability registration. `POST
/api/v1/peb/transaction` and `POST /api/v1/peb/capabilities` are probed only
with malformed/absent-field bodies that reject at the boundary (400/422)
before any DB work. Reads (`/actuator/health`, state hash, capability list)
hit the same database and compare byte-identical.

## Run

```bash
npm install && npm run build && npm test          # hermetic suite
SERVICE_PORT=4113 bash tools/canary-run.sh        # live canary vs :8098
python3 tools/api-docs/check_drift.py             # fleet drift gate
```

Standalone (no NATS): `moleculer.config.standalone.js` (twin root, fleet
convention — it is not compiled). Fleet mode: `moleculer.config.js` (NATS
transporter, `peb-kernel` namespace, nodeID `peb-kernel-twin-1`).
