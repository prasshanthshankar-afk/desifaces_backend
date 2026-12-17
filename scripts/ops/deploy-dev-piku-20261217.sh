#!/usr/bin/env bash
# DEV-only Piku rollout. No changes to other service containers or data volumes.
set -Eeuo pipefail
umask 077

CANDIDATE_SHA=08b3cba8b5c045e2c5e7090ebe657b8d03372f45
REF=feature/v3-assistant-resilience-20261217
LIVE=df-svc-assistant
NETWORK=df-net
WEB=df-web-dev
STAMP="$(date -u +%Y%m%dT%H%M%SZ)-$$"
CANARY="df-piku-canary-$STAMP"
ROLLBACK="df-svc-assistant-rollback-$STAMP"
TAG="desifaces-svc-assistant:piku-${CANDIDATE_SHA:0:12}"
RECEIPT="$HOME/desifaces-releases/piku-$STAMP"
TEMP_DIR=""
RENAMED=0
COMMITTED=0
OLD_RUNNING=0
OLD_ID=""
OLD_STOPPED=0
CANARY_CREATED=0
NEW_CREATED=0
fail(){ echo "STOP: $*" >&2; exit 1; }
section(){ printf '\n===== %s =====\n' "$*"; }

[[ "$(hostname -s)" == desifaces-dev ]] || fail "DEV host required; no production actions"
command -v git >/dev/null && command -v docker >/dev/null && command -v python3 >/dev/null && command -v flock >/dev/null && command -v timeout >/dev/null && command -v curl >/dev/null || fail "required DEV command missing"
[[ "$(docker info --format '{{.Name}}')" == desifaces-dev ]] || fail "Docker daemon must also be the DEV host"
exec 9>"$HOME/.desifaces-piku-dev-release.lock"
flock -n 9 || fail "another Piku rollout is active"
REPO=""
for candidate in "${PIKU_SOURCE_REPO:-}" "$HOME/workspace/desifaces-runtime" "$HOME/workspace/desifaces_backend" "$HOME/workspace/desifaces-backend" "$PWD"; do
  [[ -n "$candidate" ]] || continue
  if git -C "$candidate" rev-parse --is-inside-work-tree >/dev/null 2>&1; then
    remote="$(git -C "$candidate" remote get-url origin 2>/dev/null || true)"
    if [[ "$remote" == *prasshanthshankar-afk/desifaces_backend* ]]; then REPO="$candidate"; break; fi
  fi
