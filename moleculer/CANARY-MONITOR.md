# Synthetic canary monitor

> Follow-up 11 from the post-wave-1 list. The monitor keeps twin parity honest
> between formal re-checks: it runs the safe canary probes on a schedule and
> records drift.

## What it is

`moleculer/tools/canary_monitor.py` runs the shared canary harness
(`moleculer/tools/canary_harness.py`) over selected twins (or all runnable
twins), appends one JSON line per sweep to a history file, and exits non-zero
if any app fails. It uses each app's own `tools/canary-run.sh` (or
`tools/canary-diff.py` with `CANARY_BASE` / `TWIN_BASE`), so the probe cases
stay in the app where they are reviewed.

The canaries are reads + boundary validation negatives only. The monitor never
starts or stops a twin, never retries until green, and never writes to the
database.

## Run it by hand

```bash
# list what would run
python3 moleculer/tools/canary_monitor.py --all --dry-run

# run one twin and record history
python3 moleculer/tools/canary_monitor.py --app peb-kernel \
  --history ~/.local/state/nexus/moleculer-canary-monitor.jsonl
```

Prerequisites: the incumbent is live on its port, and the selected twin is
built and running on its twin port (for example via the app's
`tools/canary-run.sh`, which boots and tears down the twin). The monitor
expects both endpoints reachable; a connection failure is recorded as a failed
sweep.

## Systemd timer (template)

Unit templates live in `moleculer/tools/systemd/`:

- `moleculer-canary-monitor.service` — oneshot, runs `--all`, history under
  `~/.local/state/nexus/`.
- `moleculer-canary-monitor.timer` — every 6 hours after boot.

They are **not installed or enabled** by this repository change. To install:

```bash
cp moleculer/tools/systemd/moleculer-canary-monitor.{service,timer} ~/.config/systemd/user/
# edit WorkingDirectory/ExecStart paths if the repo is elsewhere
systemctl --user daemon-reload
systemctl --user enable --now moleculer-canary-monitor.timer
```

## History format

One JSON object per line:

```json
{"timestamp":"2026-12-17T12:00:00Z","label":null,"total":1,"passed":1,"failed":0,"ok":true,"apps":[{"name":"peb-kernel","ok":true,"exitCode":0,"durationMs":12345}]}
```

Alerting can tail this file or check the service exit status. A failed sweep
(the unit exits non-zero) leaves the drift in the history line for triage.
