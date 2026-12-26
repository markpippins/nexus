# Runbook — iridium PostgreSQL Primary Cutover & Multi-Harness Activation

**Scope.** Promotes **iridium** (`192.168.1.207:5432`) to the permanent
**primary PostgreSQL host** for the entire Nexus fleet, reconciles post-Dec-19
writes trapped on **titanium** (`192.168.1.71`) via `bin/pg-delta-sync.py`,
cuts over **titanium** and **cesium** through a local `docker/pgbouncer` bridge,
converts **titanium**'s local PostgreSQL into a physical streaming hot standby
on `:5433`, and activates the multi-harness CLI ladder (`harn-agy-cli` →
`harn-codex-cli` → `harn-opencode`).

## Fleet Topology & Roles

| Host | IP / Port | Hardware / Role | PG Role After Cutover |
|------|-----------|-----------------|-----------------------|
| **iridium** | `192.168.1.207:5432` | Raspberry Pi 4B (7.6 GiB RAM, 500 GB USB-SATA SSD, PG 17.12, `nexus` ~5.5 GB) | **Permanent primary** |
| **titanium** | `192.168.1.71` (`:5432` PgBouncer, `:5433` PG) | Primary dev laptop (offline ~12h until physical reset; holds `2026-12-19 06:00Z → ~2026-12-22` delta) | Local `docker/pgbouncer` on `:5432` → `iridium`; local PG on `:5433` as **streaming hot standby** |
| **cesium** | `192.168.1.252` (`:5432` PgBouncer) | Full TypeScript tier (UI + services) + multi-harness host | Local `docker/pgbouncer` on `:5432` → `iridium` |
| **deuterium** | `192.168.1.120` | Moleculer twins (`:41xx`) | Direct client → `iridium:5432` |
| **lithium** | `192.168.1.91` | Python tier | Direct client → `iridium:5432` |
| **thallium** | `192.168.1.131` | JVM `nexus-core` (`:8092`) + maintenance timers | Direct client → `iridium:5432` |
| **vanadium** | `192.168.1.129` | Off-host backup & CI runner target | Receives `pg-backup-to-vanadium.timer` dumps from `iridium` |

---

## Phase 0 — Physical & Remote Prerequisites on `iridium`

### 0.1 Remote PostgreSQL Tuning (Already Completed)

The following PostgreSQL 17.12 parameters were already applied on `iridium`
during remote Phase 0 tuning:

| Parameter | Tuned Value | Purpose |
|-----------|-------------|---------|
| `max_connections` | `300` | Accommodates `titanium`/`cesium` PgBouncer pools + fleet clients |
| `shared_buffers` | `1536MB` | ~20% of 7.6 GiB RAM |
| `effective_cache_size` | `4GB` | Planner OS page-cache estimate |
| `work_mem` | `16MB` | Per-sort/hash working memory |
| `maintenance_work_mem` | `256MB` | Vacuum / index rebuild budget |
| `random_page_cost` | `1.1` | USB-SATA SSD random I/O profile |
| `effective_io_concurrency` | `200` | Concurrent SSD I/O prefetch |
| `wal_level` | `replica` | Enables Phase 3 physical streaming standby |
| `max_wal_senders` | `10` | Streaming standby + `pg_basebackup` headroom |
| `max_replication_slots` | `10` | Physical replication slot for `titanium` |
| `log_min_duration_statement` | `1000` | Logs slow queries ≥ 1000 ms |

Spot-check on `iridium` before proceeding:

```bash
psql -h 192.168.1.207 -p 5432 -U pguser -d nexus -c "
SELECT name, setting, unit
FROM pg_settings
WHERE name IN (
  'max_connections','shared_buffers','effective_cache_size','work_mem',
  'maintenance_work_mem','random_page_cost','effective_io_concurrency',
  'wal_level','max_wal_senders','max_replication_slots','log_min_duration_statement'
)
ORDER BY name;"
```

