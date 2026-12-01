#!/usr/bin/env bash
# DEV-only read-only release pulse. NOT a substitute for fresh end-to-end video
# generation, credit-lot reconciliation or production rollback certification.
set -Eeuo pipefail
if [[ "$(hostname -s)" != "desifaces-dev" ]]; then
  echo "BLOCK: this script is DEV-host-only"; exit 2
fi
command -v docker >/dev/null
command -v curl >/dev/null
echo "===== DEV101 READ-ONLY RELEASE PULSE ====="
echo "CHECK=api_health"
for spec in "Pricing:18009" "Fusion:18006"; do
  label="${spec%%:*}"; port="${spec##*:}"
  result="$(curl --noproxy '*' --silent --output /dev/null --write-out '%{http_code}' \
    --connect-timeout 2 --max-time 6 "http://127.0.0.1:$port/api/health" || true)"
  [[ "$result" == "200" ]] || { echo "BLOCK: $label HTTP $result"; exit 1; }
  echo "$label=HTTP_200"
done

echo "CHECK=container_versions"
pricing_image='df-dev101-pricing-cert:80ffab74c2940867c6e2eb1d3a041ead571eaaaa'
fusion_image='df-dev101-fusion-cert:80ffab74c2940867c6e2eb1d3a041ead571eaaaa'
check_image() {
  local name="$1" expected="$2" actual status
  actual="$(docker inspect "$name" --format '{{.Config.Image}}')" || exit 1
  status="$(docker inspect "$name" --format '{{.State.Running}}')" || exit 1
  [[ "$actual" == "$expected" && "$status" == "true" ]] || {
    echo "BLOCK: $name image/running mismatch"; exit 1;
  }
  echo "$name=EXPECTED_IMAGE_RUNNING"
}
check_image df-svc-pricing "$pricing_image"
check_image df-svc-pricing-reservation-expirer "$pricing_image"
check_image df-svc-fusion-extension "$fusion_image"
check_image df-svc-fusion-extension-stitch-worker "$fusion_image"

echo "CHECK=incident_recovery_endpoint_disabled"
if docker container inspect df-dev101-recovery-api >/dev/null 2>&1; then
  [[ "$(docker inspect df-dev101-recovery-api -f '{{.State.Running}}')" != "true" ]] || {
    echo "BLOCK: temporary one-off recovery API still running"; exit 1;
  }
fi
flag="$(docker inspect df-svc-fusion-extension --format '{{range .Config.Env}}{{println .}}{{end}}' \
  | grep '^DF_V3_EXPIRED_SCENE_RECOVERY_ENABLED=' || true)"
[[ ! "$flag" =~ =(1|true|yes|on)$ ]] || {
  echo "BLOCK: permanent API recovery toggle enabled"; exit 1;
}
echo "INCIDENT_ONLY_RECOVERY_ENDPOINT=DISABLED"

echo "CHECK=coordinator_enabled"
coord="$(docker inspect df-svc-fusion-extension-stitch-worker \
  --format '{{range .Config.Env}}{{println .}}{{end}}' \
  | grep '^DF_V3_SCENE_COORDINATOR_ENABLED=' || true)"
[[ "$coord" =~ =(1|true|yes|on)$ ]] || {
  echo "BLOCK: coordinator is disabled"; exit 1;
}
[[ "$(docker inspect df-svc-fusion-extension-stitch-worker --format '{{.RestartCount}}')" == "0" ]] \
  || { echo "BLOCK: coordinator worker restarted"; exit 1; }
echo "COORDINATOR=ENABLED_RUNNING"

echo "CHECK=incident_settlement_readonly"
sql_result="$(docker exec -i desifaces-db sh -c \
  'exec psql -X -qAt -F "|" -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$POSTGRES_DB"' <<'SQL'
