#!/usr/bin/env bash
# DEV-only Piku rollout. No changes to other service containers or data volumes.
set -Eeuo pipefail
umask 077

CANDIDATE_SHA=927f00ecf99ef21e5e690fd27abb278a9719f278
EXPECTED_BASE_IMAGE=sha256:1e8917bb0a40780b60e9e1bd846ab47d789a378fd88bced812800409fee2465f
CERTIFIED_PREVIOUS_SHA=9520498a5764c014c3b53393643e6afb1946eecb
CERTIFIED_INTERMEDIATE_SHA=cbc83ac257405b84db9010a4c280f09ffa35259b
ALREADY_TARGET=0
EQUIVALENT_SHA=""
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
OLD_NAME=""
OLD_ID=""
BOOTSTRAP=0
WEB_ALIAS=""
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
  if [[ "$COMMITTED" == 0 && "$NEW_CREATED" == 1 ]]; then
    docker rm -f "$LIVE" >/dev/null 2>&1
    if [[ "$BOOTSTRAP" == 1 ]]; then echo 'FAILED_BOOTSTRAP_CANDIDATE_REMOVED=PASS'; fi
  fi
  if [[ "$COMMITTED" == 0 && "$RENAMED" == 1 ]]; then
    echo '===== ROLLBACK PIKU ONLY ====='
    if docker rename "$ROLLBACK" "$OLD_NAME" >/dev/null 2>&1; then
      if [[ "$OLD_RUNNING" == 1 ]]; then
        docker start "$OLD_NAME" >/dev/null 2>&1 && echo 'ROLLBACK_CONTAINER_RESTORED=PASS' || echo 'ROLLBACK_START_FAILED=MANUAL_CHECK'
      else
        echo 'ROLLBACK_ORIGINAL_STOPPED_STATE_RESTORED=PASS'
      fi
    else
      echo 'ROLLBACK_RENAME_FAILED=MANUAL_CHECK'
    fi
  elif [[ "$COMMITTED" == 0 && "$OLD_STOPPED" == 1 && "$OLD_RUNNING" == 1 ]]; then
    docker start "$OLD_NAME" >/dev/null 2>&1 && echo 'ROLLBACK_CONTAINER_RESTORED=PASS' || echo 'ROLLBACK_START_FAILED=MANUAL_CHECK'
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
docker inspect "$WEB" >/dev/null 2>&1 || fail "DEV web container missing"
[[ "$(docker inspect -f '{{.State.Running}}' "$WEB")" == true ]] || fail "DEV web not running"
docker network inspect "$NETWORK" >/dev/null 2>&1 || fail "canonical network missing"
for dep in desifaces-db desifaces-redis df-svc-core df-svc-director df-svc-dashboard df-svc-pricing; do
  [[ "$(docker inspect -f '{{.State.Running}}' "$dep")" == true ]] || fail "DEV dependency not running: $dep"
done
if docker inspect "$LIVE" >/dev/null 2>&1; then
  OLD_NAME="$LIVE"
  if docker inspect df-v3-svc-assistant >/dev/null 2>&1 && [[ "$(docker inspect -f '{{.State.Running}}' df-v3-svc-assistant)" == true ]]; then
    fail "both canonical and legacy Piku containers exist and legacy is running"
  fi
elif docker inspect df-v3-svc-assistant >/dev/null 2>&1; then
  OLD_NAME=df-v3-svc-assistant
  echo 'PIKU_RUNTIME_MODE=LEGACY_TO_CANONICAL'
else
  BOOTSTRAP=1
  echo 'PIKU_RUNTIME_MODE=INITIAL_INSTALL'
