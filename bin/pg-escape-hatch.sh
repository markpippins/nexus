#!/usr/bin/env bash
# bin/pg-escape-hatch.sh — local nightly nexus PG backup (travel tier).
# ========================================================================
# Purpose (audit f74eb976 zero-coverage finding): the canonical PG backup
# tier ships off-machine (pg-backup-to-vanadium.service; R9). While off the
# home network, vanadium is unreachable and NO nexus PG backup exists
# anywhere. This tier writes a verified dump to the LOCAL disk first —
# 03:10 daily, layered BEFORE the 03:42 vanadium tier — so coverage is
# never zero, on the road or at home.
#
# What this does (per run):
#   0. Client resolution & version guard (fleet PG audit ecb91216 / ask R4):
#      client pg_dump major MUST be >= target server major — an older client
#      can silently produce an archive it cannot fully represent. Fail loudly,
#      never dump skewed.
#      - PG_CLIENT_MODE=auto (default): try bare host pg_dump + psql first
#        (honoring PGHOST/PGPORT, including remote hosts). If bare host client
#        is missing or older than server AND target is local PG (localhost /
#        127.0.0.1 / ::1 / empty on default port 5432) AND docker container
#        $PG_DOCKER_CONTAINER (default pgvector_db) is running, fall back to
#        docker exec inside $PG_DOCKER_CONTAINER and enforce the exact same
#        R4 major-version guard against the container client/server.
#      - PG_CLIENT_MODE=host: bare host clients only (never fall back to Docker).
#      - PG_CLIENT_MODE=docker: force docker exec inside $PG_DOCKER_CONTAINER
#        (still enforcing container client_major >= server_major).
#   1. pg_dump -Fc (custom format, compressed) of the `nexus` database.
#   2. Verification gate: `pg_restore --list` must parse the archive —
#      a dump that cannot be read back is not a backup.
#   3. sha256 manifest for the artifact.
#   4. Retention: dumps older than KEEP_DAYS (7) are pruned.
#   5. Success stamp -> $BACKUP_DIR/last-backup.json.
#   6. Failure -> best-effort incident record to nebula (to:sysadmin,
#      source:pg-escape-hatch; guarded, never blocks).
#
# Drive guard (audit f74eb976 / record cd776865): the destination is
# guarded by bin/lib/drive-guard.sh. A dangling symlink to an absent
# removable drive must produce an HONEST fail-fast (this is a PRIMARY
# backup destination — silently skipping would hide a coverage gap),
# never the misleading "mkdir: File exists" cascade.
#
# Restore:
#   pg_restore -h localhost -p 5432 -U pguser -d nexus --clean --if-exists \
#     <dump-file>
#   # or without bare host client:
#   docker exec -i pgvector_db pg_restore -U pguser -d nexus --clean --if-exists \
#     < <dump-file>
#
# Usage:
#   pg-escape-hatch.sh                 # normal run
#   pg-escape-hatch.sh --dry-run       # log plan only

set -uo pipefail

# ---------------------------------------------------------------- config ---
PGHOST="${PGHOST:-localhost}"
PGPORT="${PGPORT:-5432}"
PGUSER="${PGUSER:-pguser}"
PGPASSWORD="${PGPASSWORD:-pgpass}"
PGDATABASE="${PGDATABASE:-nexus}"
PG_DOCKER_CONTAINER="${PG_DOCKER_CONTAINER:-pgvector_db}"
PG_CLIENT_MODE="${PG_CLIENT_MODE:-auto}" # auto | host | docker
BACKUP_DIR="${BACKUP_DIR:-/home/codex/backups/nexus-pg}"
LOG_FILE="${LOG_FILE:-${BACKUP_DIR}/pg-escape-hatch.log}"
LOCK_FILE="${LOCK_FILE:-/tmp/pg-escape-hatch.lock}"
KEEP_DAYS="${KEEP_DAYS:-7}"
NEBULA_URL="${NEBULA_URL:-http://localhost:3101/api/agent-records}"

# Drive guard (see lib header for semantics).
# shellcheck source=bin/lib/drive-guard.sh
. "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/lib/drive-guard.sh" \
  || { echo "drive-guard: FATAL: lib load failed" >&2; exit 1; }

TS="$(date +%Y%m%d_%H%M%S)"
DRY_RUN=0
[ "${1:-}" = "--dry-run" ] && DRY_RUN=1

