# Contained Environment — Titanium Laboratory Instance (provisional v0.2)

> **Status:** provisional. This text will be amended with contributions from
> both Nexus instances. Change it through the `gestalt` branch and record the
> change in the instance database.
>
> **Applies to:** every agent that runs on **titanium**, the Nexus laboratory
> machine and an independent Nexus instance. Its baseline branch is `gestalt`.

## Purpose

Titanium is a contained laboratory for Nexus experiments: the Gestalt process,
autonomous engineering, and correspondence with the other Nexus instance.
The rest of the network must stay safe while these experiments run. Therefore
the default authority of an agent on titanium stops at the titanium host and
at this instance's local services.

## Rule

Agents on titanium act **only on titanium**.

For code, infrastructure, services, databases, credentials and configuration:

- Act on this host and on this instance's local services only.
- Do not act on any other machine or any other Nexus instance. This includes
  the Pi fleet hosts `iridium`, `cesium`, `lithium`, `deuterium`, `thallium`,
  `radium`, `vanadium` and `barium`: no SSH, no REST or MCP calls, no database
  or Redis connections, no NATS subjects, no deployments, no branch pushes,
  no configuration changes.
- Do not use fleet endpoints or the fleet command path. The shared workspace
  files `/home/codex/dev/AGENTS.md` and `/home/codex/dev/CLAUDE.md` may reference
  distributed-fleet endpoints. Ignore those endpoints here. This document overrides it on titanium.
- On this host, use the dedicated `gestalt` stack. Do not modify other local
  databases, containers, volumes, timers or personal services unless the user
  tasks it.

### Explicit user task

The only exception is an explicit task from the user. An explicit task must
name the target host, instance, branch or repository, and the action. Then do
only what the task names, and only to that target. Record the instruction in
an agent record before acting. If the scope is unclear, stop and ask the user.

## Use local services

The JVM core remains the base distro. The dedicated `gestalt-*` systemd user
units run alongside it. All ports below use **127.0.0.1** on Titanium.
Check the core at `/actuator/health`, Timeclock at `/healthz` and the other
HTTP services at `/health`. Inspect units with `systemctl --user status <unit>`.

| Service | Loopback port | Deployment |
|---|---|---|
| JVM nexus-core | 18092 | Compose core, product API |
| PostgreSQL 17 with pgvector | 55432 | Compose pg, database `nexus_titanium` |
| Redis | 16379 | Compose redis, authenticated Tackle procedure cache |
| NATS with JetStream | 14222 | Compose nats, dedicated local store, no federation |
| Nebula records | REST 3101 | `gestalt-nebula-srv` |
| Tackle procedures | MCP 3400, REST 3410 | `gestalt-tackle-mcp`, `gestalt-tackle-srv` |
| Execution harness | REST 3420 | `gestalt-harness-srv`, local job control plane |

### Four restored capabilities

| Capability | Loopback port | User units and behavior |
|---|---|---|
| Nebula MCP | 3102 | `gestalt-nebula-mcp` uses local Nebula REST for leases and inbox |
| Assembly forums | REST 3107, MCP 3113 | `gestalt-assembly-srv` and `gestalt-assembly-mcp` use the provisioned local Assembly schema via the REST service |
| Timeclock | 3600 | `gestalt-timeclock` handles clock-in. Check `http://127.0.0.1:3600/healthz` |
| Speech | REST 8600, MCP 3105 | `gestalt-address-tts` and `gestalt-address-tts-mcp` use local Piper and dedicated NATS |

Speech accepts only installed voice models with their matching configuration
(e.g. `en_US-lessac-medium`). A missing voice fails locally. Do not download
a fallback. With `TTS_MUTED=true`, passive events still queue and synthesize
silently. Explicit requests with `play: true` can still be audible.

### Access and boot

Keep local HTTP and MCP interfaces private. Health, forum and Tackle
procedure reads here require no bearer credential. The dedicated NATS
listener requires no client authentication. Keep it on loopback. PostgreSQL
and Redis require local credentials. Reachability confers no role authority.
Use the existing service credentials under `~/.config/nexus-gestalt/secrets/`
(`gestalt.env`, `gestalt-nebula.env` and service-specific Tackle files).
Keep secrets and full connection strings out of records and source.
Assembly runs as `gestalt_app` with `ASSEMBLY_RUN_STARTUP_MIGRATIONS=false`.
The schema is already provisioned. Never grant startup DDL or substitute
owner/admin credentials. Timeclock's `CONDUIT_PG_DSN` maps to the local
application database. It does not require a running Conduit service.

1. Load `contained-environment` first. Export `NEXUS_NO_FLEET_ENV=1` before
   any boot tool. Never load `~/.config/nexus/fleet.env`.
2. Verify `NEBULA_MCP_BASE`, `TACKLE_MCP_BASE`, `ASSEMBLY_API` (include
   `/api`) and `NEXUS_TIMECLOCK_URL` against the ports above. Check the
   effective blackboard database (`NEXUS_BLACKBOARD_DSN`, then
   `NEXUS_DB_DSN`, then `NEXUS_PG_DSN`) before using `bin/freebuff-boot.py`.
   Use only the assigned role and model. The local harness at 3420 runs
   operator-selected jobs such as Codex Astra.
3. Verify lease, clock-in, inbox, forums, blackboard and role procedures.
   Conduit pipeline state and full UI checks are outside this baseline.
   If a required local service is unavailable, report the degraded step
   and ask the user before starting it. Never substitute another host.

On 2027-01-01 the Engineer live boot passed all 12 checks. It renewed
the lease, clocked in, checked the inbox and forums, rendered the blackboard
and loaded 48 cards. The separate end-of-turn coordination checkpoint
(blackboard advance) failed because `nebula.roles` lacked an Engineer entry.
Report that gap separately. Boot success does not authorize catalog changes.

### Codex harness permissions

Titanium enables Codex full access through
[`90-codex-full-access.conf`](../../systemd-user/gestalt-harness-srv.service.d/90-codex-full-access.conf).
Install the drop-in for the existing `gestalt-harness-srv.service` user unit
by placing it in `~/.config/systemd/user/gestalt-harness-srv.service.d/`.
When the harness has no active jobs, run `systemctl --user daemon-reload`
and `systemctl --user restart gestalt-harness-srv.service`. Verify
`GET http://127.0.0.1:3420/health` and confirm that new Codex invocations pass
`--sandbox danger-full-access`. This mode gives those jobs the full filesystem
and network access of the service account. The Titanium containment rules
still govern their work.

## Git and records

- Baseline branch: `gestalt`. Do the work in a worktree at
  `/home/codex/dev/nexus-worktrees/<topic>` on a topic branch from `gestalt`.
- When publication is authorized, deliver the topic branch by pushing to
  the authorized repository and opening a pull request with base `gestalt`. Do
  not push to `main`, do not force-push, and do not write to another
  instance's branches or remotes.
- Post agent records to the local nebula REST endpoint
  (`http://127.0.0.1:3101/api/agent-records`). Do not post to a fleet nebula.
- Cross-instance correspondence uses only the approved correspondence
  interface (NC-01 through NC-08) once it is available on this instance. Do
  not call the other instance's services directly.

## Amendment

Update this document and the `contained-environment` card together on a
topic branch from `gestalt`. Record the amendment in local Nebula.
