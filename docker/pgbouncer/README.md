# PgBouncer — local connection pooler & `localhost:5432` transition bridge

Provides a lightweight, multi-arch (`amd64` + `arm64`) local PgBouncer container
(`edoburu/pgbouncer:v1.23.1-p3`) for **titanium** and **cesium** that binds
`127.0.0.1:5432` and pools connections upstream to the permanent Nexus primary
PostgreSQL host on **iridium** (`192.168.1.207:5432`).

For the full multi-host cutover sequence, see
[docs/runbook-iridium-pg-cutover.md](../../docs/runbook-iridium-pg-cutover.md).

## Why `POOL_MODE=session` is mandatory

The default `edoburu/pgbouncer` image uses `transaction` mode if unset, so this
compose stack **explicitly pins `POOL_MODE: ${PGBOUNCER_POOL_MODE:-session}`**.
Do **not** switch the drop-in `localhost:5432` endpoint to `transaction` mode:

- **`LISTEN` / `NOTIFY` (`pg_notify`) SSE streams:** `kernel-srv` and `wind-srv`
  hold long-lived PostgreSQL sessions subscribed to notification channels.
  Transaction pooling detaches the client from the server backend between
  transactions, silently dropping notifications or rejecting `LISTEN`.
- **Prepared statements & session `search_path`:** `node-postgres` (`pg`),
  `psycopg`, and `tackle-srv` / `conduit-mcp` rely on session-scoped prepared
  statements and `SET search_path` state across queries on a checked-out client.
  In `transaction` mode, subsequent statements can land on a different backend
  connection and fail with `prepared statement does not exist` or wrong schema
  resolution.

> **Transaction-mode caveat:** Only consider `transaction` pooling on a
> **separate** dedicated port (e.g., `:6432`) for purely stateless short-lived
> workers that disable prepared statements and never use `LISTEN`/`NOTIFY` or
> session `SET` commands—and only if real fleet concurrency approaches `iridium`'s
> `max_connections=300` ceiling.

## Connection budget (`iridium` `max_connections=300`)

| Source | Pool / cap | Notes |
|--------|------------|-------|
| `titanium` PgBouncer (`:5432`) | `DEFAULT_POOL_SIZE=60` (+20 reserve) | Caps up to `MAX_CLIENT_CONN=400` local clients |
| `cesium` PgBouncer (`:5432`) | `DEFAULT_POOL_SIZE=60` (+20 reserve) | Caps up to `MAX_CLIENT_CONN=400` local TS tier clients |
| `deuterium` + `lithium` + `thallium` + admin/replication | ~60–80 direct | Moleculer twins, Python tier, JVM `nexus-core`, standby WAL sender |
| **Total worst-case** | **~220–240 / 300** | Leaves headroom for maintenance, `psql`, and `pg_dump` |

## Deploying on `cesium:5432` and `titanium:5432`

### Prerequisites

- **On `cesium`:** ensure no local PostgreSQL instance is bound to port `5432`.
- **On `titanium`:** complete Phase 1 reverse delta sync (`bin/pg-delta-sync.py`)
  and stop/relocate `titanium`'s local PostgreSQL off port `5432` (to `:5433` for
  Phase 3 streaming standby) **before** starting this container.

### Start the pooler

```bash
cd docker/pgbouncer
cp .env.example .env
# Edit .env: set DB_PASSWORD to the real pguser password (do not commit .env)
chmod 600 .env
docker compose up -d
docker compose ps
```

Wait until `STATUS` reports `(healthy)` (checked via `pg_isready -h 127.0.0.1 -p 5432`).

> **Local Docker containers reaching PgBouncer:** By default `PGBOUNCER_BIND_HOST`
> is `127.0.0.1`, which serves native host processes on `localhost:5432` without
> exposing port 5432 on the LAN. If local Dockerized services on the same host
> connect via the Docker bridge (`172.17.0.1:5432`), set
> `PGBOUNCER_BIND_HOST=172.17.0.1` in `.env` and recreate the container.

## Verification

1. **Inspect PgBouncer pool stats (admin virtual DB):**

   ```bash
   psql -h 127.0.0.1 -p 5432 -U pguser -d pgbouncer -c 'SHOW POOLS;'
   ```

   Confirm `pool_mode` is `session` and `database` lists `nexus`.

2. **Inspect upstream target & connected clients:**

   ```bash
   psql -h 127.0.0.1 -p 5432 -U pguser -d pgbouncer -c 'SHOW DATABASES;'
   psql -h 127.0.0.1 -p 5432 -U pguser -d pgbouncer -c 'SHOW CLIENTS;'
   ```

3. **Confirm live routing to `iridium` primary:**

   ```bash
   psql -h 127.0.0.1 -p 5432 -U pguser -d nexus \
     -c 'SELECT inet_server_addr() AS upstream_host, pg_is_in_recovery(), version();'
   ```

   Expected: `upstream_host = 192.168.1.207`, `pg_is_in_recovery = f`, PostgreSQL `17.12`.

## Optional custom `pgbouncer.ini`

`edoburu/pgbouncer` generates `/etc/pgbouncer/pgbouncer.ini` automatically from
environment variables. If you need advanced directives not exposed as env vars
(for example `track_extra_parameters = IntervalStyle, search_path` or multiple
upstream database aliases), render `pgbouncer.ini.template` into a local
untracked `pgbouncer.ini` + `userlist.txt` (`chmod 600`) and bind-mount them into
`/etc/pgbouncer/` via a local `docker-compose.override.yml`.