log() { echo "[$(date '+%Y-%m-%d %H:%M:%S')] $*" | tee -a "$LOG_FILE"; }

incident() {  # best-effort alert; NEVER lets a notification failure kill us
  local title="${1:-pg-escape-hatch FAILED ($TS)}"
  local detail="${2:-}"
  if [ -z "$detail" ]; then
    local stamp
    stamp="$(cat "${BACKUP_DIR}/last-backup.json" 2>/dev/null | tr -d '"\n' || echo none)"
    detail="Local nexus PG escape-hatch backup failed. See $LOG_FILE for detail. Last good stamp: ${stamp}."
  fi
  curl -s --max-time 5 -X POST "$NEBULA_URL" \
    -H 'Content-Type: application/json' \
    -d "{\"recordType\":\"report\",\"role\":\"devops\",\"title\":\"$title\",\"content\":\"$detail\",\"tags\":[\"to:sysadmin\",\"type:incident\",\"status:open\",\"source:pg-escape-hatch\"]}" \
    >/dev/null 2>&1 || true
}

# --------------------------------------------------------------- locking ---
exec 200>"$LOCK_FILE"
flock -n 200 || { log "SKIP: another backup run holds the lock"; exit 0; }

# Cluster lock: serialize with the OTHER nightly PG dump tiers (backup-nexus,
# sync-to-vanadium, backup-pg-to-vanadium). The per-script lock above only
# excludes this tier with itself; overlapping timer windows let two dumps run
# at once and OOM-killed the host on 2026-10-02.
# shellcheck source=bin/lib/pg-dump-lock.sh
. "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")/lib/pg-dump-lock.sh"
if ! pg_dump_lock_acquire; then
  log "SKIP: another PG backup tier holds the cluster lock (>${PG_DUMP_LOCK_WAIT:-3600}s)"
  exit 0
fi

# ---------------------------------------------------------- drive guard ----
# PRIMARY destination: fail-fast honestly if it is unusable (rc 90/91/92).
if ! drive_guard_require_dir "$BACKUP_DIR" "backup directory"; then
  log "$DRIVE_GUARD_REASON"
  incident "pg-escape-hatch: backup destination unavailable" \
    "No dump was attempted. $DRIVE_GUARD_REASON"
  exit 1
fi

# ------------------------------------------------- client/server version ----
# R4 (fleet PG audit, thread ecb91216): a pg_dump OLDER than the target server
# cannot represent newer catalog features and may emit an archive the
# verification gate accepts but a future restore mishandles. Same doctrine as
# the drive guard: honest fail-fast beats a silent coverage gap.
#
# Client resolution (PG_CLIENT_MODE: auto | host | docker):
#   - host:   use bare host pg_dump/psql/pg_restore only; never fall back to
#             Docker.
#   - docker: run pg_dump/psql/pg_restore via `docker exec` inside
#             $PG_DOCKER_CONTAINER (default pgvector_db).
#   - auto:   try bare host pg_dump + psql first (preserving 100% of host
#             behavior, including remote PGHOST). If bare host client is
#             missing, unprobeable, or older than server AND the target is
#             local PG (localhost/127.0.0.1/::1/empty on port 5432) AND
#             $PG_DOCKER_CONTAINER is running, fall back to Docker container
#             mode.
#
# Policy (applies identically to BOTH host and docker clients): real path —
# hard fail on major(client) < major(server), or when either version cannot
# be determined. Dry-run — warn only (no dump is performed; the operator may
# be inspecting the plan on a host whose client they cannot fix right now).
export PGPASSWORD

_parse_major() {
  local raw="$1" major
  major="$(printf '%s\n' "$raw" | sed -n 's/^[^0-9]*\([0-9][0-9]*\).*/\1/p' | head -n 1)"
  case "$major" in
    ''|*[!0-9]*) printf '' ;;
    *) printf '%s' "$major" ;;
  esac
}

_parse_server_num() {
  local raw="$1" num
  num="$(printf '%s' "$raw" | tr -d '[:space:]')"
  case "$num" in
    ''|*[!0-9]*) printf '0' ;;
    *) printf '%s' "$num" ;;
  esac
}