fi
[[ "$BOOTSTRAP" == 0 && "$OLD_NAME" == "$LIVE" ]] || fail "certified DEV Piku baseline missing"
OLD_CANONICAL_TAG="$(docker image inspect desifaces-svc-assistant:latest -f '{{.Id}}' 2>/dev/null || true)"
if [[ "$BOOTSTRAP" == 0 ]]; then
  OLD_ID="$(docker inspect -f '{{.Id}}' "$OLD_NAME")"
  OLD_IMAGE="$(docker inspect -f '{{.Image}}' "$OLD_NAME")"
  [[ "$(docker inspect -f '{{.State.Running}}' "$OLD_NAME")" == true ]] && OLD_RUNNING=1
  LIVE_REVISION="$(docker image inspect "$OLD_IMAGE" -f '{{index .Config.Labels "org.opencontainers.image.revision"}}' 2>/dev/null || true)"
  [[ "$LIVE_REVISION" =~ ^[a-f0-9]{40}$ ]] || LIVE_REVISION=UNLABELED_OR_INVALID
  printf 'OLD_CONTAINER=%s\nOLD_IMAGE=%s\nOLD_RUNNING=%s\nLIVE_IMAGE_SOURCE_REVISION=%s\nCANONICAL_ASSISTANT_TAG_IMAGE=%s\n' "$OLD_ID" "$OLD_IMAGE" "$OLD_RUNNING" "$LIVE_REVISION" "${OLD_CANONICAL_TAG:-ABSENT}" | tee "$RECEIPT/observed-baseline.txt"
  [[ "$OLD_RUNNING" == 1 ]] || fail "canonical Piku exists but is not running; inspect before replacing"
else
  echo 'PREVIOUS_ASSISTANT_CONTAINER=ABSENT'
fi
# Verify DNS aliases and the web route before creating anything. No secrets
# or full Docker configuration are printed.
WEB_ALIAS="$(python3 - "$WEB" "$OLD_NAME" <<'PYROUTE'
import json, subprocess, sys
from urllib.parse import urlsplit
web, old = sys.argv[1:]
w=json.loads(subprocess.check_output(["docker","inspect",web]))[0]
env=dict(x.split("=",1) for x in w["Config"]["Env"] if "=" in x)
url=urlsplit(env.get("ASSISTANT_BASE_URL",""))
assert url.scheme=="http" and url.hostname in {"svc-assistant","df-svc-assistant","df-v3-svc-assistant"} and url.port==8012 and not url.username and not url.password and url.path in {"","/"} and not url.query and not url.fragment, "unexpected DEV web Assistant route"
ids=subprocess.check_output(["docker","ps","-q"],text=True).split()
if ids:
    for c in json.loads(subprocess.check_output(["docker","inspect",*ids])):
        name=c.get("Name","").lstrip("/")
        if name==old: continue
        aliases=set((c.get("NetworkSettings",{}).get("Networks",{}).get("df-net") or {}).get("Aliases") or [])
        assert not aliases.intersection({"svc-assistant","df-svc-assistant","df-v3-svc-assistant"}), "another running container owns a Piku DNS alias"
        assert not ("assistant" in name.lower() or "piku" in name.lower()), "unrecognized running Piku container; refusing duplicate"
print(url.hostname)
PYROUTE
)"
echo "DEV_WEB_ASSISTANT_ALIAS=$WEB_ALIAS"
if [[ "$OLD_RUNNING" == 0 ]]; then
  python3 - <<'PYPORT'
import socket
with socket.socket() as sock:
    sock.bind(("127.0.0.1",18012))
print("PIKU_HOST_PORT_AVAILABLE=PASS")
PYPORT
fi

# Guard against overlapping release changes while building the isolated image.
snapshot(){
  docker ps --format '{{.Names}} {{.ID}}' --no-trunc |
    awk -v a="$LIVE" -v b="$CANARY" -v c="$OLD_NAME" '$1!=a && $1!=b && $1!=c' |
    LC_ALL=C sort
}
snapshot > "$RECEIPT/non-piku-before.txt"

# Export the existing configuration only into a private, temporary env file.
# Never print environment values. Stop on a noncanonical deployment rather
# than discarding resource limits, mounts or custom runtime settings.
if [[ "$BOOTSTRAP" == 1 ]]; then
python3 - "$ENV_FILE" "$TEMP_DIR/runtime.json" <<'PYBOOTSTRAP'
import json, pathlib, subprocess, sys
from urllib.parse import urlsplit
envfile,runtime=sys.argv[1:]
def service(name):
    c=json.loads(subprocess.check_output(["docker","inspect",name]))[0]
    assert c["State"]["Running"], f"{name} is not running"
    assert "df-net" in c["NetworkSettings"]["Networks"], f"{name} is not on DEV network"
    return dict(v.split("=",1) for v in c["Config"]["Env"] if "=" in v)