BEGIN READ ONLY;
WITH stage AS (
  SELECT s.state, s.metadata_json #>> '{fusion_parent_pricing,state}' AS pricing,
    s.metadata_json->>'canonical_scene_video_media_id' AS media_id,
    w.owner_user_id
  FROM public.v3_studio_stage_runs s
  JOIN public.v3_studio_workflows w ON w.workflow_id=s.workflow_id
  WHERE s.stage_run_id='0a3e18b8-8ee8-4d85-8d52-47372ecda50b'::uuid
),
attempt AS (
 SELECT a.state,a.media_id,a.metadata_json->>'stitched_media_id' AS stitched
 FROM public.v3_studio_stage_attempts a
 WHERE a.stage_run_id='0a3e18b8-8ee8-4d85-8d52-47372ecda50b'::uuid
 ORDER BY a.attempt_no DESC LIMIT 1
),
ledger AS (
 SELECT count(*) AS n, coalesce(sum(credits_delta),0) AS charged
 FROM public.pricing_credit_ledger_events
 WHERE user_id='9749d12a-221b-4c2c-8eda-ec912985d693'::uuid
   AND credits_delta<0
   AND idempotency_key LIKE
     'consume:svc-fusion-extension:v3-scene:0a3e18b8-8ee8-4d85-8d52-47372ecda50b:commit:%'
),
review AS (
 SELECT count(*) AS n FROM public.v3_studio_review_items
 WHERE stage_run_id='0a3e18b8-8ee8-4d85-8d52-47372ecda50b'::uuid
   AND media_id='5a9658b4-8ad2-4332-ab38-7b5a71324fb7'::uuid
   AND decision IN ('pending','approved')
)
SELECT CASE
 WHEN stage.state <> 'awaiting_review' THEN 'BLOCK:stage'
 WHEN stage.pricing <> 'committed' THEN 'BLOCK:pricing'
 WHEN stage.media_id <> '5a9658b4-8ad2-4332-ab38-7b5a71324fb7' THEN 'BLOCK:media'
 WHEN stage.owner_user_id <> '9749d12a-221b-4c2c-8eda-ec912985d693'::uuid THEN 'BLOCK:owner'
 WHEN attempt.state <> 'succeeded' OR attempt.media_id <> '5a9658b4-8ad2-4332-ab38-7b5a71324fb7'::uuid OR attempt.stitched <> '5a9658b4-8ad2-4332-ab38-7b5a71324fb7' THEN 'BLOCK:attempt'
 WHEN ledger.n<>1 OR ledger.charged<>-918 THEN 'BLOCK:ledger'
 WHEN review.n<>1 THEN 'BLOCK:review'
 WHEN NOT EXISTS(SELECT 1 FROM public.media_assets m WHERE m.id='5a9658b4-8ad2-4332-ab38-7b5a71324fb7'::uuid AND m.lifecycle_state='active') THEN 'BLOCK:media_inactive'
 WHEN NOT EXISTS(SELECT 1 FROM public.pricing_credit_reservations r WHERE r.id='77122b8a-e65c-4267-b4ca-ee2ac5238f66'::uuid AND r.status='released' AND r.funding_summary_json->>'released_reason'='expired') THEN 'BLOCK:original_hold'
 ELSE 'RECOVERED_SCENE_LEDGER_REVIEW=PASS'
 END
 FROM stage CROSS JOIN attempt CROSS JOIN ledger CROSS JOIN review;
COMMIT;
SQL
)" || { echo "BLOCK: read-only SQL failed"; exit 1; }
printf '%s\n' "$sql_result"
grep -Fxq 'RECOVERED_SCENE_LEDGER_REVIEW=PASS' <<< "$sql_result" || {
  echo "BLOCK: incident financial/review evidence changed"; exit 1;
}
echo "===== READ_ONLY_RELEASE_PULSE=PASS ====="
echo "NOT_CERTIFIED: purchased-credit lot allocation reconciliation"
echo "NOT_CERTIFIED: fresh video whose processing exceeds 15 minutes, with successful lease renewals and review"
echo "NOT_CERTIFIED: Face, Audio, Group Photo, locale and mobile/web regression"
echo "NOT_CERTIFIED: PROD backup, runtime compatibility and rollback"
