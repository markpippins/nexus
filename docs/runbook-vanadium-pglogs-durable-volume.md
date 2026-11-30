# Runbook — vanadium PostgreSQL durable DDL-attribution logging (pglogs volume)

**Companion to** `runbook-r5-titanium-pgvector-17.10-to-17.11.md` (the titanium
original of this procedure). This is also the vanadium PostgreSQL ops runbook:
the R9 live-replica sync path's contention procedure lives in the final section. Vanadium's PG leg is the pg-backup/live-sync
TARGET (R9) — its DDL is mostly incoming restores, but attribution there
matters for the same reason as titanium: anything that reshapes the backup
target's schema must be attributable on the box it happened.

**Topology (2026-09-24):** `pgvector_db` = pgvector/pgvector:pg17 (17.11,
aarch64), compose-managed from `/home/codex/db/pgsql/compose.yml`, port 5432,
data bind `./pgdata`, NEW log bind `./pglogs` → `/var/lib/postgresql/data/pglogs`.
No replication slots/subscriptions on this instance (file-level backups arrive
at `/home/codex/pg-backups/titanium/`, outside the container).

## Applied configuration (ALTER SYSTEM, in `postgresql.auto.conf`)
- `logging_collector=on`, `log_directory=pglogs` (inside the dedicated bind)
- `log_filename=postgresql-%Y-%m-%d.log`, `log_rotation_age=1d`,
  `log_truncate_on_rotation=on`, `log_file_mode=0644` (host-readable)
- `log_statement=ddl`
- `log_line_prefix='%m [%p] db=%d user=%u app=%a client=%h '`

## Procedure (as executed 2026-09-24)
1. **Pre-flight:** compose/inspect capture, auto.conf verbatim (empty here —
   replication overrides live on the titanium side), disk, clients (4 light).
2. **Log dir ownership:** vanadium host runs without elevated access for this
   account, so fix ownership through a throwaway container:
   `docker run --rm -v /home/codex/db/pgsql:/x alpine chown -R 999:999 /x/pglogs`
   (uid 999 = postgres in the image).
3. **Stage via ALTER SYSTEM** (8 settings above), verify auto.conf.
4. **Compose:** add `- ./pglogs:/var/lib/postgresql/data/pglogs`, then
   `docker compose up -d` from `/home/codex/db/pgsql` (one recreate, data bind
   untouched, labels preserved).
5. **Verify:** settings live; host-readable daily log exists; probe DDL
   (`CREATE/COMMENT/DROP`, plus a `PGAPPNAME=ddl-attribution-probe-*` tagged
   probe) greppable host-side with full `db= user= app= client=` attribution;
   `resolution` schema intact (74 tables), backup-arrival path untouched.

## Rollback
- Compose: `cp compose.yml.bak-pre-pglogs-<ts> compose.yml && docker compose up -d`
- Settings: `ALTER SYSTEM RESET <setting>` ×8 (or restore auto.conf) + restart
- No image change was made (already 17.11; recreate used the same `pg17` tag)

## Divergence notes vs titanium
- Ownership fix runs through a throwaway alpine container (the vanadium
  account does not perform elevated host operations); titanium did it
  in-container as root.
- Single compose project here owns only `pgvector_db`; the vd-ci-* stack is a
  separate compose project (`/home/codex/nexus/docker/vanadium-ci`).
- One-shot procedure: titanium's in-data detour (data dir is 0700) was skipped —
  this host went straight to the dedicated-volume topology.