core=service("df-svc-core")
director=service("df-svc-director")
# Same config contract as the certified Compose assistant stanza. Only the
# explicit whitelist is transferred internally; never print values.
assert director.get("DATABASE_URL") and core.get("DATABASE_URL"), "DEV database configuration missing"
d_url=urlsplit(director["DATABASE_URL"])
c_url=urlsplit(core["DATABASE_URL"])
assert d_url.hostname==c_url.hostname=="desifaces-db" and d_url.path==c_url.path, "Core and Director must use the same canonical DEV database"
assert core.get("JWT_SECRET") and director.get("JWT_SECRET")==core["JWT_SECRET"], "Core and Director JWT configuration differs"
assert director.get("OPENAI_API_KEY"), "configured DEV model provider credential missing"
env={"DATABASE_URL":director["DATABASE_URL"],"JWT_SECRET":core["JWT_SECRET"],
     "REDIS_URL":core.get("REDIS_URL") or "redis://desifaces-redis:6379/0",
     "OPENAI_API_KEY":director["OPENAI_API_KEY"]}
assert urlsplit(env["REDIS_URL"]).hostname=="desifaces-redis", "Redis must use canonical DEV network"
for key,default in {"JWT_ALG":"HS256","JWT_ISSUER":"desifaces","JWT_AUDIENCE":"desifaces_clients"}.items():
    env[key]=core.get(key) or default
    assert (director.get(key) or default)==env[key], f"Core and Director {key} differs"
# Core's inherited DEV env may have Assistant-specific options. Use the
# canonical existing Director-model default if absent, as in docker-compose.
for key in ("DF_ASSISTANT_LLM_MODEL","DF_ASSISTANT_EMBEDDING_MODEL","DF_ASSISTANT_DISPLAY_NAME",
            "DF_ASSISTANT_SESSION_TTL_SECONDS","DF_ASSISTANT_MAX_HISTORY_MESSAGES","DF_ASSISTANT_RAG_TOP_K",
            "DF_ASSISTANT_HTTP_TIMEOUT_SECONDS"):
    if core.get(key): env[key]=core[key]
if not env.get("DF_ASSISTANT_LLM_MODEL"):
    env["DF_ASSISTANT_LLM_MODEL"]=director.get("DF_DIRECTOR_LLM_MODEL","")
    print("ASSISTANT_MODEL_SOURCE=CONFIGURED_DIRECTOR_DEFAULT")
else:
    print("ASSISTANT_MODEL_SOURCE=EXISTING_DEV_ASSISTANT_CONFIGURATION")
assert env["DF_ASSISTANT_LLM_MODEL"], "assistant and Director model configurations missing"
env.update({"PORT":"8012","DF_CORE_BASE_URL":"http://svc-core:8000",
            "DF_DIRECTOR_BASE_URL":"http://svc-director:8011","DF_DASHBOARD_BASE_URL":"http://svc-dashboard:8005",
            "DF_PRICING_BASE_URL":"http://svc-pricing:8009"})
for k,v in env.items():
    assert "\n" not in v and "\r" not in v, f"nonportable environment value: {k}"
pathlib.Path(envfile).write_text("".join(k+"="+v+"\n" for k,v in env.items()))
pathlib.Path(runtime).write_text(json.dumps({"restart":"unless-stopped","log":{"Type":"json-file","Config":{"max-size":"10m","max-file":"3"}},"labels":{},"init":True,"stop_timeout":20}))
print("CANONICAL_DEV_BOOTSTRAP_CONFIGURATION=PASS")
PYBOOTSTRAP
else
python3 - "$OLD_NAME" "$ENV_FILE" "$TEMP_DIR/runtime.json" <<'PY'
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
fi