### 0.2 Physical Power & USB-SATA Stability (Mandatory Before Cutover)

`iridium` has previously reported undervoltage/throttling (`vcgencmd get_throttled`
returning `0x50005`), which risks USB-SATA SSD resets and corrupted WAL under
fleet write load.

1. Power `iridium` with an official **5.1V / 3A** USB-C PSU.
2. Move the 500 GB USB-SATA SSD onto an **externally powered USB 3.0 hub** so
   the Pi 4B bus never browns out during checkpoints or `pg_basebackup`.
3. Reboot cleanly and verify zero throttling flags under idle and light load:

   ```bash
   # On iridium
   vcgencmd get_throttled
   # Expected: throttled=0x0
   ```

   Do **not** promote `iridium` to permanent fleet primary if `get_throttled`
   remains non-zero after the PSU + powered hub swap.

### 0.3 Static Wired IP (`end0`) & Disable `wlan0`

Eliminate Wi-Fi failover and DHCP lease drift on the primary database host:

1. Create a router DHCP reservation (or static `NetworkManager` / `systemd-networkd`
   configuration) pinning `end0` to **`192.168.1.207`**.
2. Disable `wlan0` persistently so `iridium` never dual-homes:

   ```bash
   # On iridium
   sudo nmcli radio wifi off
   # Optional persistent boot-time disable in /boot/firmware/config.txt:
   # dtoverlay=disable-wifi
   ip -br addr show
   # Confirm only lo, end0 (192.168.1.207), and docker/bridge interfaces are UP
   ```

### 0.4 Off-Host Backup & Escape-Hatch Timers (`iridium` → `vanadium`)

1. Authorize `codex@iridium`'s SSH public key on `vanadium` (`192.168.1.129`):

   ```bash
   # On iridium
   cat ~/.ssh/id_ed25519.pub
   # Append to codex@192.168.1.129:~/.ssh/authorized_keys, then verify:
   ssh -o BatchMode=yes codex@192.168.1.129 'hostname && df -h ~'
   ```

2. Enable and start both backup/safety timers on `iridium`:

   ```bash
   # On iridium
   systemctl --user enable --now pg-backup-to-vanadium.timer
   systemctl --user enable --now pg-escape-hatch.timer
   systemctl --user list-timers 'pg-*'
   ```

3. Trigger a manual test run of `pg-backup-to-vanadium.service` and confirm a
   valid custom-format dump lands on `vanadium` (`192.168.1.129`) before Phase 1.

### Phase 0 Rollback

Phase 0 makes only additive hardware, network, and backup improvements on
`iridium`. If `pg-backup-to-vanadium.timer` or `pg-escape-hatch.timer` misbehaves,
stop and disable the timer (`systemctl --user disable --now <unit>`) without
impacting PostgreSQL availability.

---

## Phase 1 — Reverse Delta Merge (`titanium` → `iridium`)

**CRITICAL INVARIANT:** When `titanium` (`192.168.1.71`) comes back online after
its physical reset, **do NOT start any Nexus application units on `titanium`**
until Phase 1 completes. `titanium` holds ~2–3 days of post-Dec-19 writes
(`2026-12-19 06:00Z → ~2026-12-22`) that must be merged into `iridium` cleanly
with zero concurrent writers on `titanium`.

### 1.1 Verify `titanium` Is Quiet

```bash
# On titanium — ensure Nexus services/timers are stopped, local PG is up
psql -h 127.0.0.1 -p 5432 -U pguser -d nexus -c "
SELECT pid, usename, application_name, client_addr, state
FROM pg_stat_activity
WHERE datname = 'nexus' AND pid <> pg_backend_pid();"
```

Expect zero Nexus application connections (`tackle`, `nebula`, `conduit`, `wind`,
`kernel`, `harness`, `nexus-core`). Stop any lingering units before proceeding.

