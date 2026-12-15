# Python Services — Reverse-Engineering Inventory

Authoritative classification of `python/` for the TypeSpec reverse-engineering
effort. Each entry maps the source tree to its contract under
`typespec/v1/<service>/python/` and to the framework the reconciler uses.

## REST services (HTTP surface → full contract)

| Service | Source root | Framework | Surface |
|---|---|---|---|
| `conduit-kernel` | `python/conduit/app` | fastapi | WRP kernel REST API (sessions/breaker/receipts/admin/delta/replay/state), port 3103 |
| `fs-crawler` | `python/fs/fs-crawler` | fastapi | File-system crawler API (libraries, scan, files, rules, duplicates) |
| `fs-crawler-adapter` | `python/fs/fs-crawler-adapter` | fastapi | Broker execute adapter (`POST /api/broker/execute`) |
| `losm-host` | `python/vision/losm-host` | fastapi | LOSM host API (work-requests, branches, artifacts, receipts, kernel; absorbed the retired `vision-srv` `/api` surface), port 8006 |
| `timeclock` | `python/timeclock` | fastapi | Timeclock API (clock-in/out, heartbeat, active, log, stats), port 3600 |
| `substance` | `python/substance` | fastapi | Segment Sets + domain links API, port 3115 |
| `peb-kernel` | `python/peb-kernel` | fastapi | PEB admission API (`POST /api/v1/peb/transaction`), port 8080 |
| `address-tts` | `python/address/tts` | httpserver | TTS REST API (synthesize/speak/audio/health), port 8600 |
| `operator-svc` | `python/operator_svc` | httpserver | Operator host API (chat, chat/stream, sessions, proxy), port 3018 |

## MCP servers (tool catalog → full contract)

| Service | Source root | Framework | Tools |
|---|---|---|---|
| `tackle-mcp` | `python/tackle` | mcp | `planner-mcp` (FastMCP) — 10 candidate/evidence tools, port 3400 |

> **Retired (2026-12-02):** `rover` was listed here as `rover-mcp` serving 5
> transcript/extraction tools. That FastMCP server was deleted in `e64658f71`
> and `python/rover/` now holds library modules only (`agenda_matcher.py`,
> `embed_util.py`, `event_emitter.py`) — nothing in the tree defines the
> `rover_*` tool names, so there is no MCP surface to contract. `rover` is no
> longer in the reconciler manifest, and its orphaned contract directory
> (`typespec/v1/rover/`) was deleted with the client cleanup below.
>
> All 13 SSE clients that called the `rover_*` tools are gone:
> `bin/batch_process.py`, `bin/nlp_process_job.py`, the six
> `bin/batch_process_*.py` variants (`ccnf`, `irl_ir`, `losm`, `nlp_output`,
> `semantic_ir`, `system_evolution`), and the five readers `bin/scan_losm.py`,
> `bin/scan_chunks.py`, `bin/scan_all_chunks.py`, `bin/peek_chunks.py`,
> `bin/peek_all_chunks.py`. Each existed only to drive that server, and every
> one dialed `http://localhost:3102/sse` — nebula-mcp's port — so none could
> have reached a rover server even before the deletion. Nothing referenced
> them: no Makefile target, workflow, systemd unit, documented command, or
> dynamic dispatch.

## Shared model contracts (no HTTP surface)

| Service | Source root | Notes |
|---|---|---|
| `nats-envelope` | `python/nats_envelope` | `CanonicalEnvelope` + `Classification` — the shared event envelope for the NATS bus |

## NATS daemons / workers (no HTTP surface — contract = `nats-envelope`)

| Directory | Notes |
|---|---|
| `python/cascade` | Pure event bus loop: ingest → validate → sequence → persist → publish (NATS) |
| `python/voyager` | Filesystem acquisition layer (NATS publisher of observation/hint/span) |
| `python/voyager-adapter` | Voyager → Semantics adapter (NATS subscriber, `nexus.fs.v1.*`) |

## Libraries / batch jobs (no external contract)

| Directory | Notes |
|---|---|
| `python/ir` | Intermediate representation library (lease/state/event DAGs) |
| `python/nexus_core` | Core library (harness launcher, WRP compile/states/identity) |
| `python/meep` | Replay engine / spec compiler library |
| `python/nats_envelope` | Envelope library (contracted above) |
| `python/nebula-mcp-client` | MCP client library (client, not a server) |
| `python/heartbeat` | Service-registry heartbeat client (outbound only) |
| `python/auditor` | Claim-extractor batch job |
| `python/epistemologist` | Extractor batch job |
| `python/steward` | One-off graph migration script |
| `python/util` | Utility script (`strip_timestamps`) |
| `python/scripts` | Ad-hoc scripts |

## Contract status

- Full contracts (models + operations): the 9 REST services + 2 MCP servers
  above.
- **Retired:** `vision-srv` (`python/vision-srv`, port 8003) was folded into
  `losm-host` (`python/vision/losm-host`, port 8006, reconciles 30/30). Its
  source tree no longer exists, so it is out of the reconciler manifest;
  `typespec/v1/vision-srv/` is kept as the historical contract for that wire
  surface, and the live contract is `typespec/v1/losm-host/`.
- Model-only contract: `nats-envelope`.
- Libraries/batch jobs: accounted for in this inventory; no HTTP/MCP surface to
  contract. Their data models are captured opportunistically in the shared
  `nats-envelope` contract (for the NATS daemons) and remain internal otherwise.
