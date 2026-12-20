# mesh-registry — moleculer platform service

> Non-canary infrastructure app (port `:4102`) implementing the mesh/registry
> candidate. Binding architect ruling:
> `42da3426-2d83-433d-a0ba-b8f598c3cd1f` (accepts
> [`MESH-REGISTRY-RECOMMENDATION.md`](../MESH-REGISTRY-RECOMMENDATION.md) in
> substance). Scope: [`MESH-REGISTRY-CANDIDATE.md`](../MESH-REGISTRY-CANDIDATE.md).

## What it does

- **`mesh.probe`** — HTTP probes every inventory entry (`http` scope) with a
  timeout; emits `mesh.service.online` / `mesh.service.offline` exactly once
  per transition (first observation is baseline, no events). Host-scoped
  entries (`systemd` / `docker` / local CLI checks) return
  `unsupported_from_host` rather than pretending to check the host.
- **`mesh.catalog.sync`** — plans/registers application catalog entries. In
  the default **shadow** mode (`MESH_REGISTRY_WRITES` unset/false) it makes no
  writes and only reports the plan. In live mode it registers only
  `moleculer-mesh-registry` and identities listed in
  `MESH_REGISTRY_OWNED_IDENTITIES` through the Registry HTTP API
  (`/api/v1/registry/register`), idempotently by service name. It never writes
  Terrain app rows and never uses direct SQL.
- **`mesh.reconcile`** — read-only compare of the declarative inventory
  (`ports.yaml` canary twins + `inventory.json`) against Registry catalogs
  (`/api/v1/services`), Terrain catalogs (`/api/v1/runnable-services`,
  `/api/v1/mcp-servers`), and `config/sysadmin-config.json`. Reports coverage
  gaps, port mismatches, status contradictions, registry-only/terrain-only
  entries, and emits `mesh.reconcile.contradiction` when drift exists.
- **`mesh.heartbeat.send` / `mesh.deregister`** — act only when writes are
  enabled and the identity is owned (self identity allowed in live mode).
  Heartbeats retry once and fail soft; Registry failures emit
  `mesh.registry.error` and never crash the service.
- **Lifecycle** — `started()` loads the inventory and starts 5-minute probe,
  20-second heartbeat, and daily reconcile loops (`MESH_REGISTRY_SCHEDULERS=off`
  disables timers for tests). `stopped()` clears timers and sends graceful
  deregister only for owned identities when writes are enabled.

## HTTP surface (own contract)

Gateway `api` on `:4102` (`SERVICE_PORT` override), route prefix `/api`:

| Method | Path | Action |
|---|---|---|
| GET | `/api/health` | `api.health` |
| GET | `/api/status` | `mesh.status` |
| POST | `/api/probe` | `mesh.probe` |
| POST | `/api/catalog/sync` | `mesh.catalog.sync` |
| POST | `/api/reconcile` | `mesh.reconcile` |
| POST | `/api/heartbeat` | `mesh.heartbeat.send` (`{ "name": "..." }`) |
| POST | `/api/deregister` | `mesh.deregister` (`{ "name": "..." }`) |

Contract of record: `typespec/v1/mesh-registry/typescript/` and this app's
`openapi.yaml` (checked by `tools/api-docs/check_drift.py`). This is not a
mirror of any incumbent service.

## Configuration

| Env var | Default | Notes |
|---|---|---|
| `SERVICE_PORT` | `4102` | Gateway bind port |
| `MESH_REGISTRY_WRITES` | off | `true`/`1` enables Registry writes |
| `MESH_REGISTRY_OWNED_IDENTITIES` | empty | Comma/space list of registry names allowed to write |
| `SERVICE_REGISTRY_URL` | `http://localhost:8085` | Registry HTTP API |
| `TERRAIN_URL` | `http://localhost:8084` | Terrain read API |
| `MESH_REGISTRY_PORTS_YAML` | repo `moleculer/ports.yaml` | Twin inventory source |
| `MESH_REGISTRY_INVENTORY` | app `inventory.json` | Non-twin inventory source |
| `MESH_REGISTRY_SYSADMIN_CONFIG` | repo `config/sysadmin-config.json` | Read-only reconcile input |
| `MESH_REGISTRY_PROBE_INTERVAL_MS` | `300000` | 5 minutes |
| `MESH_REGISTRY_HEARTBEAT_INTERVAL_MS` | `20000` | 20 seconds |
| `MESH_REGISTRY_RECONCILE_INTERVAL_MS` | `86400000` | Daily |
| `MESH_REGISTRY_SCHEDULERS` | on | `off` disables loops for tests |
| `MESH_REGISTRY_TIMEOUT_MS` | `3000` | HTTP timeout |

## Authority guardrails

- Registry is the single writer for application catalog/liveness, through HTTP
  APIs only. Terrain remains the source for infrastructure/host/port and
  dependency edges.
- No dual writes: shadow mode is the default and `mesh.catalog.sync` is
  disabled for writes unless explicitly configured.
- Twin identity is `moleculer-<ports.yaml name>`; mesh-registry owns
  `moleculer-mesh-registry`. Ownership is an explicit list.
- No incumbent/canary cutover is implied or performed by this app.
- Host-local probes report `unsupported_from_host` from this process.

## Test

```
npm ci
npm test
npm run build
```