git -C "$REPO" fetch --quiet origin "$REF"
git -C "$REPO" cat-file -e "$CANDIDATE_SHA^{commit}" || fail "certified Git commit missing"
git -C "$REPO" merge-base --is-ancestor "$CANDIDATE_SHA" FETCH_HEAD || fail "certified commit not in fetched branch"
mkdir -p "$TEMP_DIR/source"
git -C "$REPO" archive "$CANDIDATE_SHA" services/svc-assistant services/shared/python/desifaces_shared | tar -x -C "$TEMP_DIR/source"
echo "CERTIFIED_SOURCE_SHA=$CANDIDATE_SHA"

section "1A. RECONCILE OBSERVED IMAGE WITHOUT BYPASSING RELEASE GUARDS"
if [[ "$OLD_IMAGE" == "$EXPECTED_BASE_IMAGE" ]]; then
  EQUIVALENT_SHA="$CERTIFIED_PREVIOUS_SHA"
  echo "BASELINE_IMAGE_EXACT_MATCH=PASS"
else
  # A rebuild may change the Docker image ID. Do not accept an arbitrary
  # current image, a container label, or a newer unrelated code revision.
  # The image source revision must resolve locally and agree byte-for-byte
  # with a certified Assistant runtime/build tree. Verify the live copied
  # app, shared package, knowledge and requirements against that source.
  # For an unlabelled or retagged image, exact filesystem layer and image
  # configuration equality to the retained, known digest is stronger than a
  # label. Labels may differ, but no runtime config or filesystem may differ.
  EXACT_REBUILD="$(python3 - "$OLD_IMAGE" "$EXPECTED_BASE_IMAGE" <<'PYIMAGE'
import json, subprocess, sys
try:
    cur, prev=(json.loads(subprocess.check_output(
        ["docker","image","inspect",image],stderr=subprocess.DEVNULL))[0]
        for image in sys.argv[1:])
    a=dict(cur.get("Config") or {}); b=dict(prev.get("Config") or {})
    a.pop("Labels",None); b.pop("Labels",None)
    ra=cur.get("RootFS") or {}; rb=prev.get("RootFS") or {}
    ok=bool(ra.get("Layers")) and ra==rb and a==b
    print("YES" if ok else "NO")
except Exception:
    print("NO")
PYIMAGE
)"
  RUNTIME_PATHS=(
    services/svc-assistant/app/app
    services/svc-assistant/app/requirements.txt
    services/svc-assistant/app/Dockerfile.v3
    services/svc-assistant/knowledge
    services/shared/python/desifaces_shared
  )
  if [[ "$EXACT_REBUILD" == YES ]]; then
    EQUIVALENT_SHA="$CERTIFIED_PREVIOUS_SHA"
    echo "CERTIFIED_IMAGE_LAYER_AND_CONFIG_EQUIVALENCE=PASS"
  else
    [[ "$LIVE_REVISION" =~ ^[a-f0-9]{40}$ ]] || fail "changed image has no valid immutable source revision or certified image equivalence; no cutover"
    git -C "$REPO" cat-file -e "$LIVE_REVISION^{commit}" 2>/dev/null || fail "changed image revision is not available in the trusted DEV repo; no cutover"
    for certified in "$CANDIDATE_SHA" "$CERTIFIED_INTERMEDIATE_SHA" "$CERTIFIED_PREVIOUS_SHA"; do
      git -C "$REPO" cat-file -e "$certified^{commit}" || fail "certified baseline commit is missing"
      git -C "$REPO" merge-base --is-ancestor "$certified" FETCH_HEAD || fail "certified baseline is not in approved branch"
      if git -C "$REPO" diff --quiet "$certified" "$LIVE_REVISION" -- "${RUNTIME_PATHS[@]}"; then
        EQUIVALENT_SHA="$certified"
        break
      fi
    done
  fi
  [[ -n "$EQUIVALENT_SHA" ]] || fail "live Piku runtime/build source differs from all certified revisions; no competing rollout overwritten"
  echo "LIVE_RUNTIME_SOURCE_EQUIVALENT_TO=$EQUIVALENT_SHA"
  mkdir -p "$TEMP_DIR/baseline-source"
  git -C "$REPO" archive "$EQUIVALENT_SHA" "${RUNTIME_PATHS[@]}" | tar -x -C "$TEMP_DIR/baseline-source"

  cat > "$TEMP_DIR/hash-runtime.py" <<'PYHASH'
