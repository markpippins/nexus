#!/usr/bin/env bash
# From nexus-core-harness run ./test-admission-postgres.sh with Java 21,
# cached Maven dependencies, local Docker and an already cached postgres:17 image.
# The same four contention tests run against H2 by default with mvn test.
set -euo pipefail
cd "$(dirname "$0")"

docker_local() { docker --host unix:///var/run/docker.sock "$@"; }
POSTGRES_USER="harness_$(openssl rand -hex 12)"
POSTGRES_PASSWORD=$(openssl rand -hex 24)
export POSTGRES_USER POSTGRES_PASSWORD
cid=$(docker_local run --pull=never --rm -d --tmpfs /var/lib/postgresql/data:rw \
    -e POSTGRES_USER -e POSTGRES_PASSWORD -p 127.0.0.1::5432 postgres:17)
trap 'docker_local stop --time 3 "$cid" >/dev/null' EXIT

address=$(docker_local port "$cid" 5432/tcp)
[[ "$address" =~ ^127\.0\.0\.1:([0-9]+)$ ]]
port=${BASH_REMATCH[1]}
for attempt in {1..30}; do
    if docker_local exec "$cid" pg_isready -q -h 127.0.0.1 -U "$POSTGRES_USER"; then break; fi
    if (( attempt == 30 )); then echo "Disposable PostgreSQL did not start" >&2; exit 1; fi
    sleep 1
done

docker_local exec "$cid" psql -X -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -c '
    CREATE SCHEMA one_slot_false;
    CREATE SCHEMA one_slot_true;
    CREATE SCHEMA stale_grant_false;
    CREATE SCHEMA stale_grant_true;
    SELECT version();'
mvn -o -B -Dharness.test.postgresPort="$port" \
    '-Dtest=HarnessAdmissionServiceTest#independentWorkersShareOneSlotAndReconcileRetries+expiredOrReassignedLeaseWhileWaitingDeniesWithoutDebit' test