### 1.2 Double `pg_dump -Fc` Safety Snapshots

Take custom-format backups of **both** databases before running any merge:

```bash
export TS=$(date -u +%Y%m%dT%H%M%SZ)
mkdir -p ~/tmp/iridium-cutover-${TS}

# 1. Snapshot titanium (source of post-Dec-19 delta)
pg_dump -h 192.168.1.71 -p 5432 -U pguser -d nexus -Fc \
  -f ~/tmp/iridium-cutover-${TS}/titanium-pre-merge.dump

# 2. Snapshot iridium (target before reverse merge)
pg_dump -h 192.168.1.207 -p 5432 -U pguser -d nexus -Fc \
  -f ~/tmp/iridium-cutover-${TS}/iridium-pre-merge.dump

# Verify both archives are readable and record checksums
pg_restore --list ~/tmp/iridium-cutover-${TS}/titanium-pre-merge.dump > /dev/null
pg_restore --list ~/tmp/iridium-cutover-${TS}/iridium-pre-merge.dump > /dev/null
sha256sum ~/tmp/iridium-cutover-${TS}/*.dump | tee ~/tmp/iridium-cutover-${TS}/SHA256SUMS
```

### 1.3 Schema Parity & Delta Scan

Inspect post-cutoff writes and compare schema ledger fingerprints across both
hosts using `bin/pg-delta-sync.py`:

```bash
python3 bin/pg-delta-sync.py scan \
  --host 192.168.1.71 --port 5432 --user pguser --db nexus \
  --since 2026-12-19T06:00:00Z

python3 bin/pg-delta-sync.py scan \
  --host 192.168.1.207 --port 5432 --user pguser --db nexus \
  --since 2026-12-19T06:00:00Z
```

Compare the printed `Schema fingerprint` SHA-256 values. If they differ, inspect
which migration ran on `titanium` vs `iridium` before proceeding — `merge` will
fail closed on schema drift unless explicitly investigated and reconciled.

### 1.4 Export Bundle & Triage `skipped_tables`

```bash
python3 bin/pg-delta-sync.py export \
  --host 192.168.1.71 --port 5432 --user pguser --db nexus \
  --since 2026-12-19T06:00:00Z \
  --out ~/tmp/iridium-cutover-${TS}/titanium-delta.json
```

Inspect the emitted JSON summary, specifically **`skipped_tables`**:

- **`excluded` tables** (`tackle.system_logs`, `conduit.bridge_checkpoint`,
  schema/migration ledgers): host-local telemetry/watermarks; intentionally not
  merged.
- **`int-sequence` tables** (integer/bigint/smallint PKs where naive merge risks
  primary-key collision):
  1. For each listed `int-sequence` table, query the post-`2026-12-19T06:00:00Z`
     rows on `titanium` and compare against `iridium`.
  2. If the rows are disposable/regenerable operational records, record the
     waiver in the cutover log and skip them.
  3. If they contain durable domain data, export those specific rows as SQL
     `INSERT` statements omitting the serial PK (or offsetting above `iridium`'s
     `MAX(id)` and advancing the sequence with `setval()`), and apply them in a
     dedicated transaction after step 1.5. Do **not** blindly pass
     `--include-int-sequence` without verifying no PK collisions exist.

### 1.5 Staged Merge: `--dry-run` → `--rehearse` → `--apply`

```bash
BUNDLE=~/tmp/iridium-cutover-${TS}/titanium-delta.json

# Stage A: Read-only preflight (zero mutations; checks SHA-256, schema parity,
# unique index collisions, and live ACTIVE role_leases conflicts)
python3 bin/pg-delta-sync.py merge \
  --bundle "${BUNDLE}" \
  --host 192.168.1.207 --port 5432 --user pguser --db nexus \
  --dry-run

# Stage B: Full SQL rehearsal inside BEGIN ... ROLLBACK (zero committed changes)
python3 bin/pg-delta-sync.py merge \
  --bundle "${BUNDLE}" \
  --host 192.168.1.207 --port 5432 --user pguser --db nexus \
  --rehearse

# Stage C: Atomic single-transaction apply with durable receipt
python3 bin/pg-delta-sync.py merge \
  --bundle "${BUNDLE}" \
  --host 192.168.1.207 --port 5432 --user pguser --db nexus \
  --apply \
  --receipt-out ~/tmp/iridium-cutover-${TS}/merge-receipt.json
```

