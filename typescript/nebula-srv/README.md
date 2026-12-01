# nebula-srv

**Express API server for the Nexus Resource Management System (RMS).**
Serves as the primary REST API backend for the Nebula knowledge graph, pipeline orchestration, and system hierarchy management.

**Port:** `3101`
**Base URL:** `http://localhost:3101/api`
**Database:** PostgreSQL (schema: `nebula`, search_path: `nebula`)
**Cache:** Redis (block segmentation, inbox pointers, session state)
**Auth:** None (internal service)

---

## Quick Start

```bash
# Install dependencies
npm install

# Start in development mode (hot-reload)
npm run dev

# Build for production
npm run build

# Start production server
npm start
```

The server expects a PostgreSQL database at `localhost:5432` with user `pguser` and database `nexus`.
Configure via environment or modify `src/index.ts` for custom connection settings.

---

## Architecture

```
┌─────────────────────────────────────────────────┐
│                  nebula-srv                      │
│         Express.js REST API (port 3101)          │
├─────────────────────────────────────────────────┤
│                                                  │
│  GET/POST/PATCH/PUT/DELETE /api/*               │
│                                                  │
│  ┌─────────────────────────────────────────────┐ │
│  │  PostgreSQL (nebula schema)                  │ │
│  │  - systems, subsystems, features             │ │
│  │  - requirements, harvests, candidates        │ │
│  │  - plans, work sessions, agent records       │ │
│  │  - knowledge graph entities & edges          │ │
│  │  - open questions, agendas, specs, etc.       │ │
│  └─────────────────────────────────────────────┘ │
│                                                  │
│  ┌─────────────────────────────────────────────┐ │
│  │  Redis (block segmentation)                  │ │
│  │  - inbox pointers                            │ │
│  │  - conversation snapshots & segments         │ │
│  └─────────────────────────────────────────────┘ │
└──────────────────────────────────────────────────┘
```

### Data Flow

1. **Frontend** (nebula-ui / conduit-ui) sends HTTP requests to `http://localhost:3101/api/*`
2. **nebula-srv** processes the request, queries PostgreSQL / Redis, and returns JSON
3. **Cross-references** connect entities across the knowledge graph (requirements → plans, harvests → candidates, etc.)
4. **Bitemporal history** is maintained for specs, info tabs, and audit files via `_history` tables with `recorded_on_dt` / `recorded_until_dt`

---

## API Overview

The full REST API is documented comprehensively in **[API-SPEC.md](./API-SPEC.md)** (53 sections, 2900+ lines).

| Section | Endpoint Group | Description |
|---------|---------------|-------------|
| 2 | `/health`, `/api/health` | Liveness + DB connectivity check |
| 3–5 | `/api/systems`, `/api/subsystems`, `/api/features` | System hierarchy CRUD with nested nesting |
| 6–9 | `/api/requirements` | Requirement CRUD, dependencies, kanban moves, compilation |
| 10 | `/api/systems/:id/folders` | Organizational system folders |
| 11 | `/api/sessions` | Work session lifecycle |
| 12 | `/api/features/move`, `/api/subsystems/move`, `/api/systems/demote/:id` | Complex transactional re-parenting |
| 13 | `/api/workspaces` | Workspace directory registration |
| 14 | `/api/docs` | Disk-read documentation files |
| 15–16 | `/api/plans`, `/api/*/implementation-plans` | Implementation plan lifecycle |
| 17 | `/api/audit` | Audit file sync & regeneration |
| 18 | `/api/preferences` | User preference key-value store |
| 19–20 | `/api/harvests`, `/api/harvest-candidates` | Harvest pipeline CRUD + promotion |
| 21–22 | `/api/specifications`, `/api/agendas` | Bitemporal specs & deliberation agendas |
| 23–24 | `/api/assessments`, `/api/observations` | Assessment & observation records |
| 25 | `/api/roles` | Governance role definitions |
| 26 | `/api/open-questions` | Open question management with answers & participants |
| 27 | `/api/search` | Cross-entity full-text search & semantic vector search |
| 28 | `/api/counts` | Aggregate row counts across 13 tables |
| 29 | Block Segmentation | Conversation snapshot & block management (internal) |
| 30 | `/api/cross-references` | Entity cross-reference CRUD |
| 31 | `/api/evidence-links` | Evidence-to-knowledge-entity links |
| 32 | `/api/agent-records` | Durable agent audit entries |
| 34 | `/api/op-registry` | Operation registry (intent → opcode sequences) |
| 35–36 | `/api/knowledge/entities`, `/api/knowledge/edges` | Knowledge graph nodes & edges |
| 37 | `/api/projections` | DB→filesystem markdown projections |
| 38 | `/api/conduit/deleted-plans` | Soft-deleted conduit plans |
| 39 | `/api/execution/requests`, `/api/execution/leases`, `/api/execution/attempts`, `/api/execution/receipts`, `/api/execution/state` | Execution lifecycle management |
| 40 | `/api/execution/receipts` | Execution receipt CRUD |
| 41 | `/api/architect-specs` | Architect specification audit trail |
| 42 | `/api/artifact-provenance` | Artifact provenance tracing |
| 43 | `/api/systems/:id/info` | System info tabs (bitemporal) |
| 44 | `/api/inbox-pointer/:role` | Per-role inbox pointer (Redis-backed) |
| 45 | `/api/cpf` | Compilation Readiness Framework |
| 46 | `/api/import`, `/api/seed` | Data import & seeding utilities |
| 47 | `/api/refresh-stats` | Materialized view refresh |
| 48 | `/api/harvest-candidates/:id/spawn-plan`, `/api/harvest-candidates/discover` | Spawn conduit plans from candidates & auto-discovery |
| 49 | `/api/agendas/:id/finalize` | Finalize deliberation agendas |
| 50 | `/api/specifications/:id/link-requirements` | Link requirements to specifications |
| 51 | `/api/agent-records/search` | Advanced agent record search |
| 52 | `/api/op-registry/fork`, `/api/op-registry/:id/deprecate`, `/api/op-registry/:id/supersede` | OP Registry fork, deprecation & supersession |
| 53 | `/api/execution/leases/*`, `/api/execution/attempts`, `/api/execution/state` | Lease acquire/renew/release, attempts, state summary |

