# Twin vs incumbent benchmark — peb-kernel (2026-12-17)

> Follow-up 9 from the post-wave-1 list. Tool:
> `moleculer/tools/benchmark_twin.py`. This is a local smoke benchmark, not a
> production capacity claim.

## Setup

- Incumbent: `python/peb-kernel` on `http://localhost:8098` (live).
- Twin: `moleculer/peb-kernel` built from PR #1263 head, started standalone on
  `http://localhost:4113` for this measurement.
- Host: titanium, both processes on localhost.
- 5 warmup requests, 25 measured requests per path, sequential, GET only.
- RSS sampled from `/proc/<pid>/status` (`VmRSS`) before and after; the
  incumbent PID was resolved by `pgrep -f peb_kernel` and may not be the exact
  listening worker.

## Results

| case | incumbent p50 ms | twin p50 ms | delta p50 | incumbent p95 ms | twin p95 ms | status parity |
| --- | ---: | ---: | ---: | ---: | ---: | --- |
| `GET /actuator/health` | 28.22 | 3.33 | -88.2% | 31.36 | 7.93 | yes |
| `GET /api/v1/peb/capabilities` | 28.10 | 5.32 | -81.1% | 43.53 | 12.65 | yes |

RSS (`VmRSS`, kB):

| process | before | after |
| --- | ---: | ---: |
| incumbent (matched pid) | 13136 | 13364 |
| twin (node) | 95504 | 99104 |

## Reading

- On this host the Node moleculer twin answered these two read endpoints with
  lower latency than the Python FastAPI incumbent (p50 3–5 ms vs 28 ms), and
  status parity held on both paths.
- The twin process used more resident memory (~95–99 MB vs ~13 MB for the
  matched Python process). The Python PID match is approximate, so treat memory
  as directional only.
- `GET /api/v1/peb/capabilities` reads the same live DB on both sides; the
  response bodies were not byte-compared here (the canary diff covers parity).
- Numbers were taken on a busy shared host in one short window. Re-run before
  any cutover decision and use `--requests` larger than 25.

Reproduce:

```bash
# after building the twin and booting it on :4113
python3 moleculer/tools/benchmark_twin.py \
  --incumbent http://localhost:8098 --twin http://localhost:4113 \
  --path /actuator/health --path /api/v1/peb/capabilities \
  --requests 25 --warmup 5 --label peb-kernel
```