done
[[ -n "$REPO" ]] || fail "backend checkout not found; set PIKU_SOURCE_REPO to its path"
mkdir -p "$RECEIPT"
TEMP_DIR="$(mktemp -d)"
ENV_FILE="$TEMP_DIR/runtime.env"
cleanup(){
  rc=$?
  trap - EXIT
  set +e
  if [[ "$COMMITTED" == 0 && "$RENAMED" == 1 ]]; then
    echo '===== ROLLBACK PIKU ONLY ====='
    if [[ "$NEW_CREATED" == 1 ]]; then docker rm -f "$LIVE" >/dev/null 2>&1; fi
    if docker rename "$ROLLBACK" "$LIVE" >/dev/null 2>&1; then
      if [[ "$OLD_RUNNING" == 1 ]]; then
        docker start "$LIVE" >/dev/null 2>&1 && echo 'ROLLBACK_CONTAINER_RESTORED=PASS' || echo 'ROLLBACK_START_FAILED=MANUAL_CHECK'
      else
        echo 'ROLLBACK_ORIGINAL_STOPPED_STATE_RESTORED=PASS'
      fi
    else
      echo 'ROLLBACK_RENAME_FAILED=MANUAL_CHECK'
    fi
  elif [[ "$COMMITTED" == 0 && "$OLD_STOPPED" == 1 && "$OLD_RUNNING" == 1 ]]; then
    docker start "$LIVE" >/dev/null 2>&1 && echo 'ROLLBACK_CONTAINER_RESTORED=PASS' || echo 'ROLLBACK_START_FAILED=MANUAL_CHECK'
  fi
  if [[ "$CANARY_CREATED" == 1 ]]; then docker rm -f "$CANARY" >/dev/null 2>&1; fi
  [[ -z "$TEMP_DIR" ]] || rm -rf "$TEMP_DIR"
  echo "PRODUCTION_TOUCHED=NO"
  echo "RECEIPT_DIRECTORY=$RECEIPT"
  exit "$rc"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

section "1. VERIFY DEV RUNTIME AND IMMUTABLE SOURCE"
docker inspect "$LIVE" >/dev/null 2>&1 || fail "canonical Piku container missing"
docker inspect "$WEB" >/dev/null 2>&1 || fail "DEV web container missing"
[[ "$(docker inspect -f '{{.State.Running}}' "$WEB")" == true ]] || fail "DEV web not running"
if docker inspect df-v3-svc-assistant >/dev/null 2>&1 && [[ "$(docker inspect -f '{{.State.Running}}' df-v3-svc-assistant)" == true ]]; then
  fail "conflicting legacy Piku container is running"
fi
docker network inspect "$NETWORK" >/dev/null 2>&1 || fail "canonical network missing"
for dep in desifaces-db desifaces-redis; do
  [[ "$(docker inspect -f '{{.State.Running}}' "$dep")" == true ]] || fail "DEV dependency not running: $dep"
done
OLD_ID="$(docker inspect -f '{{.Id}}' "$LIVE")"
OLD_IMAGE="$(docker inspect -f '{{.Image}}' "$LIVE")"
OLD_CANONICAL_TAG="$(docker image inspect desifaces-svc-assistant:latest -f '{{.Id}}' 2>/dev/null || true)"
[[ -z "$OLD_CANONICAL_TAG" || "$OLD_CANONICAL_TAG" == "$OLD_IMAGE" ]] || fail "canonical Assistant image tag is already different from running image; reconcile competing release first"
[[ "$(docker inspect -f '{{.State.Running}}' "$LIVE")" == true ]] && OLD_RUNNING=1
printf 'OLD_CONTAINER=%s\nOLD_IMAGE=%s\nOLD_RUNNING=%s\n' "$OLD_ID" "$OLD_IMAGE" "$OLD_RUNNING"

# Guard against overlapping release changes while building the isolated image.
snapshot(){
  docker ps --format '{{.Names}} {{.ID}}' --no-trunc |
    awk -v a="$LIVE" -v b="$CANARY" '$1!=a && $1!=b' |
    LC_ALL=C sort
}
snapshot > "$RECEIPT/non-piku-before.txt"

# Export the existing configuration only into a private, temporary env file.
# Never print environment values. Stop on a noncanonical deployment rather
# than discarding resource limits, mounts or custom runtime settings.
python3 - "$LIVE" "$ENV_FILE" "$TEMP_DIR/runtime.json" <<'PY'
import json, pathlib, subprocess, sys
from urllib.parse import urlsplit
name, envfile, runtime = sys.argv[1:]
c = json.loads(subprocess.check_output(["docker", "inspect", name]))[0]
h, cfg = c["HostConfig"], c["Config"]
networks = c["NetworkSettings"]["Networks"]
assert set(networks) == {"df-net"}, "noncanonical Piku networks; refusing recreation"
assert not c["Mounts"], "Piku has mounts; refusing recreation"
assert h.get("PortBindings") == {"8012/tcp":[{"HostIp":"127.0.0.1","HostPort":"18012"}]}, "unexpected Piku port contract"
assert not h.get("Privileged") and not h.get("Devices") and not h.get("DeviceRequests"), "unexpected privileged/device configuration"
assert not any(h.get(x) for x in ("Memory","MemorySwap","NanoCpus","CpuQuota","CpusetCpus","PidsLimit","CapAdd","CapDrop","SecurityOpt","ReadonlyRootfs","Ulimits","Tmpfs","ExtraHosts","Dns","DnsSearch","Sysctls","GroupAdd")), "custom Piku runtime constraints require manual review"
assert not cfg.get("User"), "custom Piku user requires manual review"
assert not cfg.get("Entrypoint"), "custom Piku entrypoint requires manual review"
assert cfg.get("Cmd") == ["sh","-lc","uvicorn app.main:app --host 0.0.0.0 --port ${PORT:-8012}"], "unexpected Piku command"
assert not cfg.get("Healthcheck"), "custom Piku healthcheck requires manual review"
assert cfg.get("WorkingDir") == "/app", "unexpected assistant work directory"
assert h.get("NetworkMode") == "df-net", "unexpected Docker network mode"
env={}
for entry in cfg.get("Env",[]):
    key, sep, val = entry.partition("=")
    assert sep and "\n" not in val and "\r" not in val, "nonportable environment value"
    env[key]=val
image=json.loads(subprocess.check_output(["docker","image","inspect",c["Image"]]))[0]
image_env=dict(entry.split("=",1) for entry in image["Config"].get("Env",[]) if "=" in entry)
for key in ("DATABASE_URL","JWT_SECRET","OPENAI_API_KEY"):
    assert env.get(key), f"{key} not configured"
assert urlsplit(env["DATABASE_URL"]).hostname == "desifaces-db", "database URL is not the canonical DEV network database"
assert urlsplit(env.get("REDIS_URL","redis://desifaces-redis:6379/0")).hostname == "desifaces-redis", "Redis URL is not the canonical DEV network Redis"
# Canonical compose already specifies the Director model as fallback when
# the Assistant-specific setting is unset. Reuse that configured default only
# in the missing-model case, and require a real provider canary before cutover.
if not env.get("DF_ASSISTANT_LLM_MODEL"):
    d=json.loads(subprocess.check_output(["docker","inspect","df-svc-director"]))[0]
    director=dict(s.split("=",1) for s in d["Config"]["Env"] if "=" in s)
    model=director.get("DF_DIRECTOR_LLM_MODEL")
    assert model, "assistant and Director model configurations missing"
    env["DF_ASSISTANT_LLM_MODEL"]=model
    print("ASSISTANT_MODEL_SOURCE=CONFIGURED_DIRECTOR_DEFAULT")
else:
    print("ASSISTANT_MODEL_SOURCE=EXISTING_ASSISTANT_CONFIGURATION")
assert env.get("PORT","8012") == "8012", "unexpected assistant internal port"
for key, default in {
    "DF_CORE_BASE_URL":"http://svc-core:8000",
    "DF_DIRECTOR_BASE_URL":"http://svc-director:8011",
    "DF_DASHBOARD_BASE_URL":"http://svc-dashboard:8005",
    "DF_PRICING_BASE_URL":"http://svc-pricing:8009",
}.items():
    assert env.get(key,default).rstrip("/") == default, f"{key} not canonical"
    env.setdefault(key,default)
# Use an explicit non-public host port and the standard network alias.
# Preserve the existing Docker restart policy and supported logging options.
restart=h.get("RestartPolicy") or {}
policy=restart.get("Name") or "no"
if policy == "on-failure" and restart.get("MaximumRetryCount"):
    policy += ":"+str(restart["MaximumRetryCount"])
assert policy.split(":")[0] in {"no","always","unless-stopped","on-failure"}
log=h.get("LogConfig") or {}
labels=cfg.get("Labels") or {}
# Keep meaningful service ownership labels; discard stale compose image/hash
# labels, since the actual candidate image is identified by immutable digest.
kept={k:v for k,v in labels.items() if k not in {"com.docker.compose.config-hash","com.docker.compose.image","org.opencontainers.image.revision"}}
pathlib.Path(runtime).write_text(json.dumps({"restart":policy,"log":log,"labels":kept,"init":bool(h.get("Init")),"stop_timeout":cfg.get("StopTimeout")}))
explicit={k:v for k,v in env.items() if image_env.get(k)!=v or k.startswith("DF_") or k in {"DATABASE_URL","REDIS_URL","JWT_SECRET","JWT_ALG","JWT_ISSUER","JWT_AUDIENCE","OPENAI_API_KEY","PORT"}}
pathlib.Path(envfile).write_text("".join(k+"="+v+"\n" for k,v in explicit.items()))
print("EXISTING_RUNTIME_CONFIGURATION=PASS")
PY

git -C "$REPO" fetch --quiet origin "$REF"
git -C "$REPO" cat-file -e "$CANDIDATE_SHA^{commit}" || fail "certified Git commit missing"
git -C "$REPO" merge-base --is-ancestor "$CANDIDATE_SHA" FETCH_HEAD || fail "certified commit not in fetched branch"
mkdir -p "$TEMP_DIR/source"
git -C "$REPO" archive "$CANDIDATE_SHA" services/svc-assistant services/shared/python/desifaces_shared | tar -x -C "$TEMP_DIR/source"
echo "CERTIFIED_SOURCE_SHA=$CANDIDATE_SHA"

section "2. BUILD PIKU ONLY"
docker build --label "org.opencontainers.image.revision=$CANDIDATE_SHA" \
  --label "org.opencontainers.image.source=https://github.com/prasshanthshankar-afk/desifaces_backend" \
  -f "$TEMP_DIR/source/services/svc-assistant/app/Dockerfile.v3" \
  -t "$TAG" "$TEMP_DIR/source" >"$RECEIPT/build.log" 2>&1 || fail "build failed; inspect private build log on DEV"
NEW_IMAGE="$(docker image inspect "$TAG" -f '{{.Id}}')"
[[ "$(docker image inspect "$NEW_IMAGE" -f '{{index .Config.Labels "org.opencontainers.image.revision"}}')" == "$CANDIDATE_SHA" ]] || fail "candidate image revision mismatch"
echo "CANDIDATE_IMAGE=$NEW_IMAGE"

# Build Docker run options as NUL-separated arguments, not shell code.
mapfile -d '' -t COMMON < <(python3 - "$TEMP_DIR/runtime.json" "$CANDIDATE_SHA" <<'PY'
import json,sys
d=json.load(open(sys.argv[1]))
args=[]
if d["init"]: args.append("--init")
if d["stop_timeout"] is not None: args.extend(["--stop-timeout",str(d["stop_timeout"])])
log=d["log"]
if log.get("Type"):
    args.extend(["--log-driver",log["Type"]])
    for k,v in (log.get("Config") or {}).items(): args.extend(["--log-opt",str(k)+"="+str(v)])
for k,v in d["labels"].items():
    if not k.startswith("com.docker.compose."): args.extend(["--label",k+"="+v])
args.extend(["--label","org.opencontainers.image.revision="+sys.argv[2]])
for a in args: sys.stdout.buffer.write(a.encode()+b"\0")
PY
)
mapfile -d '' -t COMPOSE_LABELS < <(python3 - "$TEMP_DIR/runtime.json" <<'PYLABELS'
import json,sys
for k,v in json.load(open(sys.argv[1]))["labels"].items():
    if k.startswith("com.docker.compose."):
        for item in ("--label",k+"="+v):
            sys.stdout.buffer.write(item.encode()+b"\0")
PYLABELS
)
RESTART="$(python3 -c 'import json,sys;print(json.load(open(sys.argv[1]))["restart"])' "$TEMP_DIR/runtime.json")"

section "3. ISOLATED CANARY (NO ROUTED PORT)"
docker create --name "$CANARY" --network "$NETWORK" --restart no --env-file "$ENV_FILE" "${COMMON[@]}" "$NEW_IMAGE" >/dev/null
CANARY_CREATED=1
docker start "$CANARY" >/dev/null
wait_ready(){
  local container="$1"
  for _ in $(seq 1 40); do
    if docker exec "$container" python -c 'import json,urllib.request; r=urllib.request.urlopen("http://127.0.0.1:8012/api/ready",timeout=3); d=json.load(r); assert r.status==200 and d.get("runtime_ready") and d.get("database_ready") and d.get("llm_configured") and d.get("knowledge_ready")' >/dev/null 2>&1; then
      echo "READY=PASS container=$container"
      return 0
    fi
    sleep 2
  done
  return 1
}
wait_ready "$CANARY" || fail "candidate readiness failed; original Piku untouched"
# This invokes the configured model once using synthetic, non-customer data.
# Print a sanitized failure class/status only, never exception contents.
timeout 65s docker exec -i "$CANARY" python - <<'PY'
import asyncio, sys
from app.llm import AssistantLLM
async def main():
    try:
        llm=AssistantLLM()
        assert llm.configured
        result=await llm.answer(message="Please briefly confirm you can respond as the desifaces assistant.",history=[],context={"surface":"web","screen":"help"},knowledge=[])
        assert result.strip()
        print("LIVE_MODEL_PROVIDER_PROBE=PASS")
    except Exception as exc:
        print("LIVE_MODEL_PROVIDER_PROBE=FAIL type="+type(exc).__name__+" status="+str(getattr(exc,"status_code","unknown")))
        sys.exit(1)
asyncio.run(main())
PY
# DNS and read-only health checks from the actual Assistant container.
timeout 40s docker exec -i "$CANARY" python - <<'PY'
import concurrent.futures, os, sys, urllib.request
from app.config import settings
targets={k:getattr(settings,k) for k in ("DF_CORE_BASE_URL","DF_DIRECTOR_BASE_URL","DF_DASHBOARD_BASE_URL","DF_PRICING_BASE_URL")}
def probe(entry):
    key,url=entry
    try:
        with urllib.request.urlopen(url.rstrip("/")+"/api/health",timeout=5) as r:
            return key,r.status
    except Exception:
        return key,0
with concurrent.futures.ThreadPoolExecutor(max_workers=4) as ex:
    results=list(ex.map(probe, targets.items()))
for key,status in results: print(key+"_HEALTH="+str(status))
if any(code!=200 for _,code in results): sys.exit(1)
PY
docker rm -f "$CANARY" >/dev/null
CANARY_CREATED=0
echo 'ISOLATED_CANARY=PASS'

section "4. GUARDED PIKU-ONLY CUTOVER"
[[ "$(docker inspect -f '{{.Id}}' "$LIVE")" == "$OLD_ID" ]] || fail "Piku changed during build"
snapshot > "$RECEIPT/non-piku-precutover.txt"
cmp -s "$RECEIPT/non-piku-before.txt" "$RECEIPT/non-piku-precutover.txt" || fail "another service changed during build; do not overlap releases"
if [[ "$OLD_RUNNING" == 1 ]]; then docker stop -t 20 "$LIVE" >/dev/null; OLD_STOPPED=1; fi
docker rename "$LIVE" "$ROLLBACK"
RENAMED=1
docker create --name "$LIVE" --network "$NETWORK" --network-alias svc-assistant \
  --env-file "$ENV_FILE" --restart "$RESTART" -p 127.0.0.1:18012:8012 \
  "${COMMON[@]}" "${COMPOSE_LABELS[@]}" "$NEW_IMAGE" >/dev/null
NEW_CREATED=1
docker start "$LIVE" >/dev/null
wait_ready "$LIVE" || fail "new Piku readiness failed"
[[ "$(docker inspect -f '{{.Image}}' "$LIVE")" == "$NEW_IMAGE" ]] || fail "live image differs from certified candidate"

section "5. VERIFY WEB ROUTING AND AUTHENTICATION BOUNDARY"
timeout 30s docker exec -i "$WEB" node - <<'NODE'
(async () => {
  const base = process.env.ASSISTANT_BASE_URL?.replace(/\/+$/, "");
  if (!base) throw new Error("ASSISTANT_BASE_URL_MISSING");
  const ready = await fetch(base+"/api/ready", {signal:AbortSignal.timeout(5000)});
  const body = await ready.json();
  if (!ready.ok || body.runtime_ready!==true || body.database_ready!==true) throw new Error("PIKU_WEB_READY_FAILED");
  const auth = await fetch(base+"/api/assistant/chat",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({message:"Synthetic unauthenticated certification",context:{surface:"web",screen:"dashboard"}}),signal:AbortSignal.timeout(5000)});
  if (auth.status!==401) throw new Error("AUTH_BOUNDARY_HTTP_"+auth.status);
  console.log("WEB_TO_PIKU_ROUTE=PASS");
  console.log("UNAUTHENTICATED_CHAT_REJECTED=PASS");
})().catch(e=>{console.error(e.message);process.exit(1)});
NODE
code="$(curl -s -o /dev/null -w '%{http_code}' --connect-timeout 2 --max-time 5 http://127.0.0.1:18012/api/ready)"
[[ "$code" == 200 ]] || fail "host readiness endpoint failed"
snapshot > "$RECEIPT/non-piku-after.txt"
cmp -s "$RECEIPT/non-piku-before.txt" "$RECEIPT/non-piku-after.txt" || fail "other running service identity changed; refusing certification"
[[ "$(docker inspect -f '{{.RestartCount}}' "$LIVE")" == 0 ]] || fail "new Assistant restarted during certification"
# Update the canonical Assistant image tag only after all live gates passed.
# This does not alter any running container's image.
docker tag "$NEW_IMAGE" desifaces-svc-assistant:latest
COMMITTED=1
printf 'SOURCE_SHA=%s\nIMAGE=%s\nROLLBACK_CONTAINER=%s\nDEV_RUNTIME_ACTIVATED=PASS\nAUTHENTICATED_CUSTOMER_ACCEPTANCE=PENDING\n' "$CANDIDATE_SHA" "$NEW_IMAGE" "$ROLLBACK" | tee "$RECEIPT/activation.txt"
echo 'OTHER_RUNNING_CONTAINERS_UNCHANGED=PASS'
echo 'ROLLBACK_CONTAINER_RETAINED=STOPPED_UNTIL_CUSTOMER_ACCEPTANCE'
echo 'DEV_PIKU_RUNTIME_ACTIVATION=PASS'
echo 'NOTE: authenticate in DEV and verify customer data before production promotion.'
