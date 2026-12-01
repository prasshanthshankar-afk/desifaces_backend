#!/usr/bin/env bash
# DEV ONLY. Guarded one-off recovery of a completed V3 scene after certified deploy.
# Never use in production. Does not build, deploy or enable the recovery endpoint.
set -euo pipefail

STAGE_ID="0a3e18b8-8ee8-4d85-8d52-47372ecda50b"
ORIGINAL_RESERVATION_ID="77122b8a-e65c-4267-b4ca-ee2ac5238f66"
MEDIA_ID="5a9658b4-8ad2-4332-ab38-7b5a71324fb7"
WORKFLOW_ID="fe81500a-3146-4684-8350-525473eac3cf"
PROJECT_ID="5426c9ce-2666-5ec2-a121-7b01f7a2fe8c"
EXPECTED_CREDITS=918
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"

fail() { echo "RECOVERY_BLOCK: $*" >&2; exit 1; }
[[ "$(hostname -s)" == "desifaces-dev" ]] || fail "not on desifaces-dev"
[[ "${DF_DEV_RECOVERY_EXECUTE:-}" == "YES" ]] || fail "requires DF_DEV_RECOVERY_EXECUTE=YES"
DF_DEV_RECOVERY_API_BASE="http://127.0.0.1:18016"
# One-off recovery MUST use the isolated, loopback-only API. Never target
# the normal DEV or production API, even with a valid user token.

command -v curl >/dev/null || fail "curl missing"
command -v python3 >/dev/null || fail "python3 missing"
command -v docker >/dev/null || fail "docker missing"
[[ -f "$ROOT/scripts/ops/dev101-scene-recovery-preflight.sh" ]] || fail "preflight script missing"

# Runtime must explicitly expose ONLY this incident. Check the running container
# (not the caller shell or Git branch).
test "$(docker inspect df-dev101-recovery-api -f '{{.State.Running}}')" = "true" \
  || fail "isolated recovery API is not running"
test "$(docker inspect df-dev101-recovery-api -f '{{.HostConfig.NetworkMode}}')" != "host" \
  || fail "isolated API must not use host networking"
recovery_port="$(docker inspect df-dev101-recovery-api --format '{{(index (index .NetworkSettings.Ports "8006/tcp") 0).HostPort}}')" \
  || fail "isolated API port mapping missing"
test "$recovery_port" = "18016" || fail "isolated API port mismatch"
runtime="$(docker inspect df-dev101-recovery-api --format '{{range .Config.Env}}{{println .}}{{end}}')"
printf '%s\n' "$runtime" | grep -Eq '^DF_V3_EXPIRED_SCENE_RECOVERY_ENABLED=(1|true|yes|on)$' \
  || fail "DEV recovery endpoint not enabled"
printf '%s\n' "$runtime" | grep -Fxq "DF_V3_EXPIRED_SCENE_RECOVERY_STAGE_ID=$STAGE_ID" \
  || fail "incident stage not allowlisted"

curl -fsS --max-time 8 "$DF_DEV_RECOVERY_API_BASE/api/health" >/dev/null \
  || fail "isolated recovery API health failed"
# Automatically disable the sensitive one-off endpoint on *every* exit after
# its health and stage-allowlist checks. Never leave it available following
# an interrupted or rejected recovery.
stop_recovery_api() {
  docker rm -f df-dev101-recovery-api >/dev/null 2>&1 || true
}
trap stop_recovery_api EXIT

echo "===== LIVE DEV READ-ONLY PREFLIGHT ====="
bash "$ROOT/scripts/ops/dev101-scene-recovery-preflight.sh" \
  || fail "preflight failed; credits and video untouched"

echo "===== VERIFY SAVED DEV USER TOKEN ====="
TOKEN_FILE="$HOME/.desifaces-dev-recovery-token"
[[ -f "$TOKEN_FILE" && ! -L "$TOKEN_FILE" ]] || fail "DEV token file missing or symlink"
# Only read a local, owner-only file. The internal Core API validates its JWT
# and returns the authenticated user identity. Never print token or claims.
token="$(python3 - "$TOKEN_FILE" <<'PY'
import json
import os
import pathlib
import stat
import sys
import urllib.request

path = pathlib.Path(sys.argv[1])
mode = path.stat().st_mode
if not stat.S_ISREG(mode) or (mode & 0o077):
    raise SystemExit("RECOVERY_BLOCK: token file permissions too broad")
if path.stat().st_uid != os.getuid():
    raise SystemExit("RECOVERY_BLOCK: token owner mismatch")
token = path.read_text().strip()
if not token or any(c.isspace() for c in token):
    raise SystemExit("RECOVERY_BLOCK: invalid token file contents")
request = urllib.request.Request(
    "http://127.0.0.1:18000/api/auth/me",
    headers={"Authorization": "Bearer " + token},
)
with urllib.request.urlopen(request, timeout=12) as response:
    payload = json.load(response)
user = payload.get("user") or payload
if str(user.get("id") or "") != "9749d12a-221b-4c2c-8eda-ec912985d693":
    raise SystemExit("RECOVERY_BLOCK: token not issued to incident owner")