import hashlib, json, pathlib, sys
root=pathlib.Path(sys.argv[1])
if sys.argv[2]=="source":
    mapped={"app":root/"services/svc-assistant/app/app",
            "desifaces_shared":root/"services/shared/python/desifaces_shared",
            "knowledge":root/"services/svc-assistant/knowledge",
            "requirements.txt":root/"services/svc-assistant/app/requirements.txt"}
else:
    mapped={k:root/k for k in ("app","desifaces_shared","knowledge","requirements.txt")}
manifest={}
for prefix, path in mapped.items():
    if path.is_symlink() or not path.exists():
        raise SystemExit("RUNTIME_SOURCE_PATH_MISSING_OR_SYMLINK")
    if path.is_file():
        manifest[prefix]=hashlib.sha256(path.read_bytes()).hexdigest()
        continue
    for child in path.rglob("*"):
        rel=child.relative_to(path)
        if "__pycache__" in rel.parts or child.suffix in (".pyc", ".pyo"):
            continue
        if child.is_symlink(): raise SystemExit("UNEXPECTED_RUNTIME_SYMLINK")
        if child.is_file():
            manifest[prefix+"/"+rel.as_posix()]=hashlib.sha256(child.read_bytes()).hexdigest()
if not manifest: raise SystemExit("EMPTY_RUNTIME_MANIFEST")
print(json.dumps(manifest,sort_keys=True,separators=(",",":")))
PYHASH
  python3 "$TEMP_DIR/hash-runtime.py" "$TEMP_DIR/baseline-source" source > "$TEMP_DIR/expected-runtime.json"
  timeout 40s docker exec -i "$OLD_ID" python -B - /app live < "$TEMP_DIR/hash-runtime.py" > "$TEMP_DIR/live-runtime.json" || fail "unable to verify running Piku source bytes"
  cmp -s "$TEMP_DIR/expected-runtime.json" "$TEMP_DIR/live-runtime.json" || fail "running Piku source bytes differ from certified source; no cutover"
  [[ "$(docker inspect -f '{{.Id}}' "$LIVE")" == "$OLD_ID" && "$(docker inspect -f '{{.Image}}' "$LIVE")" == "$OLD_IMAGE" ]] || fail "Piku changed during baseline reconciliation"
  echo "LIVE_RUNTIME_SOURCE_BYTES=PASS"
  if [[ "$EQUIVALENT_SHA" == "$CANDIDATE_SHA" ]]; then
    ALREADY_TARGET=1
    echo "CERTIFIED_TARGET_ALREADY_ACTIVE=PASS"
  else
    echo "CERTIFIED_PREDECESSOR_REBUILD_RECONCILED=PASS"
  fi
fi

# A separate staged tag must not be overwritten. If the observed image is
# already the target, verify without touching the tag or running container.
if [[ -n "$OLD_CANONICAL_TAG" && "$OLD_CANONICAL_TAG" != "$OLD_IMAGE" ]]; then
  if [[ "$ALREADY_TARGET" == 1 ]]; then
    echo "CANONICAL_TAG_DIFFERS_VERIFY_ONLY_NO_TAG_CHANGE=YES"
  elif [[ "$OLD_CANONICAL_TAG" == "$EXPECTED_BASE_IMAGE" && "$EQUIVALENT_SHA" == "$CERTIFIED_PREVIOUS_SHA" ]]; then
    echo "CANONICAL_TAG_POINTS_TO_CERTIFIED_PREDECESSOR=PASS"
  else
    fail "canonical Assistant tag identifies another image; no competing rollout overwritten"
  fi
fi

section "2. BUILD OR VERIFY PIKU ONLY"
if [[ "$ALREADY_TARGET" == 1 ]]; then
  NEW_IMAGE="$OLD_IMAGE"
  echo "BUILD_SKIPPED=ALREADY_CERTIFIED_RUNTIME_SOURCE"