Verify Stage C reports `status: applied`, exit code `0`, and spot-check row
counts and `MAX(updated_at)` / `MAX(event_timestamp)` on key tables
(`cascade.events`, `tackle.role_leases`, `nebula.*`, `conduit.*`) on `iridium`.

### Phase 1 Rollback

- `titanium`'s local PostgreSQL was accessed strictly read-only and remains
  untouched.
- If the applied merge on `iridium` produces unexpected state, restore `iridium`
  from the pre-merge dump taken in step 1.2:

  ```bash
  pg_restore -h 192.168.1.207 -p 5432 -U pguser -d nexus --clean --if-exists \
    ~/tmp/iridium-cutover-${TS}/iridium-pre-merge.dump
  ```

---

## Phase 2 — Cutover of `titanium` & `cesium` TS Tier to `iridium:5432`

### 2.1 Stop Conflicting `legacy-*` Containers on `iridium`

**BEFORE starting TypeScript services on `cesium`**, stop the active scheduler
and executor containers on `iridium` so two hosts never race on wind schedules
or harness jobs against the same `nexus` database:

```bash
# On iridium (in docker/legacy-tier)
docker stop legacy-wind legacy-harness
# Verify both are exited (ports :3300 and :3420 stopped)
docker ps -a --filter name=legacy-wind --filter name=legacy-harness
```

Specifically required before `cesium` TS bring-up:
- **`legacy-wind` (`:3300`)** — prevents duplicate scheduled triggers/ticks.
- **`legacy-harness` (`:3420`)** — prevents competing agent subprocess executors
  and duplicate Redis harness session mutations.

As each remaining `cesium` TypeScript service (`tackle-srv`, `kernel-srv`,
`peb-srv`, `cascade-srv`, `execution-srv`, `tackle-prompt-sync-srv`,
`role-memory-srv`) comes online and passes health checks, stop its corresponding
`legacy-*` container on `iridium` (`legacy-tackle`, `legacy-kernel`,
`legacy-peb`, `legacy-cascade`, `legacy-execution`, `legacy-prompt-sync`,
`legacy-memory`) so only one writer tier owns each domain.

### 2.2 Migration Discipline (`runMigrations` Gate)

`tackle-srv`, `conduit-mcp`, and `nebula-srv` automatically invoke
`runMigrations()` during startup (`initDb()` / `start()`).

- **Do NOT start `cesium` TypeScript services against `iridium:5432` until Phase 1
  (`--apply`) has succeeded and schema parity is confirmed.**
- If staging `cesium` containers or code before Phase 1 completes, keep the
  service units stopped (or point them at an isolated scratch database) so
  `cesium` cannot advance schema version ledgers on `iridium` ahead of the
  `titanium` delta merge.
- Once Phase 1 is complete and verified, starting `cesium` services allows
  `runMigrations()` to run idempotently against the unified `iridium` primary.

### 2.3 Single-Redis Discipline

Verify that **one single canonical Redis instance** is configured across every
active host (`cesium` TS tier, `deuterium` Moleculer twins, `titanium` local
tools, and any remaining `iridium` services):

- Check `REDIS_HOST` / `REDIS_PORT`, `MEMORY_REDIS_URL`, `PROMPT_REDIS_URL`, and
  Moleculer transporter URLs across host `.env` files.
- Do **not** leave a second local Redis running on `cesium` or `iridium` serving
  different subsets of services — split Redis causes divergent role-memory caches,
  missing harness stream events, and stale broker discovery.