sys.stdout.write(token)
PY
)" || fail "DEV token validation failed; no recovery submitted"
[[ "$token" =~ ^[A-Za-z0-9_.-]+$ ]] || fail "invalid token format"
echo "INCIDENT_OWNER_AUTHENTICATION=PASS"
echo "===== AUTHENTICATED DEV RECOVERY (ONE SCENE ONLY) ====="
response="$(mktemp)"
cleanup() { rm -f "$response"; unset token; stop_recovery_api; }
trap cleanup EXIT
payload="$(python3 - "$PROJECT_ID" "$WORKFLOW_ID" "$STAGE_ID" "$ORIGINAL_RESERVATION_ID" "$MEDIA_ID" <<'PY'
import json, sys
_, project, workflow, stage, reservation, media = sys.argv
print(json.dumps({"project_id": project, "workflow_id": workflow,
                  "stage_run_id": stage, "original_reservation_id": reservation,
                  "stitched_media_id": media}))
PY
)"

# Send Authorization through curl config on stdin, never in command-line argv.
# Do not print the raw response: it may include internal metadata.
http_code="$(printf 'header = "Authorization: Bearer %s"\n' "$token" \
  | curl --config - -sS -o "$response" -w '%{http_code}' \
      --connect-timeout 10 --max-time 180 \
      -X POST \
      -H 'Content-Type: application/json' \
      --data "$payload" \
      "$DF_DEV_RECOVERY_API_BASE/api/longform/v3/scene-pricing/recover-expired-stitched-scene")"
unset token
[[ "$http_code" == "200" ]] || fail "endpoint HTTP $http_code; inspect DEV server logs, do not retry blindly"
python3 - "$response" <<'PY' || fail "endpoint returned 200 without committed pricing"
import json, sys
with open(sys.argv[1]) as f:
    response = json.load(f)
assert (response.get("pricing") or {}).get("state") == "committed"
PY

echo "===== READ-ONLY POST-SETTLEMENT RECONCILIATION ====="
result="$(docker exec -i desifaces-db sh -c \
  'psql -X -qAt -F "|" -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$POSTGRES_DB"' <<SQL
BEGIN READ ONLY;
WITH ledger AS (
 SELECT count(*) AS debit_count,
        coalesce(sum(credits_delta),0) AS total_delta
 FROM public.pricing_credit_ledger_events
 WHERE user_id='9749d12a-221b-4c2c-8eda-ec912985d693'::uuid
   AND credits_delta<0
   AND idempotency_key LIKE 'consume:svc-fusion-extension:v3-scene:$STAGE_ID:commit:%'
), scene AS (
 SELECT s.state AS stage_state,
        s.metadata_json #>> '{fusion_parent_pricing,state}' AS pricing_state,
        s.metadata_json ->> 'canonical_scene_video_media_id' AS output_media
 FROM public.v3_studio_stage_runs s
 WHERE s.stage_run_id='$STAGE_ID'::uuid
), attempt AS (
 SELECT state,media_id,
        metadata_json->>'stitched_media_id' AS stitched_media_id
 FROM public.v3_studio_stage_attempts
 WHERE stage_run_id='$STAGE_ID'::uuid
 ORDER BY attempt_no DESC LIMIT 1
), review AS (
 SELECT count(*) AS review_count
 FROM public.v3_studio_review_items
 WHERE stage_run_id='$STAGE_ID'::uuid
   AND media_id='$MEDIA_ID'::uuid
   AND decision IN ('pending','approved')
)
SELECT
 coalesce(scene.stage_state,''),
 coalesce(scene.pricing_state,''),
 coalesce(scene.output_media,''),
 coalesce(attempt.state,''),
 coalesce(attempt.media_id::text,''),
 coalesce(ledger.debit_count,0),
 coalesce(ledger.total_delta,0),
 coalesce(review.review_count,0)
FROM ledger CROSS JOIN review
LEFT JOIN scene ON true
LEFT JOIN attempt ON true;
COMMIT;
SQL
)"
echo "$result"
row="$(printf '%s\n' "$result" | grep -E '^(awaiting_review|approved)\|' | head -1 || true)"
[[ -n "$row" ]] || fail "stage did not reach review; DO NOT retry without ledger reconciliation"
IFS='|' read -r stage_state pricing_state output_media attempt_state attempt_media debit_count debit_total review_count <<< "$row"
[[ "$pricing_state" == "committed" ]] || fail "Pricing not committed"
[[ "$output_media" == "$MEDIA_ID" && "$attempt_media" == "$MEDIA_ID" ]] || fail "video identity mismatch"
[[ "$attempt_state" == "succeeded" ]] || fail "attempt not succeeded"
[[ "$debit_count" == "1" && "$debit_total" == "-$EXPECTED_CREDITS" ]] \
  || fail "settlement did not reconcile to one $EXPECTED_CREDITS-credit debit"
[[ "$review_count" == "1" ]] || fail "review item missing/duplicated"
echo "DEV_ONE_TIME_SCENE_RECOVERY=PASS"
echo "===== DISABLE ONE-TIME RECOVERY API ====="
docker rm -f df-dev101-recovery-api >/dev/null || fail "recovery successful but temporary endpoint cleanup failed: stop it manually"
echo "DEV_ONE_TIME_RECOVERY_ENDPOINT=DISABLED"
echo "Original source media preserved. No re-generation was requested."