else
  docker build --label "org.opencontainers.image.revision=$CANDIDATE_SHA" \
    --label "org.opencontainers.image.source=https://github.com/prasshanthshankar-afk/desifaces_backend" \
    -f "$TEMP_DIR/source/services/svc-assistant/app/Dockerfile.v3" \
    -t "$TAG" "$TEMP_DIR/source" >"$RECEIPT/build.log" 2>&1 || fail "build failed; inspect private build log on DEV"
  NEW_IMAGE="$(docker image inspect "$TAG" -f '{{.Id}}')"
  [[ "$(docker image inspect "$NEW_IMAGE" -f '{{index .Config.Labels "org.opencontainers.image.revision"}}')" == "$CANDIDATE_SHA" ]] || fail "candidate image revision mismatch"
fi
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
# Execute the candidate's historical-cost tests inside the same built image.
timeout 30s docker exec -i "$CANARY" python - < "$TEMP_DIR/source/services/svc-assistant/app/tests/test_historical_cost.py"
echo HISTORICAL_COST_REGRESSION_TESTS=PASS
timeout 40s docker exec -i "$CANARY" python - < "$TEMP_DIR/source/services/svc-assistant/app/tests/test_context_followups.py"
echo EXACT_FIVE_TURN_AND_CANONICAL_FINAL_REGRESSION=PASS
# Prove all read-only queries prepare and execute against the actual DEV DB
# before replacing the running Assistant. A synthetic UUID selects no real
# customer. Do not print SQL errors, records, identifiers or credentials.
timeout 45s docker exec -i "$CANARY" python - <<'PYHISTORY'
import asyncio,sys
from uuid import UUID
from app.db import open_business_pool, close_pool
from app.historical_cost import STAGE_HITS_SQL, STAGE_REFS_SQL, DIRECT_JOB_SQL, RESERVATIONS_SQL
async def main():
    zero=UUID(int=0)
    try:
        pool=await open_business_pool()
        async with pool.acquire() as conn:
            async with conn.transaction(readonly=True, isolation="repeatable_read"):
                await conn.execute("set local statement_timeout = '6s'")
                for sql,params in (
                    (STAGE_HITS_SQL,(zero,zero,zero,zero)),
                    (STAGE_REFS_SQL,(zero,zero,zero,True,[zero])),
                    (DIRECT_JOB_SQL,(zero,zero)),
                    (RESERVATIONS_SQL,(zero,str(zero),[str(zero)],[],[zero])),
                ):
                    rows=await conn.fetch(sql,*params,timeout=7)
                    assert not rows
        print("HISTORICAL_LEDGER_DEV_SCHEMA_AND_READ_ONLY_QUERY=PASS")
    except Exception as exc:
        print("HISTORICAL_LEDGER_DEV_SCHEMA_AND_READ_ONLY_QUERY=FAIL type="+type(exc).__name__)
        sys.exit(1)
    finally:
        await close_pool()
asyncio.run(main())
PYHISTORY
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
if [[ "$BOOTSTRAP" == 1 ]]; then
  if docker inspect "$LIVE" >/dev/null 2>&1 || docker inspect df-v3-svc-assistant >/dev/null 2>&1; then
    fail "a Piku container appeared during build"
  fi
else
  [[ "$(docker inspect -f '{{.Id}}' "$OLD_NAME")" == "$OLD_ID" ]] || fail "Piku changed during build"
  if [[ "$OLD_NAME" != "$LIVE" ]] && docker inspect "$LIVE" >/dev/null 2>&1; then fail "canonical Piku appeared during build"; fi
fi
snapshot > "$RECEIPT/non-piku-precutover.txt"
cmp -s "$RECEIPT/non-piku-before.txt" "$RECEIPT/non-piku-precutover.txt" || fail "another service changed during build; do not overlap releases"
[[ "$(docker image inspect desifaces-svc-assistant:latest -f '{{.Id}}' 2>/dev/null || true)" == "$OLD_CANONICAL_TAG" ]] || fail "canonical Piku tag changed during canary; competing release detected"