### 2.4 Deploy `docker/pgbouncer` on `cesium:5432` and `titanium:5432`

Deploy `docker/pgbouncer` on **`cesium`** first (no local PG conflict on `:5432`),
and on **`titanium`** once `titanium`'s local PG is stopped or moved to `:5433`
(Phase 3):

```bash
cd docker/pgbouncer
cp .env.example .env
# Edit .env:
#   PG_PRIMARY_HOST=192.168.1.207
#   PG_PRIMARY_PORT=5432
#   DB_USER=pguser
#   DB_PASSWORD=<real-pguser-password>
#   DB_NAME=nexus
#   PGBOUNCER_POOL_MODE=session   # MANDATORY for LISTEN/NOTIFY & prepared stmts
chmod 600 .env
docker compose up -d
```

Verify the local pooler on each host before starting application services:

```bash
docker compose ps
psql -h 127.0.0.1 -p 5432 -U pguser -d pgbouncer -c 'SHOW POOLS;'
psql -h 127.0.0.1 -p 5432 -U pguser -d nexus \
  -c 'SELECT inet_server_addr(), pg_is_in_recovery(), version();'
```

Confirm `pool_mode = session`, `inet_server_addr = 192.168.1.207`, and
`pg_is_in_recovery = f`.

### 2.5 Start `cesium` TS Tier & Repoint Fleet Hosts

1. Start the `cesium` TypeScript services and UI pointing at `localhost:5432`
   (served by `docker/pgbouncer`).
2. Verify service health checks and confirm `LISTEN`/`NOTIFY` SSE streams in
   `kernel-srv` and `wind-srv` stay connected with zero prepared-statement errors.
3. Verify direct fleet clients (`deuterium` `:41xx` Moleculer twins, `lithium`
   Python tier, `thallium` JVM `nexus-core :8092`) point at `192.168.1.207:5432`.
4. Update `thallium` maintenance jobs (`docs/runbook-thallium-maintenance-jobs.md`)
   so `nexus-analyze.sh` targets `192.168.1.207` instead of `titanium`.
5. Monitor `iridium` connection count:

   ```bash
   psql -h 192.168.1.207 -p 5432 -U pguser -d nexus -c "
   SELECT client_addr, count(*) AS conns
   FROM pg_stat_activity
   GROUP BY client_addr ORDER BY conns DESC;"
   ```

   Confirm total connections stay comfortably below `max_connections=300`.

### Phase 2 Rollback

- **If `cesium` TS services fail after cutover:** stop the `cesium` TS units and
  restart `legacy-wind` and `legacy-harness` on `iridium` (`docker start legacy-wind legacy-harness`).
  All writes already committed on `iridium` remain intact.
- **If `docker/pgbouncer` on `titanium` or `cesium` causes client issues:**
  inspect `docker logs nexus-pgbouncer` (confirm `POOL_MODE=session` and
  `AUTH_TYPE=scram-sha-256`). As an immediate bypass, services can point their
  DSN directly at `192.168.1.207:5432` while debugging PgBouncer.

---

## Phase 3 — Convert `titanium` Local PG to Physical Streaming Hot Standby (`:5433`)

Closes the DR loop: `iridium:5432` (primary) streams WAL continuously to
`titanium:5433` (read-only hot standby), while `titanium:5432` continues serving
local clients via `docker/pgbouncer` → `iridium:5432`.

### 3.1 Prepare Replication Role, Slot, and `pg_hba.conf` on `iridium`

```bash
# On iridium
psql -h 127.0.0.1 -p 5432 -U pguser -d nexus -c "
DO \$\$
BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'replicator') THEN
    CREATE ROLE replicator WITH REPLICATION LOGIN PASSWORD '<STRONG_REPL_PASSWORD>';
  END IF;
END \$\$;
SELECT pg_create_physical_replication_slot('titanium_standby');
ALTER SYSTEM SET max_slot_wal_keep_size = '20GB';
"
```