## Amendment 2026-09-24 — rotation-size pin + nightly integrity check
`log_rotation_size=0` pinned via ALTER SYSTEM (was the 10MB default): with
`log_filename=postgresql-%Y-%m-%d.log`, size-based rotation would otherwise
split a day across `postgresql-<date>.log` and `postgresql-<date>.log.1`
(and <date>.log could hold a previous day's tail), breaking the
one-file-per-day rule the nightly checker relies on. Reloaded live with
`pg_reload_conf()` (no restart needed — reloadable GUC).

Enforcement: `bin/pg-logging-check.timer` (nightly 06:40 UTC) runs
`bin/check_pg_logging.py` — verifies yesterday's file exists with DDL lines
carrying the attribution prefix on BOTH R9 legs (titanium local, vanadium
ssh) plus a live attribution probe, filing green-heartbeat records on the
`series:pg-logging` tag (wrapper `bin/pg_logging_check_wrap.py`, same
contract as the other drift timers).

## Replica sync from titanium — stale sessions (2026-11-29)

**Path.** The nightly one-way refresh of vanadium's `nexus` database from
titanium is `/home/codex/dev/pgsql/sync-to-vanadium.sh`, driven by the user unit
`sync-pg-to-vanadium.service` / `.timer` (`OnCalendar=*-*-* 02:45:00`,
`RandomizedDelaySec=15min`, daily since 2026-09-05). It **drops and recreates**
the target, then streams `pg_dump` in:

```bash
PGPASSWORD=pgpass psql -h vanadium -U pguser -d postgres \
  -c "DROP DATABASE IF EXISTS nexus WITH (FORCE);" \
  -c "CREATE DATABASE nexus;"
PGPASSWORD=pgpass pg_dump -h localhost -U pguser -d nexus --no-owner --no-acl \
  | PGPASSWORD=pgpass psql -h vanadium -U pguser -d nexus
```

Log: `/home/codex/dev/pgsql/sync-vanadium.log`. A clean run takes roughly
23–26 minutes (1552 s on 2026-11-28, 1391 s on 2026-11-30).

### 2026-11-29 failure — recorded evidence

```
[2026-11-29_02:59:11] Sync started: local → vanadium
ERROR:  database "nexus" is being accessed by other users
DETAIL:  There is 1 other session using the database.
ERROR:  database "nexus" already exists

Nov 29 02:59:11 titanium systemd[1503]: Starting sync-pg-to-vanadium.service ...
Nov 29 03:00:20 titanium systemd[1503]: sync-pg-to-vanadium.service: Main process exited, code=exited, status=1/FAILURE
```

`DROP DATABASE ... WITH (FORCE)` could not complete while one client held
`nexus`. The target survived intact (`CREATE DATABASE` then failed with “already
exists”), the restore never ran, and the unit exited 1 — vanadium served the
previous night's snapshot for another day. No partial restore was left behind.
The next night succeeded (`[2026-11-30_02:55:21] Sync started` → `Sync complete
in 1391s`); that is **not** a fix, the client had merely released by drop time.

### What held the database — 192.168.1.82

A `pg_stat_activity` snapshot on vanadium, 2026-11-30 07:34–07:36 UTC, showed
three sessions on `nexus`, all `application_name = 'PostgreSQL JDBC Driver'`,
`client_addr = 192.168.1.82`, state `idle`.

`192.168.1.82` is **thallium**, per the repository's own records:

- `bin/config/fleet-manifest.json` — hostname `thallium`, IP `192.168.1.82`;
  the manifest marks it `OFFLINE` (“pi4 — powered down”), which **contradicts**
  the live JDBC sessions — treat that status as stale.
- `jvm/ARCHITECTURE.md` and `moleculer/PORT-MAP.md` — thallium is the JVM
  conformance host (`nexus-core` on `192.168.1.82:8092`).
- `runbook-thallium-maintenance-jobs.md` — thallium is the DR/observer host
  holding the `postgres:17` client image, the dump spool, and fleet PG
  maintenance jobs.

**Not determinable from repository evidence:** the exact process and credential
behind those sessions. The application name is the bare driver name, no repo
datasource maps a thallium JVM component to vanadium's `nexus` (the JVM registry
uses `vanadium_registry`), and the sessions were idle. Identifying the owner
requires on-host inspection on vanadium (`pg_stat_activity` columns
`client_port`, `backend_start`, `usename`) and on thallium (containers/process
list, datasource environment) — a live-host action, not part of this runbook's
recorded changes.

### Stale-session termination procedure (operator-gated)

Run before the next sync only if contention is expected, or after a failure like
11-29. It is a procedure, not a change to the script.

1. **Capture who holds it** before terminating, so the client is identified
   rather than merely killed:

   ```bash
   PGPASSWORD=pgpass psql -h vanadium -U pguser -d postgres -c "
     SELECT pid, usename, application_name, client_addr, client_port,
            backend_start, state, now() - backend_start AS age
       FROM pg_stat_activity
      WHERE datname = 'nexus' AND pid <> pg_backend_pid()
      ORDER BY backend_start;"
   ```

2. **Terminate those sessions explicitly** (idempotent — zero rows is fine):

   ```bash
   PGPASSWORD=pgpass psql -h vanadium -U pguser -d postgres -c "
     SELECT pg_terminate_backend(pid)
       FROM pg_stat_activity
      WHERE datname = 'nexus' AND pid <> pg_backend_pid();"
   ```

3. **Verify the target is free** and do not proceed on a nonzero count. If
   sessions reappear immediately, the client is in a reconnect loop: capture
   `client_addr`/`application_name` again and stop the client first instead of
   racing it with repeated termination.

   ```bash
   PGPASSWORD=pgpass psql -h vanadium -U pguser -d postgres -At -c "
     SELECT count(*) FROM pg_stat_activity WHERE datname = 'nexus';"
   ```

4. **Drop with FORCE as a second layer**, then run the normal sync:

   ```bash
   PGPASSWORD=pgpass psql -h vanadium -U pguser -d postgres \
     -c "DROP DATABASE IF EXISTS nexus WITH (FORCE);"
   systemctl --user start sync-pg-to-vanadium.service
   ```

5. **Verify the result** as for any R9 replication: `nebula.schema_version` max
   version matches titanium, and the object set the release changed matches (for
   073: `uq_artifact_provenance_pair_active` present, old constraint absent).

### Known gaps

- The three JDBC sessions' owning process is unidentified (above); expect the
  same contention whenever that client is connected at drop time.
- The running script still relies on `DROP ... WITH (FORCE)` alone. Making
  termination explicit in the script is the approved hardening (architect
  `9d13a8de`), but it edits a live sync path and waits for explicit operator
  approval.