---

## Key Features

### System Hierarchy
Systems → Subsystems → Features provides a nested organizational tree. Each entity supports full CRUD with cascade deletes. Subsystems auto-assign colors from a 12-color palette.

### Requirements Pipeline
Full lifecycle: creation → kanban moves (with optimistic concurrency) → status transitions → auto-compilation to WorkRequest IR → conduit plan creation. Status normalization maps common variants (e.g., `"in progress"` → `"InProgress"`).

### Knowledge Graph
Entities indexed in `knowledge.graph_entities` with typed edges in `knowledge.graph_edges`. Supports vector similarity search, cross-references, and evidence links.

### Harvest Pipeline
Conversation transcripts → harvest records → candidate extraction → intent promotion → plan generation. Candidates can be promoted directly to conduit plans with cross-reference links.

### Execution Framework
Work requests with state machine lifecycle (DRAFT → COMPILED → ADMITTED → READY → LEASED → EXECUTING → COMPLETED/FAILED). Lease-based mutual exclusion, attempt tracking, and receipt chaining.

### Bitemporal History
Specifications, system info tabs, and audit files maintain full version history via `recorded_on_dt` / `recorded_until_dt` columns, enabling point-in-time reconstruction.

### Pagination Convention
All list endpoints use a consistent pagination pattern:
- `page` — 1-indexed (default 1)
- `pageSize` — items per page (default 100, max 100)
- Response: `{ "items": [...], "total": N, "page": P, "pageSize": S }`

---

## Environment

The server uses hardcoded defaults in `src/index.ts`. To customize, either modify the source or set the `PORT` environment variable:

| Variable | Default | Description |
|----------|---------|-------------|
| `PORT` | `3101` | Server listen port |
| PG host | `localhost` | PostgreSQL host |
| PG port | `5432` | PostgreSQL port |
| PG user | `pguser` | Database user |
| PG password | `pgpass` | Database password |
| PG database | `nexus` | Database name |
| PG search_path | `nebula` | Default schema |

---

## Migrations

Schema changes ship as numbered SQL files in `migrations/` (`NNN-description.sql`)
and are applied by the startup runner in `src/migrate.ts`. Do not apply them by
hand with `psql`; the runner owns ordering, the ledger, and the target gate.

1. Author `migrations/NNN-description.sql`, numbered after the highest applied
   version. Keep it safe on a populated database.
2. Record the file's sha256 in `migrations/attestations.json`. The runner
   content-binds pending migrations to that manifest (Decision 23) and refuses
   bytes it has not seen.
3. Apply through the runner: start (or boot once with) nebula-srv against the
   target database and `NEBULA_MIGRATE_TARGET=<host>:<port>:<database>` matching
   that database exactly. The log shows `applying vNNN` then `vNNN applied`, and
   `nebula.schema_version` is stamped with the version and content hash.
4. Verify the ledger row and the object the migration changed before treating
   the apply as done.