> Setting `max_slot_wal_keep_size = '20GB'` prevents an extended `titanium`
> laptop outage from retaining unbounded WAL on `iridium`'s 500 GB SSD.

Add replication access to `iridium`'s `pg_hba.conf` (for `titanium`'s IP) and
reload:

```text
# iridium pg_hba.conf
host replication replicator 192.168.1.71/32 scram-sha-256
```

```bash
psql -h 127.0.0.1 -p 5432 -U pguser -d nexus -c "SELECT pg_reload_conf();"
```

### 3.2 Archive Old `titanium` PG Data & Seed Standby via `pg_basebackup`

On `titanium`:

1. Stop `titanium`'s local PostgreSQL instance (ensure `docker/pgbouncer` is now
   handling `127.0.0.1:5432`).
2. Move (do **not** delete yet) the old `titanium` PG data directory aside:

   ```bash
   # On titanium (adjust PGDATA path / Docker volume path as deployed)
   sudo mv /var/lib/postgresql/data /var/lib/postgresql/data.pre-standby-${TS}
   sudo mkdir -p /var/lib/postgresql/data
   sudo chmod 700 /var/lib/postgresql/data
   ```

3. Take a streaming base backup from `iridium` using `-R` (writes `standby.signal`
   and `primary_conninfo` automatically) and bound to slot `titanium_standby`:

   ```bash
   PGPASSWORD='<STRONG_REPL_PASSWORD>' pg_basebackup \
     -h 192.168.1.207 -p 5432 \
     -U replicator \
     -D /var/lib/postgresql/data \
     -Fp -Xs -P -R \
     -S titanium_standby
   ```

4. Reconfigure `titanium`'s local PostgreSQL container/service to listen on port
   **`5433`** (leaving `5432` owned by `docker/pgbouncer`) with `hot_standby = on`:

   ```text
   # Append to /var/lib/postgresql/data/postgresql.auto.conf (or compose port 5433:5433)
   port = 5433
   hot_standby = on
   ```

5. Start `titanium` PostgreSQL on `:5433`.

### 3.3 Verify Streaming Replication

On `iridium` (`:5432`):

```bash
psql -h 192.168.1.207 -p 5432 -U pguser -d nexus -c "
SELECT application_name, client_addr, state, sync_state,
       pg_wal_lsn_diff(pg_current_wal_lsn(), replay_lsn) AS replay_lag_bytes
FROM pg_stat_replication;"
```

Expected: `state = streaming`, `replay_lag_bytes` near `0`.

On `titanium` (`:5433`):

```bash
psql -h 127.0.0.1 -p 5433 -U pguser -d nexus -c "
SELECT pg_is_in_recovery(),
       pg_last_wal_receive_lsn(),
       pg_last_wal_replay_lsn(),
       pg_last_xact_replay_timestamp();"
```

Expected: `pg_is_in_recovery = t` with current replay LSN advancing in step with
`iridium`. Once streaming is stable for 24–48h, `data.pre-standby-${TS}` can be
reclaimed (keep the Phase 1 `pg_dump -Fc` archive on `vanadium`).

### Phase 3 Rollback & Emergency DR Promotion

- **Abort / rollback standby setup:** stop `titanium:5433`, drop the slot on
  `iridium` immediately so WAL does not accumulate:

  ```bash
  psql -h 192.168.1.207 -p 5432 -U pguser -d nexus \
    -c "SELECT pg_drop_replication_slot('titanium_standby');"
  ```

  Restore `/var/lib/postgresql/data.pre-standby-${TS}` on `titanium` if needed.
