# Contained Environment — Titanium Laboratory Instance (provisional v0.1)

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
  files `/home/codex/dev/AGENTS.md` and `/home/codex/dev/CLAUDE.md` carry a
  distributed-fleet endpoint block; for work on this instance that block does
  not apply. This document overrides it on titanium.
- On this host, use the dedicated `gestalt` stack. Do not modify other local
  databases, containers, volumes, timers or personal services unless the user
  tasks it.

### Explicit user task

The only exception is an explicit task from the user. An explicit task must
name the target host, instance, branch or repository, and the action. Then do
only what the task names, and only to that target. Record the instruction in
an agent record before acting. If the scope is unclear, stop and ask the user.

## Use local services

Default to this instance's local services. Credentials and connection values
live in the local environment files, never in this document or in a record.

| Service | Local endpoint | Notes |
|---|---|---|
| nebula-srv REST | `http://127.0.0.1:3101` | local `nexus_titanium` database (service `gestalt-nebula-srv`) |
| PostgreSQL 17 (pgvector) | `127.0.0.1:55432` | database `nexus_titanium` (Compose service `pg`) |
| Redis | `127.0.0.1:16379` | empty procedure cache (Compose service `redis`) |
| NATS with JetStream | `127.0.0.1:14222` | dedicated store, no federation (Compose service `nats`) |
| JVM nexus-core | `http://127.0.0.1:18092` | product API (Compose service `core`) |

Local environment files:

- `~/.config/nexus-gestalt/secrets/gestalt.env`
- `~/.config/nexus-gestalt/secrets/gestalt-nebula.env`

Before running `bin/freebuff-boot.py` or any other tool that defaults to the
fleet environment file, set `NEXUS_NO_FLEET_ENV=1`. Do not load
`~/.config/nexus/fleet.env` on this host.

When a local service is not available, report the step as degraded. Do not
substitute a fleet endpoint or another machine. Ask the user whether to start
the local service or to task an external action.

## Git and records

- Baseline branch: `gestalt`. Do the work in a worktree at
  `/home/codex/dev/nexus-worktrees/<topic>` on a topic branch from `gestalt`.
- A user task to change this branch is delivered as a topic branch pushed to
  this branch's shared repository and a pull request with base `gestalt`. Do
  not push to `main`, do not force-push, and do not write to another
  instance's branches or remotes.
- Post agent records to the local nebula REST endpoint
  (`http://127.0.0.1:3101/api/agent-records`). Do not post to a fleet nebula.
- Cross-instance correspondence uses only the approved correspondence
  interface (NC-01 through NC-08) once it is available on this instance. Do
  not call the other instance's services directly.

## Amendment

This is the first draft (v0.1). It will be amended with contributions from
both instances. Open a topic branch from `gestalt`, change this document and
the `contained-environment` procedure card together, and record the change in
the local database. The operational procedure is the `contained-environment`
card in the procedure registry.