5. **Upgrade every writer that shares the migrated database in the same
   window — mandatory when the migration drops or renames an object.** A
   process keeps the code it loaded at start, including references to objects
   the migration removed. Before resuming traffic, restart (or pause) each
   service pointed at the same database and confirm `/health`: nebula-srv (the
   runner), `nexus-control-edge` (Adonis, :8082), `moleculer/nebula` (:4101,
   canary; it does not run migrations itself), and conduit-mcp when its SQL
   layer changed. Migration 073 dropped `uq_artifact_provenance_pair`; builds
   before #1097 still name it in `ON CONFLICT ON CONSTRAINT`, so a stale twin
   fails its provenance POST against the migrated schema. Migration 074 drops
   `blueprints_history_plan_number_key`; conduit-mcp must ship the
   `ON CONFLICT DO NOTHING` + refresh-active form no later than the apply. Get
   operator confirmation before resuming traffic.

   **Applied state (2026-11-30):** ledger 74. Migration 074 was applied by the
   branch runner at 12:39Z from
   `nexus-worktrees/blueprints-append-only`; the old
   `blueprints_history_plan_number_key` is gone and
   `uq_blueprints_plan_number_active` is present. As of 2026-12-01 the writer
   behind :3100 is **not** the 074-safe one: `conduit-mcp.service` is a user
   unit that is `active (running)` — `MainPID` 1800638, started 2026-11-30
   15:32:15 EST — with
   `WorkingDirectory=/home/codex/dev/nexus/typescript/conduit-mcp`, the main
   checkout, whose `src/db.ts` is byte-identical to `origin/main` and still
   upserts with `ON CONFLICT (plan_number) DO UPDATE` (line 3310). That
   inference has no matching unique constraint on this schema and fails with
   42P10 — confirmed against the live database with `EXPLAIN`, which needs no
   write — so every `upsertPlan` call through that process fails. Restarting
   the unit does not change that on its own: `WorkingDirectory` is what selects
   the code, so repoint the unit at a checkout carrying the fixed writer, or
   move the main checkout onto the merged commit, before restarting it. The
   create path was proved on the branch checkout from zero rows: no live MCP
   tool accepts a new plan number (`create_plan` throws;
   `update_plan`/`report_plan_metadata` require an existing row;
   `bootstrap_unclaimed_plans` only issues receipts), so `upsertPlan` in
   `typescript/conduit-mcp/src/db.ts` — the module behind those tools — was
   called twice for a previously absent `ZZ074CREATE`: call 1 inserted one
   active row, call 2 refreshed that same row (total 1, active 1, second
   title/goal applied). The probe was deleted (55 plans). `nebula-srv` and the
   Adonis control edge were
   already on post-#1097 code; `moleculer/nebula` is not running. Helium's
   `cand-control-edge` container (2026-11-16 build) still names 073's dropped
   `uq_artifact_provenance_pair` in its provenance POST, so that endpoint was
   already broken by 073; it has no `blueprints_history` writes and is not a 074
   risk. Repeat the restart set above for any future constraint-dropping
   migration.

   **Vanadium replicated (2026-11-30):** the same runner applied 074 to
   `192.168.1.129:5432:nexus` (dry run listed only 074; ledger 74 at 14:39Z).
   The old `blueprints_history_plan_number_key` is gone and
   `uq_blueprints_plan_number_active` matches main's definition; plans stayed
   55/55. Append-only was proved on `ZZ074APPEND`: create, expire it
   (`valid_until = now()`), then call `upsertPlan` twice. The first call opened
   a new interval (new id, `valid_from` after the closed `valid_until`); the
   second refreshed that new interval. The closed row kept its id, title, and
   `valid_until`. Probe deleted; vanadium back to 55/55. Vanadium runs no
   conduit or nebula writer container, so no process restart was needed there.

---

## Project Structure

```
nebula-srv/
├── src/
│   ├── index.ts                           # Express server entry point
│   ├── routes.ts                          # All REST API route handlers (~7300 lines)
│   ├── block-segmentation.service.ts      # Conversation snapshot/block management
│   ├── crossref-taxonomy.ts               # Cross-reference type enumeration
│   ├── evidence-link-types.ts             # Evidence link type enumeration
│   └── services/
│       └── block-segmentation-redis.service.ts  # Redis-backed block segmentation + inbox pointers
├── migrations/                            # Database migration files
├── tests/                                 # Test files (e2e)
├── API-SPEC.md                            # Full REST API specification (42 sections)
├── package.json
└── tsconfig.json
```

---

## Related Services

| Service | Port | Description |
|---------|------|-------------|
| **nebula-srv** | `3101` | This service — REST API for Nebula RMS |
| **nebula-mcp** | `3102` | MCP server for agent tool access to Nebula |
| **conduit-mcp** | `3100` | MCP server for conduit pipeline operations |
| **conduit** (Python) | `3103` | WRP Kernel Runtime FastAPI |
| **tackle-mcp** | `3400` | Role memory + procedure registry |
| **assembly-srv** | `3107` | Assembly forum REST API |
| **nebula-ui** | — | Angular frontend for Nebula |


---

## REST API & OpenAPI

- Endpoint inventory: [`API.md`](./API.md) (generated from source route registrations)
- OpenAPI 3.0 spec: [`openapi.yaml`](./openapi.yaml) (generated from source route registrations)

Regenerate after route changes:

```bash
cd nexus
python3 tools/api-docs/extract_routes.py --out /tmp/api_inventory.json
python3 tools/api-docs/gen_openapi.py --inventory /tmp/api_inventory.json
```
