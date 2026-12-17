# Next-wave port assessment (after wave 1)

> Follow-up 8 from the post-wave-1 list. This is an assessment, not a port or a
> port allocation. Any new port needs an architect port ruling and a
> `moleculer/ports.yaml` row first.

## Current coverage (2026-12-17, after PR #1263)

`moleculer/ports.yaml` lists 23 canary rows plus 3 non-canary rows (`search`,
`solscript`, `nexus-broker`). Every `typescript/*-srv` service is now named as
an incumbent except:

| Service | Status | Why not a wave-2 port |
|---|---|---|
| `typescript/pty-srv` | retired M3 | Superseded by `nexus-broker` `worker.pty-transport` WS `:3130`; source kept only as wire-compat reference. |
| `typescript/terrain-srv` | JVM `terrain :8084` is authoritative | Host/port topology is JVM-owned infrastructure; a twin would duplicate a tier that is not retiring. |

The remaining moleculer rows already have their own tracks: `search` (M1
slices 2–4 open), `nexus-broker` (M2/M3 partial cutovers), `solscript` (app
built, not running). Those are cutover tracks, not missing ports.

## Candidates for the next port wave

Ranked by cutover value (live caller + contract exists + manageable write
risk). Port numbers need an architect allocation from the 41xx band.

| Rank | Candidate | Runtime / surface | Contract | Why it is worth it | Main risk |
|---:|---|---|---|---|---|
| 1 | `python/vision/losm-host` | FastAPI, live on `:8006` (README lists it as a live Python daemon) | `typespec/v1/losm-host/python/` | Live Python HTTP/WS host with an existing contract; a moleculer twin removes a Python daemon from the host fleet (host-load goal) | WebSocket routes and artifact/session state; needs a canary that stays read-only until write cutover |
| 2 | `python/fs/fs-crawler` (+ adapter) | FastAPI crawler service | `typespec/v1/fs-crawler/python/` | Contracted Python HTTP surface; crawler workloads are bounded and mostly read/index | Filesystem side effects and adapters; walker behavior is not a plain REST contract |
| 3 | `typescript/ui-event-bus` | TypeScript event bus library/service | `typespec/v1/ui-event-bus/typescript/` | Small contracted surface; low port cost; useful as the first non-`*-srv` twin | SSE/long-lived connections need dispatch-through-Express care; caller inventory small |
| 4 | `typescript/image-server` | Legacy image server | none found under `typespec/v1/` | Asset serving could be consolidated on the host | No committed contract; would need contract capture first (porting without a contract breaks "porting as falsification") |
| 5 | `python/conduit` (kernel) | FastAPI Python service | `typespec/v1/conduit-kernel/` | Contract exists | Overlaps `conduit-srv` twin and pipeline kernel status; clarify authority before porting |

Explicitly **deferred**: MCP servers (`typescript/*-mcp`, filesystem servers,
search/vision MCP) belong to the separate MCP gateway campaign the operator
named. Do not fold them into a twin port wave.

## Recommendation

Take **`python/vision/losm-host`** as the first candidate in a wave 2 only if
the architect wants to keep porting; otherwise the higher-value work is now
cutover tooling and retirement, not more twins. Every core TypeScript REST
service already has a canary twin, and 23 twins are waiting for cutover
decisions (see `CUTOVER-PRECONDITIONS.md`). Porting more services without
retiring incumbents does not reduce host load.

## Before any wave-2 port starts

1. Architect allocates the port (41xx band) and ratifies the row.
2. Confirm the incumbent's live callers and contract path.
3. Pick a canary case set that stays read/negative-only until the write ladder
   (`CUTOVER-WRITES.md`) is satisfied.
4. Add the row to `moleculer/ports.yaml` and regenerate registry tables; add a
   `cutover-preconditions.yaml` entry in the same PR (the guard requires it).
