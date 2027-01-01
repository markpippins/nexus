# Voyager twin storage profile — NATS and metrics (2027-01-01)

> Sizing baseline from the prod-config measurement in report
> `c08357c3-7dbe-4702-ab4e-d98f747299b4` / R2
> `d074fe61-0b9a-4636-919d-a024d8110867`. Measured on titanium with local
> services only. This is one short single-node run, not a production capacity
> claim.

## Setup

- Twin: `moleculer/voyager` on `:4114` with `moleculer.config.js` (prod
  config: NATS transporter via `NATS_URL=nats://127.0.0.1:14222`, metrics
  enabled, default reporter off).
- Database: `127.0.0.1:5432/nexus` (same local DB as the Voyager canary).
- Run: 2027-01-01T21:05:59Z to 21:07:20Z (~80.6 s).
- Idle window: 35.255 s. Request sample: 20 GET requests (10 health + 10
  scan-epochs) over 2.483 s.

## Measured figures

| Surface | Measurement |
|---|---|
| NATS total | 12 messages / 7,106 bytes, all `MOL-voyager.*` |
| NATS lifecycle | Startup `DISCOVER` 37 B + `INFO` 6,315 B (2 msgs / 6,352 B); shutdown `INFO` 350 B + `DISCONNECT` 37 B |
| NATS heartbeats | 8 messages / 367 bytes (45-46 B each, ~10.0 s cadence) |
| NATS idle rate | 3 `HEARTBEAT` / 138 B in 35.255 s = 3.9 B/s (~46 B per 10 s) |
| NATS per request | 0 messages; the 20-request sample added no NATS traffic beyond 1 scheduled heartbeat (46 B) |
| Metrics emitted | 0 events to NATS or storage: prod config sets `metrics.enabled: true` with no reporter |
| In-process metric updates | 1,816 notifications across 87 names for the run; idle 554 / 35.255 s = 15.7/s; request sample ~10 per HTTP request (~200 for 20) |
| Logs | Idle 0 lines / 0 bytes; request sample 100 lines / 11,687 B (5 lines, ~584 B per request); full run 153 lines / 16,495 B |

No `MOL-voyager.EVENT`, `REQUEST`, or `RESPONSE` traffic appeared. No
`$metrics.*` traffic or JetStream stream messages appeared. The twin publishes
only core NATS subjects and does not write to JetStream.

## Storage sizing

### NATS

Heartbeat traffic is fixed per running node:

- 46 B every 10 s = 8,640 messages/day = 397,440 B/day (~388 KiB/day,
  ~11.4 MiB per 30-day month) per node.
- The measured idle average (3.9 B/s) gives ~338 KB/day (~0.32 MiB/day) at
  the same cadence.
- Startup adds ~6.4 KB per restart; request traffic adds 0.
- JetStream storage growth from this service is 0. If a deployment later
  records these core NATS subjects, budget ~0.4 MB/day per node for
  heartbeats plus ~6.4 KB per restart.

### Metrics

- Current prod config keeps metrics in memory only. Storage growth is
  **0 bytes** and no metric events leave the process.
- In-memory update load is ~15.7 notifications/s idle plus ~10 per HTTP
  request. Any future reporter sink (event/Prometheus/etc.) needs its own
  measurement with the reporter enabled; this run does not size that sink.

### Logs

- Idle: 0 bytes.
- Request logs: ~584 B per request (5 lines).
- Projection for request rate R req/s: ~584 x R x 86,400 B/day, about
  50.5 MB/day per req/s (1 req/s ~50.5 MB/day; 10 req/s ~505 MB/day;
  100 req/s ~5.05 GB/day). This is raw application log volume; rotation and
  retention decide stored bytes. Startup/shutdown adds ~4.8 KB per restart.

## Cutover note

The twin prod config emits the Moleculer NATS transport heartbeat shown
above. The incumbent `typescript/voyager-srv` uses a registry heartbeat
instead (`startHeartbeat`, `serviceId: 114`, port `:8085`), which the twin
excludes and which stays incumbent-owned until a cutover decision. See the
`voyager` row in `moleculer/cutover-preconditions.yaml`.

Re-measure with sustained traffic and any chosen metrics reporter before
treating these numbers as a production capacity commitment.
