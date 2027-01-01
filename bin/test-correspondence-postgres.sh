#!/usr/bin/env bash
# Local integration suite. Only runs against a disposable loopback Docker database.
set -euo pipefail
cd "$(dirname "$0")/.."
export POSTGRES_PASSWORD="$(python3 -c 'import secrets;print(secrets.token_hex(24))')"
export CORRESPONDENCE_TEST_PASSWORD="$(python3 -c 'import secrets;print(secrets.token_hex(24))')"
cid=$(docker run --pull never --rm -d --tmpfs /var/lib/postgresql/data -e POSTGRES_PASSWORD \
  -p 127.0.0.1::5432 postgres:17)
trap 'docker rm -f "$cid" >/dev/null 2>&1 || true' EXIT
export CORRESPONDENCE_TEST_PORT="$(docker port "$cid" 5432/tcp | sed -n 's/^127\.0\.0\.1://p')"
[[ "$CORRESPONDENCE_TEST_PORT" =~ ^[0-9]+$ ]]
for i in {1..40}; do
  if docker exec "$cid" pg_isready -h 127.0.0.1 -U postgres -q; then break; fi
  sleep 1
done
{
  printf "CREATE ROLE gestalt_app LOGIN PASSWORD '%s';\n" "$CORRESPONDENCE_TEST_PASSWORD"
  cat sql/V250__titanium_correspondence_durable_schema.sql
  cat sql/V251__correspondence_jvm_store.sql
  cat sql/V251__correspondence_jvm_store.sql
} | docker exec -i "$cid" psql -Xq -v ON_ERROR_STOP=1 -U postgres
unset POSTGRES_PASSWORD
mvn -o -B -f jvm/spring/nexus-core/pom.xml -pl nexus-core-correspondence -am \
  -Dtest=CorrespondencePostgresIT -Dsurefire.failIfNoSpecifiedTests=false test