- **Emergency DR promotion (if `iridium` suffers hardware failure):**
  1. Promote `titanium:5433` to read-write primary:
     `psql -h 127.0.0.1 -p 5433 -U pguser -d nexus -c "SELECT pg_promote();"`
  2. Update `docker/pgbouncer/.env` (`PG_PRIMARY_HOST=192.168.1.71`,
     `PG_PRIMARY_PORT=5433`) on `cesium` and `titanium` and run
     `docker compose up -d`.

---

## Phase 4 — Multi-Harness Activation on `cesium` / `titanium`

Activates the native CLI harness ladder (`harn-agy-cli` → `harn-codex-cli` →
existing `harn-opencode` fallbacks) supported by `tackle-srv`, `harness-srv`,
and `nexus-broker`.

### 4.1 Install & Verify CLI Binaries on `PATH`

On the host(s) running native `tackle-srv`, `harness-srv`, and `nexus-broker`
(`cesium` and/or `titanium`):

1. Install `agy`, `codex`, and `opencode` on the service user's `PATH`.
2. Confirm binary discovery and non-interactive auth readiness under the exact
   service account running `tackle-srv` and `harness-srv`:

   ```bash
   command -v agy codex opencode
   agy --version
   codex --version
   opencode --version
   ```

   Ensure each CLI has valid non-interactive credentials/session state for the
   runtime user (no secrets checked into git or `.env.example`).

### 4.2 Verify Models via `tackle-srv` (`POST /config/ai/verify`)

Run live model verification for the `mod-agy-gemini-*` models and
`mod-codex-luna` **before** activating role bundles. Verification executes a
real CLI probe through `tackle-srv` and updates each model's certified state
(never flip `verified` manually in PostgreSQL).

```bash
TACKLE_URL="http://127.0.0.1:3410"

# List registered mod-agy-gemini-* and mod-codex-luna IDs first
curl -sf "${TACKLE_URL}/config/ai/models" | jq '.[] | select(.id | test("^mod-(agy-gemini|codex-luna)")) | {id, harnessId, modelId, verified}'

# Trigger live verification for each target model (example IDs)
for MODEL_ID in mod-agy-gemini-pro mod-agy-gemini-flash mod-codex-luna; do
  SESSION=$(curl -sf -X POST "${TACKLE_URL}/config/ai/verify" \
    -H 'Content-Type: application/json' \
    -d "{\"model_id\":\"${MODEL_ID}\"}" | jq -r '.session_id // .sessionId')
  echo "Verifying ${MODEL_ID} -> session ${SESSION}"
  # Poll until verification finishes
  curl -sf "${TACKLE_URL}/config/ai/verify/${SESSION}" | jq .
done
```

Confirm each model reaches `verified: true` before attaching it to any active
role bundle.

### 4.3 Attach Role Config Bundles in Priority Order

Lower numeric `priority` wins in the resolver chain (`typescript/harness-srv/src/ladder.ts`):

1. **Priority `0`:** `harn-agy-cli` with verified `mod-agy-gemini-*` model
2. **Priority `1`:** `harn-codex-cli` with verified `mod-codex-luna` model
3. **Priority `2+`:** **Preserve existing `harn-opencode` bundles** as active
   fallbacks — do **not** delete working `harn-opencode` bundles.

Upsert bundles via `POST /config/ai/bundle` (or `upsert_config_bundle`), then
validate the resolved AI config:

```bash
curl -sf "${TACKLE_URL}/config/ai/validate" | jq .
```

Run one end-to-end smoke execution per harness (`harn-agy-cli`,
`harn-codex-cli`) and verify clean transcript capture and exit status.

### Phase 4 Rollback

- Deactivate the new `harn-agy-cli` and/or `harn-codex-cli` role bundles via
  `POST /config/ai/bundle` (`active: false`). Because existing `harn-opencode`
  bundles were preserved at priority `2+`, roles immediately fall back to
  `harn-opencode` with zero downtime.
- If a model regresses verification, `POST /config/ai/verify/purge-unverified`
  force-deactivates every bundle backed by an unverified model across all roles.