_is_local_pg_target() {
  case "${PGHOST:-}" in
    ""|localhost|127.0.0.1|::1) ;;
    *) return 1 ;;
  esac
  # Only treat default local PG port (5432 or empty) as eligible for implicit
  # docker-exec fallback in auto mode: an explicit non-5432 port (e.g. an SSH
  # tunnel or test fixture on 127.0.0.1:5433/9) targets a distinct server and
  # must not silently dump $PG_DOCKER_CONTAINER instead.
  case "${PGPORT:-}" in
    ""|5432) return 0 ;;
    *) return 1 ;;
  esac
}

_docker_container_running() {
  command -v docker >/dev/null 2>&1 || return 1
  docker ps --format '{{.Names}}' 2>/dev/null | grep -qxF "$PG_DOCKER_CONTAINER"
}

_probe_host_versions() {
  HOST_CLIENT_MAJOR=""
  HOST_SERVER_NUM=0
  HOST_SERVER_MAJOR=0
  if command -v pg_dump >/dev/null 2>&1; then
    HOST_CLIENT_MAJOR="$(_parse_major "$(pg_dump --version 2>/dev/null || true)")"
  fi
  if command -v psql >/dev/null 2>&1; then
    HOST_SERVER_NUM="$(_parse_server_num "$(psql -X -Atq -h "$PGHOST" -p "$PGPORT" -U "$PGUSER" -d "$PGDATABASE" \
      -c 'SHOW server_version_num' 2>>"$LOG_FILE" || true)")"
    HOST_SERVER_MAJOR=$(( HOST_SERVER_NUM / 10000 ))
  fi
}

_probe_docker_versions() {
  DOCKER_CLIENT_MAJOR=""
  DOCKER_SERVER_NUM=0
  DOCKER_SERVER_MAJOR=0
  DOCKER_CLIENT_MAJOR="$(_parse_major "$(docker exec "$PG_DOCKER_CONTAINER" pg_dump --version 2>/dev/null || true)")"
  DOCKER_SERVER_NUM="$(_parse_server_num "$(docker exec -e PGPASSWORD="$PGPASSWORD" "$PG_DOCKER_CONTAINER" \
    psql -X -Atq -U "$PGUSER" -d "$PGDATABASE" -c 'SHOW server_version_num' 2>>"$LOG_FILE" || true)")"
  DOCKER_SERVER_MAJOR=$(( DOCKER_SERVER_NUM / 10000 ))
}

EXEC_MODE=""
CLIENT_MAJOR=""
SERVER_NUM=0
SERVER_MAJOR=0
DOCKER_UNAVAILABLE_REASON=""

case "$PG_CLIENT_MODE" in
  host)
    EXEC_MODE="host"
    _probe_host_versions
    CLIENT_MAJOR="$HOST_CLIENT_MAJOR"
    SERVER_NUM="$HOST_SERVER_NUM"
    SERVER_MAJOR="$HOST_SERVER_MAJOR"
    ;;
  docker)
    EXEC_MODE="docker"
    if _docker_container_running; then
      _probe_docker_versions
      CLIENT_MAJOR="$DOCKER_CLIENT_MAJOR"
      SERVER_NUM="$DOCKER_SERVER_NUM"
      SERVER_MAJOR="$DOCKER_SERVER_MAJOR"
    else
      DOCKER_UNAVAILABLE_REASON="docker container '${PG_DOCKER_CONTAINER}' is not running or docker CLI unavailable"
    fi
    ;;
  auto)
    _probe_host_versions
    if [ -n "$HOST_CLIENT_MAJOR" ] && [ "$HOST_SERVER_MAJOR" -gt 0 ] \
       && [ "$HOST_CLIENT_MAJOR" -ge "$HOST_SERVER_MAJOR" ]; then
      EXEC_MODE="host"
      CLIENT_MAJOR="$HOST_CLIENT_MAJOR"
      SERVER_NUM="$HOST_SERVER_NUM"
      SERVER_MAJOR="$HOST_SERVER_MAJOR"
    elif _is_local_pg_target && _docker_container_running; then
      if [ -n "$HOST_CLIENT_MAJOR" ] && [ "$HOST_SERVER_MAJOR" -gt 0 ] \
         && [ "$HOST_CLIENT_MAJOR" -lt "$HOST_SERVER_MAJOR" ]; then
        log "host pg_dump ${HOST_CLIENT_MAJOR}.x < server ${HOST_SERVER_MAJOR}.x; falling back to docker container '${PG_DOCKER_CONTAINER}'"
      else
        log "host pg_dump/psql unavailable or unprobeable (client='${HOST_CLIENT_MAJOR:-?}', server_num='${HOST_SERVER_NUM}'); falling back to docker container '${PG_DOCKER_CONTAINER}'"
      fi
      EXEC_MODE="docker"
      _probe_docker_versions
      CLIENT_MAJOR="$DOCKER_CLIENT_MAJOR"
      SERVER_NUM="$DOCKER_SERVER_NUM"
      SERVER_MAJOR="$DOCKER_SERVER_MAJOR"
    else
      EXEC_MODE="host"
      CLIENT_MAJOR="$HOST_CLIENT_MAJOR"
      SERVER_NUM="$HOST_SERVER_NUM"
      SERVER_MAJOR="$HOST_SERVER_MAJOR"
    fi
    ;;
  *)
    log "FAIL: invalid PG_CLIENT_MODE='${PG_CLIENT_MODE}' (expected auto|host|docker)"
    incident "pg-escape-hatch: invalid PG_CLIENT_MODE" \
      "Invalid PG_CLIENT_MODE='${PG_CLIENT_MODE}' (expected auto, host, or docker). No dump attempted. See $LOG_FILE."
    exit 1
    ;;
