# Runbook — vanadium live replica sync (`nexus`)

**Scope.** The nightly one-way refresh of vanadium's `nexus` database from
titanium. The script lives outside this repository at
`/home/codex/dev/pgsql/sync-to-vanadium.sh` and is driven by the user unit
`sync-pg-to-vanadium.service` / `.timer` (02:45, drifts a few minutes with the
timer's monotonic clock). It **drops and recreates** the target database, then
streams `pg_dump` into it:

```bash
PGPASSWORD=pgpass psql -h vanadium -U pguser -d postgres \
  -c "DROP DATABASE IF EXISTS nexus WITH (FORCE);" \
  -c "CREATE DATABASE nexus;"
PGPASSWORD=pgpass pg_dump -h localhost -U pguser -d nexus --no-owner --no-acl \
  | PGPASSWORD=pgpass psql -h vanadium -U pguser -d nexus
```

Log: `/home/codex/dev/pgsql/sync-vanadium.log`. A clean run takes roughly
23–26 minutes (1552 s on 2026-11-28, 1391 s on 2026-11-30).

This runbook records the **2026-11-29 failure**, what could and could not be
identified about the client that held the database, and the stale-session
procedure to apply if it recurs. It does **not** change the running
configuration: the script and timer are untouched (architect decision
`9d13a8de` approved hardening; planner `dcb524ed` sequenced it as a tracked
runbook item rather than an immediate code change).

## 2026-11-29 failure — recorded evidence

```
[2026-11-29_02:59:11] Sync started: local → vanadium
ERROR:  database "nexus" is being accessed by other users
DETAIL:  There is 1 other session using the database.
ERROR:  database "nexus" already exists
```

Systemd corroborates the same run:

```
Nov 29 02:59:11 titanium systemd[1503]: Starting sync-pg-to-vanadium.service ...
Nov 29 03:00:20 titanium systemd[1503]: sync-pg-to-vanadium.service: Main process exited, code=exited, status=1/FAILURE
```

Shape of the failure: `DROP DATABASE ... WITH (FORCE)` could not complete
because one client session still held `nexus`. The target database therefore
survived intact (`CREATE DATABASE` then failed with “already exists”), the
restore never ran, and the unit exited 1 — vanadium served the **previous**
night's snapshot for another day. No partial restore was left behind.

The next night succeeded: `[2026-11-30_02:55:21] Sync started` →
`Sync complete in 1391s`. The 11-30 success is **not** a fix — the client
released the database by the time the drop ran.

## What held the database — 192.168.1.82

A snapshot of vanadium's `pg_stat_activity` on 2026-11-30 07:34–07:36 UTC
showed three sessions on `nexus`, all:

| application_name | client_addr | state |
|---|---|---|
| `PostgreSQL JDBC Driver` | `192.168.1.82` | idle |

`192.168.1.82` is **thallium**, per the repository's own records:

- `bin/config/fleet-manifest.json` — hostname `thallium`, IP `192.168.1.82`.
  The manifest currently marks it `OFFLINE` (“pi4 — powered down (fleet
  consolidation in progress)”), which **contradicts** the live JDBC sessions;
  treat the manifest's status as stale.
- `jvm/ARCHITECTURE.md` and `moleculer/PORT-MAP.md` — thallium is the JVM
  conformance host (`thallium-search` / `nexus-core` on `192.168.1.82:8092`).
- `docs/runbook-thallium-maintenance-jobs.md` — thallium is the DR/observer
  host: it holds the `postgres:17` client image, the dump spool, and runs
  PostgreSQL maintenance jobs against the fleet from its user systemd manager.

**What cannot be determined from the repository:** the exact process and
credential behind those three JDBC sessions. The application name is the bare
driver name, no repository datasource maps a thallium JVM component to
vanadium's `nexus` database (the JVM registry uses `vanadium_registry`), and
the sessions were idle with no statement attached. Identifying the owner
requires host-side inspection on vanadium (`pg_stat_activity` columns
`client_port`, `backend_start`, `usename`) and on thallium (container/process
list, datasource environment). That is a live-host action and is **not** part
of this prepared change.

## Stale-session termination procedure (apply only with operator approval)

Run this before the next sync only if the drop is expected to contend, or after
a failure like 11-29. It is a procedure, not a change to the script.

1. **Capture who holds it** (do this before terminating, so the client is
   identified rather than merely killed):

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

3. **Verify the target is free**; do not proceed on a nonzero count. If
   sessions reappear immediately, the client is in a reconnect loop: capture
   `client_addr`/`application_name` again and stop the client first, rather
   than racing it with repeated termination.

   ```bash
   PGPASSWORD=pgpass psql -h vanadium -U pguser -d postgres -At -c "
     SELECT count(*) FROM pg_stat_activity WHERE datname = 'nexus';"
   ```

4. **Drop with FORCE as a second layer** and only then run the normal sync:

   ```bash
   PGPASSWORD=pgpass psql -h vanadium -U pguser -d postgres \
     -c "DROP DATABASE IF EXISTS nexus WITH (FORCE);"
   systemctl --user start sync-pg-to-vanadium.service
   ```

5. **Verify the result** using the same checks as any R9 replication:
   `nebula.schema_version` max version matches titanium, and the object set the
   release changed matches (for 073: `uq_artifact_provenance_pair_active`
   present, old constraint absent).

## Known gaps

- The three JDBC sessions' owning process is unidentified (see above); until
  it is, expect the same contention whenever that client is connected at drop
  time.
- The running script still relies on `DROP ... WITH (FORCE)` alone. Making
  termination explicit in the script is the approved hardening
  (architect `9d13a8de`), but it edits a live sync path and therefore waits for
  explicit operator approval.
