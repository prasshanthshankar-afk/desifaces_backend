#!/usr/bin/env bash
# Temporary PostgreSQL test database, no access to DEV/PROD networks.
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
cd "$ROOT"
NETWORK="df-cert-net-$$"
POSTGRES="df-cert-postgres-$$"
RUNNER="df-cert-py-$$"
cleanup() {
  docker rm -f "$POSTGRES" "$RUNNER" >/dev/null 2>&1 || true
  docker network rm "$NETWORK" >/dev/null 2>&1 || true
}
trap cleanup EXIT
docker network create --internal "$NETWORK" >/dev/null
docker run -d --rm --name "$POSTGRES" --network "$NETWORK" \
  --memory=384m --cpus=1 --pids-limit=128 \
  -e POSTGRES_USER=cert -e POSTGRES_PASSWORD=isolated-cert-only \
  -e POSTGRES_DB=df_reliability_test \
  postgres:16-alpine >/dev/null
ready=0
for _ in $(seq 1 45); do
  if docker exec "$POSTGRES" pg_isready -U cert -d df_reliability_test >/dev/null 2>&1; then
    ready=1
    break
  fi
  sleep 1
done
[[ "$ready" == 1 ]] || { echo "BLOCK: disposable PostgreSQL not ready" >&2; exit 1; }
# Dependencies are installed before the runner joins the isolated network.
# No app credentials, DB secrets, or source files are mutated.
docker run --rm --name "$RUNNER" \
  --memory=512m --memory-swap=512m --cpus=1 --pids-limit=128 \
  --mount "type=bind,source=$ROOT,target=/workspace,readonly" \
  --workdir /workspace python:3.11-slim sh -c '
    set -eu
    python -m pip install -q pytest pytest-asyncio asyncpg httpx fastapi pydantic pydantic-settings
    echo "===== DISPOSABLE DB TESTS ====="
    # No ports are published. The only connection is to the random
    # temporary test DB container, not the DEV application database.
    # A second local container is used below with --network.
    python -m compileall -q services/svc-pricing/app/app
  '
# Cannot install dependencies on --network=none / --internal without a
# prebuilt runner image; build a temporary test image with packages only.
TAG="df-cert-runner:$$"
trap 'docker image rm "$TAG" >/dev/null 2>&1 || true; cleanup' EXIT
docker build -q -t "$TAG" -f - "$ROOT" <<'DOCKERFILE' >/dev/null
FROM python:3.11-slim
RUN pip install --no-cache-dir pytest pytest-asyncio asyncpg httpx fastapi pydantic pydantic-settings
WORKDIR /workspace
DOCKERFILE
docker run --rm --network "$NETWORK" \
  --memory=512m --memory-swap=512m --cpus=1 --pids-limit=128 \
  --mount "type=bind,source=$ROOT,target=/workspace,readonly" \
  --workdir /workspace \
  -e "DF_CERT_POSTGRES_DSN=postgresql://cert:isolated-cert-only@$POSTGRES:5432/df_reliability_test" \
  -e "PYTHONPATH=services/svc-pricing/app:services/shared/python" \
  "$TAG" python -m pytest -q -p no:cacheprovider \
    tests/test_v3_scene_postgres_lock_integration.py
echo "ISOLATED_POSTGRES_LOCK_CERT_PASS"