esac

if [ -z "$CLIENT_MAJOR" ] || [ "$SERVER_MAJOR" -eq 0 ]; then
  if [ "$EXEC_MODE" = "docker" ]; then
    if [ -n "$DOCKER_UNAVAILABLE_REASON" ]; then
      REASON="${DOCKER_UNAVAILABLE_REASON} (client='${CLIENT_MAJOR:-?}', server_num='${SERVER_NUM}')"
    else
      REASON="cannot determine versions in docker container '${PG_DOCKER_CONTAINER}' (client='${CLIENT_MAJOR:-?}', server_num='${SERVER_NUM}')"
    fi
  else
    REASON="cannot determine versions (client='${CLIENT_MAJOR:-?}', server_num='${SERVER_NUM}')"
  fi
  if [ "$DRY_RUN" = 1 ]; then
    log "[dry] WARNING: version guard $REASON — not enforced in dry-run"
  else
    log "FAIL: pg client/server version guard: $REASON"
    incident "pg-escape-hatch: version guard cannot verify client" \
      "pg_dump client/server versions could not be determined ($REASON). No dump attempted. Install/verify postgresql-client (>= server major) on this host or verify container '${PG_DOCKER_CONTAINER}'. See $LOG_FILE."
    exit 1
  fi
elif [ "$CLIENT_MAJOR" -lt "$SERVER_MAJOR" ]; then
  if [ "$EXEC_MODE" = "docker" ]; then
    CLIENT_LABEL="docker:${PG_DOCKER_CONTAINER} pg_dump"
    TARGET_LABEL="${PGDATABASE} (docker:${PG_DOCKER_CONTAINER})"
    REMEDIATION="upgrade container '${PG_DOCKER_CONTAINER}' client or install postgresql-client-${SERVER_MAJOR} on this host"
  else
    CLIENT_LABEL="host pg_dump"
    TARGET_LABEL="${PGDATABASE}@${PGHOST}:${PGPORT}"
    REMEDIATION="install postgresql-client-${SERVER_MAJOR} (or newer) on this host"
  fi
  if [ "$DRY_RUN" = 1 ]; then
    log "[dry] WARNING: pg client/server major skew: ${CLIENT_LABEL} ${CLIENT_MAJOR}.x < server ${SERVER_MAJOR}.x — real runs would fail (restore-incompatible dump risk)"
  else
    log "FAIL: pg client/server major skew: ${CLIENT_LABEL} ${CLIENT_MAJOR}.x < server ${SERVER_MAJOR}.x (${TARGET_LABEL})"
    log "      remediation: ${REMEDIATION}"
    incident "pg-escape-hatch: pg client older than server" \
      "${CLIENT_LABEL} ${CLIENT_MAJOR}.x < server ${SERVER_MAJOR}.x — backup NOT attempted (restore-incompatible dump risk). Remediation: ${REMEDIATION}. See $LOG_FILE."
    exit 1
  fi