if [[ "$ALREADY_TARGET" == 1 ]]; then
  [[ "$(docker inspect -f '{{.Id}}' "$LIVE")" == "$OLD_ID" && "$(docker inspect -f '{{.Image}}' "$LIVE")" == "$NEW_IMAGE" ]] || fail "already-active Piku changed during canary"
  wait_ready "$LIVE" || fail "already-active Piku failed readiness"
  echo "PIKU_CUTOVER_SKIPPED=ALREADY_ACTIVE"
else
if [[ "$BOOTSTRAP" == 0 ]]; then
  if [[ "$OLD_RUNNING" == 1 ]]; then docker stop -t 20 "$OLD_NAME" >/dev/null; OLD_STOPPED=1; fi
  docker rename "$OLD_NAME" "$ROLLBACK"
  RENAMED=1
fi
ALIASES=(--network-alias svc-assistant)
if [[ "$WEB_ALIAS" == df-v3-svc-assistant ]]; then ALIASES+=(--network-alias "$WEB_ALIAS"); fi
docker create --name "$LIVE" --network "$NETWORK" "${ALIASES[@]}" \
  --env-file "$ENV_FILE" --restart "$RESTART" -p 127.0.0.1:18012:8012 \
  "${COMMON[@]}" "${COMPOSE_LABELS[@]}" "$NEW_IMAGE" >/dev/null
NEW_CREATED=1
docker start "$LIVE" >/dev/null
wait_ready "$LIVE" || fail "new Piku readiness failed"
[[ "$(docker inspect -f '{{.Image}}' "$LIVE")" == "$NEW_IMAGE" ]] || fail "live image differs from certified candidate"

fi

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
if [[ "$ALREADY_TARGET" == 0 ]]; then
  [[ "$(docker inspect -f '{{.RestartCount}}' "$LIVE")" == 0 ]] || fail "new Assistant restarted during certification"
else
  [[ "$(docker inspect -f '{{.Id}}' "$LIVE")" == "$OLD_ID" && "$(docker inspect -f '{{.Image}}' "$LIVE")" == "$NEW_IMAGE" ]] || fail "already-active Piku changed during verification"
fi
# Update the canonical Assistant image tag only after all live gates passed.
# This does not alter any running container's image.
if [[ "$ALREADY_TARGET" == 0 ]]; then
  [[ "$(docker image inspect desifaces-svc-assistant:latest -f '{{.Id}}' 2>/dev/null || true)" == "$OLD_CANONICAL_TAG" ]] || fail "canonical Piku tag changed during cutover; refusing to overwrite competing image"
  docker tag "$NEW_IMAGE" desifaces-svc-assistant:latest
else
  ROLLBACK=NONE_NO_CUTOVER_PERFORMED
fi
COMMITTED=1
if [[ "$BOOTSTRAP" == 1 ]]; then ROLLBACK=NONE_PREVIOUS_CONTAINER_ABSENT; fi
printf 'SOURCE_SHA=%s\nIMAGE=%s\nROLLBACK_CONTAINER=%s\nDEV_RUNTIME_ACTIVATED=PASS\nAUTHENTICATED_CUSTOMER_ACCEPTANCE=PENDING\nHISTORICAL_COST_BROWSER_ACCEPTANCE=PENDING\n' "$CANDIDATE_SHA" "$NEW_IMAGE" "$ROLLBACK" | tee "$RECEIPT/activation.txt"
echo 'OTHER_RUNNING_CONTAINERS_UNCHANGED=PASS'
if [[ "$ALREADY_TARGET" == 1 ]]; then
  echo "EXISTING_PIKU_CONTAINER_PRESERVED=PASS"
elif [[ "$BOOTSTRAP" == 0 ]]; then
  echo 'ROLLBACK_CONTAINER_RETAINED=STOPPED_UNTIL_CUSTOMER_ACCEPTANCE'
else
  echo 'INITIAL_INSTALL=PASS'
fi
echo 'DEV_PIKU_RUNTIME_ACTIVATION=PASS'
echo 'NOTE: authenticate in DEV and verify customer data before production promotion.'
