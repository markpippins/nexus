# Runbook — service registry unit home (port 8085)

> **Status:** applied 2026-12-09. Records the checkout the live registry unit
> runs from, after it was moved off the long-lived dev checkout so it serves
> merged `main`.
>
> **Scope:** the `service-registry.service` **user** unit only. It changes no
> application code, no migration, and no port.
>
> **Out of scope:** the other JVMs, the Redis/Postgres instances, and the
> `~/.config/systemd/user/*` units of anything else.

## Why the move

The unit ran `mvn spring-boot:run` with
`WorkingDirectory=/home/codex/dev/nexus/jvm/spring/service-registry`. That
directory is the long-lived dev checkout. On 2026-12-09 it was on branch
`projection-drift-gate` (`b7833c430`) with uncommitted work, so the live
registry served pre-fix code: it did not contain the registration lock (#1172)
or the cross-JVM race guard (#1173) that were already merged to `main`.

Two homes were possible: repoint the unit at an agent worktree, or give it a
dedicated clone. A worktree is temporary by convention and shares the dev
checkout's refs, so a `git worktree remove` or a branch delete would break the
unit at its next restart. This runbook records the dedicated clone.

## What the unit runs now

| Item | Value |
|---|---|
| Unit file | `/home/codex/.config/systemd/user/service-registry.service` |
| Scope | user unit (`systemctl --user`) |
| `WorkingDirectory` | `/home/codex/dev/nexus-service-registry/jvm/spring/service-registry` |
| `ReadWritePaths` | the same module directory, plus `/home/codex/.m2` |
| `ExecStart` | `/usr/bin/mvn spring-boot:run` |
| `EnvironmentFile` | `/home/codex/dev/nexus/.env` (unchanged; read-only dependency) |
| Port | 8085 (`SERVER_PORT`) |

The checkout `/home/codex/dev/nexus-service-registry` is a clone of
`https://github.com/markpippins/nexus.git` with `main` checked out and tracking
`origin/main`. It is not a worktree of the dev checkout and carries no local
commits: `git status` there must always be clean.

The two lines that changed are `WorkingDirectory` and `ReadWritePaths`, which
must stay in step. `ReadWritePaths` is required because the unit runs with
`ProtectSystem=strict` and Maven writes `target/` inside the module.

## Deploying merged `main`

```bash
git -C /home/codex/dev/nexus-service-registry pull --ff-only
systemctl --user restart service-registry
```

Wait for readiness, then check the state:

```bash
curl -s -o /dev/null -w '%{http_code}\n' http://localhost:8085/actuator/health   # 200
curl -s 'http://localhost:8085/api/v1/status?size=200' | python3 -c \
  "import sys,json,collections; d=json.load(sys.stdin)['data']; \
   print(len(d), collections.Counter(s['healthState'] for s in d))"
```

Confirm the unit really runs the clone (not a leftover process):

```bash
pid=$(ss -ltnp | grep ':8085' | grep -o 'pid=[0-9]*' | cut -d= -f2)
ls -l /proc/$pid/cwd          # -> /home/codex/dev/nexus-service-registry/jvm/spring/service-registry
```

`pull --ff-only` is deliberate: a non-fast-forward here means somebody
committed in the deployment checkout, which is a fault, not something to merge.

## Verifying the registration lock on the live instance

The CI guard also runs against the live unit. It registers throwaway service
names, so run it with a prefix and clean up after the probe.

```bash
cd /home/codex/dev/nexus-service-registry
python3 bin/service-registry-registration-race-guard.py \
  --url http://localhost:8085 --clients 8 --rounds 3 --prefix live-lock-proof
```

A passing run prints one `serviceId` per round with all requests at `200`.
Remove the probe rows afterwards (`registry.service_configs`,
`registry.service_dependencies`, `registry.deployments`,
`registry.system_services`, then `registry.services`), and the
`*<prefix>*` Redis keys.

## Rollback

```bash
sudoedit ~/.config/systemd/user/service-registry.service   # or your editor
# WorkingDirectory=/home/codex/dev/nexus/jvm/spring/service-registry
# ReadWritePaths=/home/codex/dev/nexus/jvm/spring/service-registry /home/codex/.m2
systemctl --user daemon-reload
systemctl --user restart service-registry
```

Rollback returns the unit to pre-#1172/#1173 code, so it also returns the
duplicate-registration 500 under concurrency. Prefer fixing forward.

## Known coupling

`EnvironmentFile=/home/codex/dev/nexus/.env` still points into the dev
checkout. That file holds the Postgres/Redis credentials and is read-only for
this unit. If the dev checkout is ever moved, the unit file must follow in the
same change, or the service will fail to start with an unresolved
`${SERVICE_REGISTRY_PG_PASSWORD}`.