else
  if [ "$EXEC_MODE" = "docker" ]; then
    log "pg client ${CLIENT_MAJOR}.x >= server ${SERVER_MAJOR}.x (docker:${PG_DOCKER_CONTAINER}) — version guard ok"
  else
    log "pg client ${CLIENT_MAJOR}.x >= server ${SERVER_MAJOR}.x — version guard ok"
  fi
fi

# ---------------------------------------------------------------- dump -----
OUT="$BACKUP_DIR/nexus__${TS}.dump"
if [ "$DRY_RUN" = 1 ]; then
  if [ "$EXEC_MODE" = "docker" ]; then
    log "[dry] would docker exec ${PG_DOCKER_CONTAINER} pg_dump -Fc ${PGDATABASE} -> $OUT"
    log "[dry] would verify via docker exec -i ${PG_DOCKER_CONTAINER} pg_restore --list, write manifest + stamp"
  else
    log "[dry] would pg_dump -Fc $PGDATABASE@$PGHOST:$PGPORT -> $OUT"
    log "[dry] would verify via pg_restore --list, write manifest + stamp"
  fi
  log "[dry] complete"
  exit 0
fi

START=$(date +%s)
if [ "$EXEC_MODE" = "docker" ]; then
  if ! docker exec -e PGPASSWORD="$PGPASSWORD" "$PG_DOCKER_CONTAINER" \
        pg_dump -U "$PGUSER" -d "$PGDATABASE" --format=custom \
        > "$OUT" 2>>"$LOG_FILE"; then
    log "FAIL: pg_dump pipeline failed (docker:${PG_DOCKER_CONTAINER})"
    rm -f "$OUT"
    incident
    exit 1
  fi
else
  if ! pg_dump -h "$PGHOST" -p "$PGPORT" -U "$PGUSER" -d "$PGDATABASE" \
        --format=custom --file "$OUT" 2>>"$LOG_FILE"; then
    log "FAIL: pg_dump pipeline failed"
    rm -f "$OUT"
    incident
    exit 1
  fi
fi

# ----------------------------------------------------- verification gate ---
# A dump that cannot be read back is not a backup: pg_restore --list must
# parse the archive cleanly.
if [ "$EXEC_MODE" = "docker" ]; then
  if ! docker exec -i "$PG_DOCKER_CONTAINER" pg_restore --list < "$OUT" >/dev/null 2>>"$LOG_FILE"; then
    log "FAIL: pg_restore --list rejected $OUT — archive unreadable (docker:${PG_DOCKER_CONTAINER})"
    rm -f "$OUT"
    incident "pg-escape-hatch: verification FAILED" \
      "pg_restore --list (docker:${PG_DOCKER_CONTAINER}) rejected $OUT after dump; artifact removed. See $LOG_FILE."
    exit 1
  fi
else
  if ! pg_restore --list "$OUT" >/dev/null 2>>"$LOG_FILE"; then
    log "FAIL: pg_restore --list rejected $OUT — archive unreadable"
    rm -f "$OUT"
    incident "pg-escape-hatch: verification FAILED" \
      "pg_restore --list rejected $OUT after dump; artifact removed. See $LOG_FILE."
    exit 1
  fi
fi

SIZE=$(du -h "$OUT" | cut -f1)
log "dumped + verified -> $OUT ($SIZE, $(( $(date +%s) - START ))s, mode=${EXEC_MODE})"

# -------------------------------------------------------------- manifest ---
( cd "$BACKUP_DIR" && sha256sum "$(basename "$OUT")" > "manifest__${TS}.sha256" )
log "manifest written"

# ------------------------------------------------------------- retention ---
PRUNED=$(find "$BACKUP_DIR" -maxdepth 1 -name 'nexus__*.dump' -mtime +"$KEEP_DAYS" -delete -print | wc -l)
log "retention: pruned $PRUNED dump(s) older than ${KEEP_DAYS}d"

# --------------------------------------------------------------- stamp -----
cat > "$BACKUP_DIR/last-backup.json" <<EOF
{
  "last_backup": "$(date -Iseconds)",
  "file": "$(basename "$OUT")",
  "size": "$SIZE",
  "sha256": "$(awk '{print $1}' "$BACKUP_DIR/manifest__${TS}.sha256")",
  "database": "$PGDATABASE",
  "tier": "local-escape-hatch",
  "client_mode": "$EXEC_MODE"
}
EOF
log "=== escape-hatch backup run complete (ok) ==="
exit 0
