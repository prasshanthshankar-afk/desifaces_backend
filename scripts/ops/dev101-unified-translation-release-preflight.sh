#!/usr/bin/env bash
# Strict, read-only DEV preflight for unified translation engine.
# It never deploys, runs a migration, restarts containers or displays secrets.
set -Eeuo pipefail

fail(){ echo "PRECHECK_BLOCKED=$*" >&2; exit 1; }
status(){ printf '%s=%s\n' "$1" "$2"; }
test "$(hostname -s)" = "desifaces-dev" || fail wrong_host
BACKEND_REPO="${BACKEND_REPO:-/tmp/desifaces-reliability-cert/source}"
PINNED_BACKEND_SHA="${PINNED_BACKEND_SHA:-36efc671b0a04b0bf734ea5534f6162171fda64b}"
git -C "$BACKEND_REPO" rev-parse --is-inside-work-tree >/dev/null 2>&1 || fail missing_backend_source_checkout
git -C "$BACKEND_REPO" cat-file -e "$PINNED_BACKEND_SHA^{commit}" 2>/dev/null || fail missing_pinned_source_revision

echo "===== UNIFIED TRANSLATION DEV RELEASE PRE-FLIGHT ====="
status DEV_HOST "PASS"
status SOURCE_SHA "$PINNED_BACKEND_SHA"
status PRODUCTION_TOUCHED "NO"
status LIVE_DB_CHANGES "NO"
status LIVE_CONTAINER_CHANGES "NO"

for c in df-svc-audio df-svc-director df-web-dev desifaces-db; do
  docker inspect "$c" >/dev/null 2>&1 || fail "missing_container:$c"
  running="$(docker inspect "$c" --format '{{.State.Running}}')"
  test "$running" = true || fail "container_not_running:$c"
  echo "CONTAINER_RUNNING=$c"
done
docker network inspect df-net >/dev/null 2>&1 || fail missing_df_net
for c in df-svc-audio df-svc-director df-web-dev; do
  connected="$(docker inspect "$c" --format '{{with index .NetworkSettings.Networks "df-net"}}true{{else}}false{{end}}')"
  test "$connected" = true || fail "network_isolation:$c"
done
status CANONICAL_DEV_NETWORK PASS

# Confirm the existing live Audio runtime actually corresponds to the
# repository base that the candidate modifies. If not, do not redeploy an
# unknown/source-incompatible image, even if GitHub's CI is green.
for pair in \
 "services/svc-audio/app/app/api/routes/dev101_translation_preview.py:/app/app/api/routes/dev101_translation_preview.py" \
 "services/svc-audio/app/app/services/dev101_natural_speech.py:/app/app/services/dev101_natural_speech.py" \
 "services/svc-audio/app/app/services/dev101_translation_quality_gate.py:/app/app/services/dev101_translation_quality_gate.py"; do
   source_path="${pair%%:*}"
   runtime_path="${pair#*:}"
   baseline="$(git -C "$BACKEND_REPO" show "464f0cd6ae8408550b088b1eede634d33ba81769:$source_path" | sha256sum | cut -d' ' -f1)" || fail missing_base_audio_source
   deployed="$(docker exec df-svc-audio sha256sum "$runtime_path" | cut -d' ' -f1)" || fail missing_audio_runtime_file
   test "$baseline" = "$deployed" || fail "audio_source_drift:$source_path"
done
status AUDIO_SOURCE_TO_DEPLOYED_BASE PASS

# The Director authorization route requires the actual user JWT, but the
# health probe must be authenticated neither by an invented token nor by a
# privileged service token.
port="$(docker exec df-svc-director sh -c 'printf "%s" "${PORT:-8011}"')"
case "$port" in ''|*[!0-9]*) fail invalid_director_port ;; esac
test "$port" -gt 0 && test "$port" -lt 65536 || fail invalid_director_port
director_url="http://df-svc-director:$port"
status DIRECTOR_INTERNAL_URL "$director_url"
http="$(docker exec df-svc-audio sh -c 'curl -sS --max-time 8 -o /dev/null -w "%{http_code}" "$1/api/health"' sh "$director_url" 2>/dev/null || true)"
test "$http" = 200 || fail "director_unreachable_from_audio:$http"
status AUDIO_TO_DIRECTOR_HTTP "200"

# An unauthenticated route probe demonstrates that the expected endpoint is
# registered without exposing or inventing an actual user's credentials.
auth_http="$(docker exec df-svc-audio sh -c 'curl -sS --max-time 8 -o /dev/null -w "%{http_code}" "$1/api/director/runs/00000000-0000-4000-8000-000000000000"' sh "$director_url" 2>/dev/null || true)"
test "$auth_http" = 401 || fail "director_auth_route_unexpected:$auth_http"
status DIRECTOR_AUTH_BOUNDARY "HTTP_401"

# No environment variable contents or private keys are printed.
docker exec df-svc-audio sh -c '
  test -n "${DATABASE_URL:-}" &&
  test -n "${JWT_SECRET:-}" &&
  case "${DF_RUNTIME_ENV:-}" in dev|development) true;; *) false;; esac
' || fail audio_required_env_absent
status AUDIO_DEV_AUTH_DB_ENV PASS

# Verify database compatibility without migration or backup writes.
docker exec -i desifaces-db sh -c 'psql -X -U "$POSTGRES_USER" -d "$POSTGRES_DB" -v ON_ERROR_STOP=1 -At' <<'SQL' >/dev/null
BEGIN READ ONLY;
SELECT 1 FROM core.users LIMIT 1;
SELECT 1 FROM public.v3_director_runs LIMIT 1;
COMMIT;
SQL
status DEV_DATABASE_READONLY PASS

# Existing Audio and Web services remain live. Nothing in this script
# enables the new worker, changes routes, or exposes a new API.
status DEV_SCHEMA_MIGRATION PENDING
status DEV_AUDIO_CANDIDATE PENDING
status DEV_WEB_CANDIDATE PENDING
status DEV_WORKER_CANARY PENDING
status RELEASE_PREFLIGHT PASS
