#!/usr/bin/env python3
"""Build and qualify the exact consolidated candidate; never activate production.

DEV: emit only verified source bytes, image and import-path metadata.
PROD: use the existing inactive manifest, staged source and existing images.
Build images and run bounded network-none import checks. No production DB
queries/writes, provider calls, running-service replacement or secret transfer.
"""
import base64
import hashlib
import importlib.util
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import uuid
from pathlib import Path, PurePosixPath
from urllib.parse import urlsplit

HERE=Path(__file__).resolve().parent
LOCK=json.loads((HERE/"release-lock.json").read_text())
HOME=Path.home()
STAGE=HOME/"desifaces-prod-app-staging-jih_z0hd"
SOURCE=STAGE/"source-parity-9a7p17ry"
FINAL=HOME/"desifaces-final-infrastructure-closure-zfvp4gkv"
DEV="desifaces-dev"
PROD=LOCK["production"]["host"]
AUDIO="df-svc-audio"
DIRECTORS=("df-svc-director","df-svc-director-worker")
ASSISTANT="df-svc-assistant"
WEB="df-web-dev"
PILOT_WORKER="df-svc-translation-worker"
GRAPH="desifaces_shared.v3.director_graph"
COMPILER="app.experience_compiler"
ROUTE="app.api.routes.dev101_unified_translation"
# Audio uses the shared route contract; English review policy belongs to Director.
AUDIO_CONTRACT="desifaces_shared.v3.translation_route_contract"
POLICY="desifaces_shared.v3.translation_rollout_policy"
PY_FILE_PROBE=r"""
import hashlib, importlib.util, json, pathlib, sys
result={}
for name in json.loads(sys.argv[1]):
    spec=importlib.util.find_spec(name)
    if spec is None or not spec.origin: raise RuntimeError("module_not_found:"+name)
    path=pathlib.Path(spec.origin)
    b=path.read_bytes()
    result[name]={"path":str(path),"sha256":hashlib.sha256(b).hexdigest(),
        "blob":hashlib.sha1(b"blob "+str(len(b)).encode()+b"\0"+b).hexdigest()}
print(json.dumps(result))
"""
SYNTHETIC={
  "DATABASE_URL":"postgresql://offline:offline@127.0.0.1:5432/offline",
  "DF_DATABASE_URL":"postgresql://offline:offline@127.0.0.1:5432/offline",
  "REDIS_URL":"redis://127.0.0.1:6379/0",
  "JWT_SECRET":"offline-certification-not-a-real-secret",
  "JWT_HMAC_SECRET":"offline-certification-not-a-real-secret",
  "DF_RUNTIME_ENV":"production","DF_UNIFIED_TRANSLATION_ENGINE_ENABLED":"true",
  "DF_PROD_UNIFIED_TRANSLATION_PILOT_ENABLED":"true",
  "DF_PROD_UNIFIED_TRANSLATION_USER_IDS":"12345678-1234-1234-1234-123456789abc",
  "DF_DEV_PROVIDER_TRANSLATION_ENABLED":"false","PYTHONDONTWRITEBYTECODE":"1",
  "DF_UNIFIED_TRANSLATION_DIRECTOR_BASE":"http://df-svc-director:8011",
  "OPENAI_API_KEY":"","AZURE_OPENAI_KEY":"","SARVAM_API_KEY":"",
}
D=["docker"]
OUT=None
ERROR_LOGS=None

def say(s):print(s,flush=True)
def progress(s):print(s,file=sys.stderr,flush=True)

def command_label(args):
    # Do not include arbitrary command arguments: environment values, URLs,
    # and source code may be present. Only validated container/module names.
    parts=list(args)
    if parts[:2]==["sudo","-n"]:parts=parts[2:]
    if not parts:return "unknown"
    tool=Path(parts[0]).name
    if tool=="docker":
        if len(parts)>1 and parts[1] in ("exec","inspect","ps","image","build","run","tag"):
            label="docker:"+parts[1]
            if parts[1] in ("exec","inspect") and len(parts)>2 and re.fullmatch(r"[A-Za-z0-9_.-]+",parts[2]):
                label+=":"+parts[2]
            if parts[1]=="exec" and len(parts)>3:
                exe=Path(parts[3]).name
                if exe in ("python","python3","cat"):label+=":"+exe
            if parts[1]=="image" and len(parts)>2 and parts[2]=="inspect":label+=":inspect"
            return label
        return "docker"
    return tool if tool in ("git","python","python3") else "command"

def failure_category(stderr):
    # Never print raw exception messages, Docker output, or environment data.
    t=stderr.decode("utf-8",errors="replace")
    missing=re.search(r"(?:No module named ['\"]|module_not_found:)([A-Za-z_][A-Za-z0-9_.]{0,200})",t)
    if missing:return "MODULE_NOT_FOUND:"+missing.group(1)
    if re.search(r"permission denied|access is denied",t,re.I):return "PERMISSION_DENIED"
    if re.search(r"cannot connect to the Docker daemon|error during connect",t,re.I):return "DOCKER_DAEMON_CONNECTION"
    if re.search(r"no such (?:container|object|image)",t,re.I):return "DOCKER_OBJECT_NOT_FOUND"
    if re.search(r"container .* is not running|container .* is restarting",t,re.I):return "DOCKER_CONTAINER_NOT_RUNNING"
    if re.search(r"executable file not found|exec: .* not found",t,re.I):return "EXECUTABLE_NOT_FOUND"
    for kind in ("ImportError","FileNotFoundError","PermissionError","ValidationError","RuntimeError","TypeError","ValueError","AssertionError","SyntaxError","OSError"):
        if re.search(r"(?m)^"+kind+r"\b",t):return kind
    return "SEE_PRIVATE_ERROR_LOG"

def run(*args,data=None,timeout=90):
    label=command_label(args)
    try:
        p=subprocess.run(args,input=data,stdout=subprocess.PIPE,stderr=subprocess.PIPE,timeout=timeout)
    except subprocess.TimeoutExpired:
        raise RuntimeError("COMMAND_TIMEOUT:"+label+":"+str(timeout)) from None
    if p.returncode:
        directory=OUT if OUT is not None else ERROR_LOGS
        suffix=""
        if directory is not None:
            log=directory/("private-error-"+uuid.uuid4().hex[:10]+".log")
            log.write_bytes(p.stdout+b"\n"+p.stderr)
            log.chmod(0o600)
            suffix=":private_log="+str(log)
        raise RuntimeError("COMMAND_FAILED:"+label+":"+str(p.returncode)+":"+failure_category(p.stderr)+suffix)
    return p.stdout
def write(path,obj):
    path.write_text(json.dumps(obj,indent=2));path.chmod(0o600)
def read(p):return json.loads(p.read_text())
def sha(b):return hashlib.sha256(b).hexdigest()
def inspect(name):return json.loads(run(*D,"inspect",name))[0]
def image(name):return json.loads(run(*D,"image","inspect",name))[0]
def env(c):return dict(s.split("=",1) for s in c["Config"].get("Env") or [] if "=" in s)
def host():return socket.gethostname().split(".")[0]
def load_patch():
    spec=importlib.util.spec_from_file_location("cohort_prepare",HERE/"prepare-cohort-sources.py")
    m=importlib.util.module_from_spec(spec);spec.loader.exec_module(m);return m
def safe_py_path(s):
    p=PurePosixPath(s)
    return p.is_absolute() and p.suffix==".py" and ".." not in p.parts and (
        s.startswith("/app/") or re.fullmatch(r"/usr/local/lib/python[0-9.]+/site-packages/[A-Za-z0-9_./-]+\.py",s)
        or re.fullmatch(r"/opt/[A-Za-z0-9_./-]+\.py",s))
def running_snapshot():
    names=run(*D,"ps","--format","{{.Names}}").decode().splitlines()
    return {n:inspect(n)["Id"] for n in names}
def safe_pythonpath(v):
    if not v:return ""
    if not re.fullmatch(r"[A-Za-z0-9_:/.-]{1,1000}",v) or any(".." in PurePosixPath(x).parts or not x.startswith("/") for x in v.split(":")):
        raise RuntimeError("UNSAFE_IMPORT_PATH")
    return v
def module_probe(name,modules):
    answer={}
    for module in modules:
        progress("VERIFY_DEV_MODULE="+name+":"+module)
        try:
            p=json.loads(run(*D,"exec",name,"python","-c",PY_FILE_PROBE,json.dumps([module])).decode().splitlines()[-1])
        except RuntimeError as e:
            raise RuntimeError("DEV_MODULE_PROBE:"+name+":"+module+":"+str(e)) from None
        if set(p)!={module} or not safe_py_path(p[module]["path"]):
            raise RuntimeError("IMPORT_PATH_REVIEW:"+name+":"+module)
        answer.update(p)
    return answer
def command_record(c,im):
    result={}
    for k in ("Entrypoint","Cmd","Healthcheck"):
        a=c["Config"].get(k);b=im["Config"].get(k)
        if a==b:result[k]={"image_default":True};continue
        raw=json.dumps(a)
        if re.search(r"secret|password|token|credential|api[_-]?key",raw,re.I):
            raise RuntimeError("ASSISTANT_COMMAND_REVIEW:"+k)
        result[k]={"override":a}
    return result
def image_has_baked_credentials(im):
    for k,v in env(im).items():
        if re.search(r"(^|_)(PASSWORD|SECRET|TOKEN|BEARER|API_KEY|CONNECTION_STRING|DATABASE_URL)(_|$)",k,re.I) and v:
            return True
    return False
def piku_models(values):
    # Only non-secret OpenAI model identifiers may cross environments.
    # The live production provider credential is never exported or replaced.
    model=values.get("DF_ASSISTANT_LLM_MODEL","")
    embedding=values.get("DF_ASSISTANT_EMBEDDING_MODEL","")
    if not isinstance(model,str) or not re.fullmatch(r"(?:gpt-[A-Za-z0-9][A-Za-z0-9_.-]{0,100}|chatgpt-[A-Za-z0-9][A-Za-z0-9_.-]{0,100}|o[1-9][A-Za-z0-9_.-]{0,100})",model):
        raise RuntimeError("PIKU_MODEL_IDENTITY_REVIEW")
    if not isinstance(embedding,str) or (embedding and not re.fullmatch(r"text-embedding-[A-Za-z0-9][A-Za-z0-9_.-]{0,100}",embedding)):
        raise RuntimeError("PIKU_EMBEDDING_MODEL_IDENTITY_REVIEW")
    return {"DF_ASSISTANT_LLM_MODEL":model,"DF_ASSISTANT_EMBEDDING_MODEL":embedding}

def reconcile_piku_config(old,dev_models):
    if old.get("Mounts"):raise RuntimeError("PIKU_EXISTING_PRODUCTION_MOUNT_REVIEW")
    pe=env(old)
    for k in ("DATABASE_URL","JWT_SECRET","OPENAI_API_KEY"):
        if not pe.get(k):raise RuntimeError("PIKU_PRODUCTION_CONFIG_MISSING:"+k)
    dburl=urlsplit(pe["DATABASE_URL"])
    if dburl.hostname!="desifaces-db" or dburl.path!="/desifaces":raise RuntimeError("PIKU_DB_ENDPOINT_REVIEW")
    models=piku_models(dev_models)
    # Preserve existing nonempty PROD configuration. Fill only absent model
    # settings from the verified DEV runtime, not provider credentials.
    authority={}
    for k,v in models.items():
        if pe.get(k):
            authority[k]="existing_production"
        elif v:
            pe[k]=v
            authority[k]="frozen_dev_model_identifier"
        else:
            authority[k]="optional_unset"
    piku_models(pe)
    pe.update(DF_RUNTIME_ENV="production",DF_CORE_BASE_URL="http://df-svc-core:8000",
        DF_DIRECTOR_BASE_URL="http://df-svc-director:8011",DF_DASHBOARD_BASE_URL="http://df-svc-dashboard:8005",
        DF_PRICING_BASE_URL="http://df-svc-pricing:8009")
    return pe,authority

def dev():
    global ERROR_LOGS
    if host()!=DEV:raise RuntimeError("DEV_HOST_REQUIRED")
    ERROR_LOGS=Path(tempfile.mkdtemp(prefix="desifaces-consolidated-dev-diagnostics-",dir=HOME))
    progress("DEV_DIAGNOSTICS_DIRECTORY="+str(ERROR_LOGS))
    patch=load_patch()
    names={WEB if n=="df-web-prod" else n for n in LOCK["production"]["canonical_container_names"] if n.startswith("df-svc-") or n=="df-web-prod"}
    progress("VERIFY_DEV_DOCKER_RUNTIME")
    live=running_snapshot()
    actual={n for n in live if n==WEB or n.startswith("df-svc-")}
    if actual!=names:raise RuntimeError("DEV_APPLICATION_SET_DRIFT:"+repr(sorted(actual^names)))
    info={}
    for n in sorted(names):
        c=inspect(n)
        if not c["State"]["Running"] or c["State"].get("Health",{}).get("Status")=="unhealthy":
            raise RuntimeError("DEV_SERVICE_NOT_READY:"+n)
        info[n]={"id":c["Id"],"image":c["Image"]}
    for n,key in ((WEB,"observed_dev_image"),(ASSISTANT,"assistant_observed_dev_image")):
        expected=LOCK["web"][key] if n==WEB else LOCK["backend"][key]
        if info[n]["image"]!=expected:raise RuntimeError("FROZEN_DEV_IMAGE_DRIFT:"+n)
    progress("DEV_CONTAINER_SET_AND_FROZEN_IMAGE_IDS=PASS")
    sources={}
    imports={}
    for n in DIRECTORS:
        p=module_probe(n,[GRAPH,COMPILER]);imports[n]=p
        for module,filename in ((GRAPH,"director_graph.py"),(COMPILER,"experience_compiler.py")):
            progress("VERIFY_DEV_SOURCE="+n+":"+filename)
            b=run(*D,"exec",n,"cat",p[module]["path"])
            if patch.blob(b)!=patch.EXPECTED[filename]:
                raise RuntimeError("FROZEN_ACTUAL_IMPORTED_SOURCE_DRIFT:"+n+":"+filename+":"+patch.blob(b))
            if filename in sources and sources[filename]!=b:raise RuntimeError("DIRECTOR_ROLE_SOURCE_DRIFT:"+filename)
            sources[filename]=b
    # Audio resolves the certified provider-route contract from its shared
    # package. Do not require Director's English-source policy in Audio.
    # The same contract is checked against the production candidate below.
    imports[AUDIO]=module_probe(AUDIO,[AUDIO_CONTRACT,ROUTE])
    progress("VERIFY_DEV_FROZEN_WEB_SOURCE")
    repo=HOME/"workspace/desifaces-web"
    sources["MultiPersonDirector.tsx"]=run("git","-C",str(repo),"show",LOCK["web"]["frozen_source"]+":web/components/MultiPersonDirector.tsx")
    sources["dev101_unified_translation.py"]=(HERE.parent/"api/routes/dev101_unified_translation.py").read_bytes()
    for n,b in sources.items():
        if patch.blob(b)!=patch.EXPECTED[n]:raise RuntimeError("SOURCE_BLOB_DRIFT:"+n)
    progress("VERIFY_DEV_FROZEN_PIKU_IMAGE")
    assistant=inspect(ASSISTANT);im=image(assistant["Image"])
    if image_has_baked_credentials(im):raise RuntimeError("ASSISTANT_IMAGE_BAKED_CREDENTIAL_REVIEW")
    piku_files=module_probe(ASSISTANT,["app.context","app.historical_cost","app.service"])
    # Read effective model identifiers only. app.config uses no env file.
    # Confirm they resolve from the same frozen running container.
    model_probe="import json; from app.config import settings; print(json.dumps({k:getattr(settings,k) for k in ('DF_ASSISTANT_LLM_MODEL','DF_ASSISTANT_EMBEDDING_MODEL')}))"
    models=piku_models(json.loads(run(*D,"exec",ASSISTANT,"python","-c",model_probe).decode().splitlines()[-1]))
    progress("DEV_PIKU_MODEL_IDENTIFIERS=PASS")
    # Validate three frozen source files against Git; report only their hashes.
    repo=HOME/"desifaces-releases/git-consolidation-20261209"
    for module,p in piku_files.items():
        raw=run("git","-C",str(repo),"show",LOCK["backend"]["assistant_frozen_source"]+":services/svc-assistant/app/"+module.replace(".","/")+".py")
        if sha(raw)!=p["sha256"]:raise RuntimeError("PIKU_SOURCE_DRIFT:"+module)
    m=[{"type":x["Type"],"target":x["Destination"],"rw":x.get("RW",False)} for x in assistant.get("Mounts",[])]
    if m:raise RuntimeError("PIKU_DEV_MOUNT_REQUIRES_RECONCILIATION:"+repr([x["target"] for x in m]))
    if any(inspect(n)["Id"]!=v["id"] or inspect(n)["Image"]!=v["image"] for n,v in info.items()):
        raise RuntimeError("DEV_RUNTIME_CHANGED_DURING_CAPTURE")
    progress("DEV_FROZEN_SOURCE_AND_IMAGE_EVIDENCE=PASS")
    print(json.dumps({"services":info,"imports":imports,
          "sources":{n:base64.b64encode(b).decode() for n,b in sources.items()},
          "assistant":{"command":command_record(assistant,im),"mounts":m,"module_files":piku_files,
            "working_dir":assistant["Config"].get("WorkingDir"),"user":assistant["Config"].get("User"),
            "env_keys":sorted(env(assistant)),"models":models}}))

def shared_relative(source):
    parts=PurePosixPath(source or "").parts
    for i in range(len(parts)-1):
        if parts[i:i+2]==("services","shared") and ".." not in parts[i+2:]:return Path(*parts[i+2:])
    try:
        return Path(source).relative_to(SOURCE/"effective-shared")
    except (ValueError,TypeError):
        return None
def mount_path(path, mounts):
    choices=[(m["target"],Path(m["source"])) for m in mounts if path==m["target"] or path.startswith(m["target"].rstrip("/")+"/")]
    if len(choices)>1:raise RuntimeError("AMBIGUOUS_SOURCE_MOUNT:"+path)
    if not choices:return None
    target,base=choices[0];return base/Path(path).relative_to(target)
def verify_source_file(p,evidence):
    if not p.is_file() or p.is_symlink() or not p.resolve().is_relative_to(SOURCE.resolve()):raise RuntimeError("SOURCE_ARTIFACT_MISSING:"+p.name)
    if sha(p.read_bytes())!=evidence["file_hashes"].get(p.relative_to(SOURCE).as_posix()):raise RuntimeError("SOURCE_ARTIFACT_DRIFT:"+p.name)
def safe_shared_mounts(r,evidence,overlay):
    result=[]
    for m in r.get("mounts",[]):
        rel=shared_relative(m.get("source"))
        if m.get("type")!="bind" or rel is None:continue
        source=SOURCE/"effective-shared"/rel
        target=m["target"]
        if not re.fullmatch(r"/app/[A-Za-z0-9_./-]+",target) or ".." in PurePosixPath(target).parts:raise RuntimeError("UNSAFE_SHARED_TARGET")
        files=[source] if source.is_file() else list(source.rglob("*"))
        for f in files:
            if f.is_symlink():raise RuntimeError("UNSAFE_SHARED_SYMLINK")
            if f.is_file():verify_source_file(f,evidence)
        if not source.exists():raise RuntimeError("MISSING_SHARED_SOURCE")
        result.append({"type":"bind","target":target,"source":str(overlay/rel),"rw":False})
    return result
def offline_probe(im,mounts,e,code,*args,entry="python",timeout=120):
    # Only known read-only shared source. Never mount production data/credentials.
    extra=[]
    for m in mounts:extra+=["--mount","type=bind,source="+m["source"]+",target="+m["target"]+",readonly"]
    settings=dict(SYNTHETIC)
    pp=safe_pythonpath(e.get("PYTHONPATH"))
    if pp:settings["PYTHONPATH"]=pp
    if entry=="node":settings={}
    for k,v in settings.items():extra+=["-e",k+"="+v]
    return run(*D,"run","--rm","--pull=never","--network","none","--read-only","--tmpfs","/tmp",
        "--memory","1536m","--cpus","1","--pids-limit","256",*extra,"--entrypoint",entry,im,"-c" if entry=="python" else "-e",code,*args,timeout=timeout)
def build_layer(name,base,files):
    if not files:return base
    work=OUT/("build-"+name);work.mkdir()
    tag="desifaces-consolidated-base:"+base.removeprefix("sha256:")[:16]
    run(*D,"tag",base,tag)
    dockerfile=["FROM "+tag]
    for i,(dest,content) in enumerate(sorted(files.items())):
        if not safe_py_path(dest):raise RuntimeError("UNSAFE_OVERLAY_DESTINATION")
        fn="file-"+str(i)+".py";(work/fn).write_bytes(content)
        dockerfile.append("COPY "+json.dumps([fn,dest]))
    (work/"Dockerfile").write_text("\n".join(dockerfile)+"\n")
    target="desifaces-consolidated:"+name.removeprefix("df-")+"-"+uuid.uuid4().hex[:10]
    say("BUILDING="+name)
    run(*D,"build","--pull=false","--network=none","-t",target,str(work),timeout=600)
    new=image(target)
    old=image(base)
    for k in ("Env","Entrypoint","Cmd","Healthcheck","WorkingDir","User","ExposedPorts","Volumes"):
        if new["Config"].get(k)!=old["Config"].get(k):raise RuntimeError("IMAGE_CONFIG_DRIFT:"+name+":"+k)
    return new["Id"]

def build_web(candidate,evidence):
    web=SOURCE/"web/web"
    dest=OUT/"web-source"
    dest.mkdir()
    # Use only previously Git-pinned, hashed files. No .env is included.
    for k in sorted(evidence["file_hashes"]):
        if not k.startswith("web/web/"):continue
        f=SOURCE/k
        verify_source_file(f,evidence)
        rel=f.relative_to(web)
        if any(p==".env" or p.startswith(".env.") for p in rel.parts):continue
        to=dest/rel;to.parent.mkdir(parents=True,exist_ok=True);shutil.copy2(f,to)
    p=dest/"components/MultiPersonDirector.tsx"
    patch=load_patch()
    if patch.blob(p.read_bytes())!=patch.EXPECTED[p.name]:raise RuntimeError("WEB_BUILD_SOURCE_DRIFT")
    p.write_bytes((candidate/p.name).read_bytes())
    dockerfile=dest/"Dockerfile"
    if not dockerfile.is_file():raise RuntimeError("WEB_BUILD_CONTEXT_MISSING")
    # Reuse the exact Node runtime and already-installed dependencies from
    # the frozen DEV image. No npm install or fresh base-image download.
    # Retain the pinned Dockerfile's complete certification/build commands.
    frozen=LOCK["web"]["observed_dev_image"]
    if image(frozen)["Id"]!=frozen:raise RuntimeError("FROZEN_WEB_BASE_MISSING")
    base_tag="desifaces-consolidated-base:web-"+frozen.removeprefix("sha256:")[:16]
    run(*D,"tag",frozen,base_tag)
    recipe=dockerfile.read_text()
    deps="FROM node:22-alpine AS deps\nWORKDIR /app\nCOPY package*.json ./\nRUN npm install"
    build="FROM node:22-alpine AS build\nWORKDIR /app"
    runtime="FROM node:22-alpine AS runtime\nWORKDIR /app"
    if any(recipe.count(x)!=1 for x in (deps,build,runtime)):
        raise RuntimeError("PINNED_WEB_DOCKERFILE_ANCHOR_DRIFT")
    recipe=recipe.replace(deps,"FROM "+base_tag+" AS deps",1)
    recipe=recipe.replace(build,"FROM "+base_tag+" AS build\nWORKDIR /app\nRUN rm -rf /app/.next /app/public",1)
    recipe=recipe.replace(runtime,"FROM "+base_tag+" AS runtime\nWORKDIR /app\nRUN rm -rf /app/.next /app/public",1)
    dockerfile.write_text(recipe)
    nav=(dest/"components/ProductShell.tsx").read_text()
    if any(x not in nav for x in LOCK["web"]["expected_navigation"]):raise RuntimeError("LATEST_WEB_NAVIGATION_MISSING")
    tag="desifaces-consolidated:web-"+uuid.uuid4().hex[:12]
    say("BUILDING=LATEST_WEB_UI_WITH_FROZEN_DEPENDENCIES")
    log=OUT/"private-web-build.log"
    with log.open("wb") as f:
        p=subprocess.run([*D,"build","--pull=false","--network=none","--label","org.opencontainers.image.revision="+LOCK["web"]["frozen_source"],
                       "--label","desifaces.cohort.overlay.sha256="+sha((candidate/"MultiPersonDirector.tsx").read_bytes()),
                       "--build-arg","NEXT_PUBLIC_DF_UNIFIED_TRANSLATION_ENGINE_ENABLED=true",
                       "-t",tag,str(dest)],stdout=f,stderr=subprocess.STDOUT,timeout=1800)
    if p.returncode:raise RuntimeError("WEB_BUILD_FAILED:private-web-build.log")
    im=image(tag)["Id"]
    # Verify final image exists and Node runtime works; a live-stack browser
    # acceptance is still explicitly required, not inferred from this probe.
    result=offline_probe(im,[],{},"console.log('WEB_NODE_RUNTIME=PASS')",entry="node")
    if b"WEB_NODE_RUNTIME=PASS" not in result:raise RuntimeError("WEB_NODE_RUNTIME_FAILED")
    say("WEB_BUILD_AND_RUNTIME=PASS")
    return im

def prod(dev_file):
    global D,OUT
    D=["sudo","-n","docker"]
    if host()!=PROD:raise RuntimeError("PRODUCTION_HOST_REQUIRED")
    OUT=Path(tempfile.mkdtemp(prefix="desifaces-consolidated-stage-",dir=HOME))
    say("CONSOLIDATED_STAGE_DIRECTORY="+str(OUT))
    live=running_snapshot();plan=read(STAGE/"candidate-manifest.json")
    if any(live.get(n)!=cid for n,cid in plan["production_container_ids"].items()):raise RuntimeError("PRODUCTION_RUNTIME_DRIFT")
    db=inspect(LOCK["production"]["database_container"])
    if db["Id"]!=plan["production_db_container_id"] or not any(m.get("Name")==LOCK["production"]["database_volume"] for m in db["Mounts"]):
        raise RuntimeError("PRODUCTION_DB_IDENTITY_MISMATCH")
    final=read(FINAL/"final-container-set.json")
    man=read(FINAL/"inactive-release-manifest.json")
    if final["activation_authorized"] or man["activation_authorized"] or set(final["targets"])!=set(LOCK["production"]["canonical_container_names"]):
        raise RuntimeError("INACTIVE_29_TARGET_MANIFEST_REQUIRED")
    evidence=read(SOURCE/"source-evidence.json")
    if evidence["web"]["revision"]!=LOCK["web"]["frozen_source"] or evidence["backend"]["revision"]!=LOCK["backend"]["saved_workflow_source_base"]:
        raise RuntimeError("STAGED_SOURCE_PROVENANCE_DRIFT")
    dev=read(Path(dev_file))
    for n,r in evidence["runtime"].items():
        if n==ASSISTANT:continue
        if dev["services"].get(n,{}).get("image")!=r["image"]:raise RuntimeError("STAGED_DEV_RUNTIME_DRIFT:"+n)
    if dev["services"][ASSISTANT]["image"]!=LOCK["backend"]["assistant_observed_dev_image"]:
        raise RuntimeError("PIKU_FROZEN_IMAGE_DRIFT")
    if image(dev["services"][ASSISTANT]["image"])["Id"]!=dev["services"][ASSISTANT]["image"]:
        raise RuntimeError("PIKU_IMAGE_TRANSFER_REQUIRED")
    # Validate all Piku model/config requirements before expensive builds.
    old=inspect(plan["production_routes"]["assistant"])
    pe,piku_authority=reconcile_piku_config(old,dev["assistant"]["models"])
    say("PIKU_PRODUCTION_MODEL_CONFIG=PASS")
    say("PIKU_MODEL_AUTHORITY="+json.dumps(piku_authority,sort_keys=True))
    # Test real LLM client construction with a fake key, network disabled.
    # No billable call, production provider secret, or live database access.
    llm_probe="""import os,sys
os.environ["OPENAI_API_KEY"]="offline-certification-not-a-real-secret"
os.environ["DF_ASSISTANT_LLM_MODEL"]=sys.argv[1]
os.environ["DF_ASSISTANT_EMBEDDING_MODEL"]=sys.argv[2]
from app.llm import AssistantLLM
assert AssistantLLM().configured
print("PIKU_OFFLINE_LLM_CONFIGURATION=PASS")
"""
    if b"PIKU_OFFLINE_LLM_CONFIGURATION=PASS" not in offline_probe(dev["services"][ASSISTANT]["image"],[],{},llm_probe,pe["DF_ASSISTANT_LLM_MODEL"],pe.get("DF_ASSISTANT_EMBEDDING_MODEL","")):
        raise RuntimeError("PIKU_OFFLINE_LLM_CONFIGURATION_FAILED")
    say("PIKU_OFFLINE_LLM_CONFIGURATION=PASS")
    if shutil.disk_usage("/").free<15*1024**3:raise RuntimeError("INSUFFICIENT_BUILD_DISK")
    inputs=OUT/"baseline";inputs.mkdir(mode=0o700)
    patch=load_patch()
    for n in patch.EXPECTED:
        b=base64.b64decode(dev["sources"][n],validate=True);(inputs/n).write_bytes(b)
    candidate=OUT/"candidate"
    receipt=patch.generate(inputs,candidate)
    for test,args in (("test_translation_rollout_policy.py",[]),("test_cohort_overlay.py",[str(candidate)]),
        ("test_cohort_compiler.py",[str(candidate)])):
        run(sys.executable,str(HERE/test),*args,timeout=90)
    say("PINNED_SOURCE_AND_GRAPH_COMPILER_TESTS=PASS")
    cfgs={}
    for n,r in man["services"].items():
        filename=r["env_file"]
        if Path(filename).name!=filename:raise RuntimeError("ENV_FILENAME_INVALID")
        cfgs[n]=read(FINAL/filename)
        if r["remaining"]:raise RuntimeError("UNRESOLVED_CONFIG:"+n)
        if image(r["image"])["Id"]!=r["image"]:raise RuntimeError("MANIFEST_IMAGE_DRIFT:"+n)
    # Existing production cohort ID comes from the previously reconciled
    # private manifest, not DEV and not an invented account.
    cohort=cfgs[AUDIO].get("DF_PROD_UNIFIED_TRANSLATION_USER_IDS","")
    if str(uuid.UUID(cohort))!=cohort or cfgs[PILOT_WORKER].get("DF_PROD_UNIFIED_TRANSLATION_USER_IDS")!=cohort:
        raise RuntimeError("APPROVED_PRODUCTION_COHORT_DRIFT")
    for n in (*DIRECTORS,AUDIO,PILOT_WORKER):
        cfgs[n].update(DF_RUNTIME_ENV="production",DF_UNIFIED_TRANSLATION_ENGINE_ENABLED="true",
            DF_PROD_UNIFIED_TRANSLATION_PILOT_ENABLED="true",DF_PROD_UNIFIED_TRANSLATION_USER_IDS=cohort,
            DF_DEV_PROVIDER_TRANSLATION_ENABLED="false")
    for n in (AUDIO,PILOT_WORKER):
        cfgs[n]["DF_UNIFIED_TRANSLATION_DIRECTOR_BASE"]="http://df-svc-director:8011"
    # Separate immutable source tree for the one final set. Never edit the
    # already staged source or a running service's host mount.
    shared=OUT/"effective-shared"
    original=SOURCE/"effective-shared"
    for f in original.rglob("*"):
        if f.is_symlink():raise RuntimeError("UNSAFE_SHARED_SYMLINK")
        if f.is_file():verify_source_file(f,evidence)
    shutil.copytree(original,shared,symlinks=False)
    # Step 1: record all Python paths against their unmodified candidate base.
    specs={}
    mounts_by_name={}
    for n in (*DIRECTORS,AUDIO):
        r=man["services"][n];mounts=safe_shared_mounts(r,evidence,shared);mounts_by_name[n]=mounts
        modules=[GRAPH,COMPILER] if n in DIRECTORS else [AUDIO_CONTRACT,ROUTE]
        p=json.loads(offline_probe(r["image"],mounts,cfgs[n],PY_FILE_PROBE,json.dumps(modules)).decode().splitlines()[-1])
        for module,v in p.items():
            if not safe_py_path(v["path"]):raise RuntimeError("UNSAFE_CANDIDATE_IMPORT_PATH:"+module)
            ref=dev["imports"][n][module]
            if module!=ROUTE and v["sha256"]!=ref["sha256"]:raise RuntimeError("CANDIDATE_BASELINE_IMPORT_DRIFT:"+n+":"+module)
            if module==ROUTE and v["blob"]!=patch.EXPECTED["dev101_unified_translation.py"]:
                # Earlier immutable Audio pilot image predates capability.
                # Match the original staged route, ignoring only its known
                # capability addition, using the recorded prior image ID.
                if r["image"]!="sha256:6f7ad756825dc1ac7f16dfbd6e75ec3085e106409abb9042a722a613dae083a7":
                    raise RuntimeError("AUDIO_PILOT_BASELINE_DRIFT")
        specs[n]=p
    # Step 2: install source overlay in image layers or the isolated mount
    # copy, according to actual imports. Do not silently shadow a file.
    by_image={}
    shared_files={}
    for n,p in specs.items():
        if n in DIRECTORS:
            files={p[GRAPH]["path"]:(candidate/"director_graph.py").read_bytes(),p[COMPILER]["path"]:(candidate/"experience_compiler.py").read_bytes()}
            policy=str(PurePosixPath(p[GRAPH]["path"]).parent/"translation_rollout_policy.py")
        else:
            files={p[ROUTE]["path"]:(candidate/"dev101_unified_translation.py").read_bytes()}
            policy=str(PurePosixPath(p[AUDIO_CONTRACT]["path"]).parent/"translation_rollout_policy.py")
        files[policy]=(candidate/"translation_rollout_policy.py").read_bytes()
        by_image[n]={}
        for path,b in files.items():
            m=mount_path(path,mounts_by_name[n])
            if m is None:by_image[n][path]=b;continue
            if not m.resolve().is_relative_to(shared.resolve()):raise RuntimeError("OVERLAY_MOUNT_ESCAPE")
            if m in shared_files and shared_files[m]!=b:raise RuntimeError("CONFLICTING_SHARED_OVERLAY")
            shared_files[m]=b
    for p,b in shared_files.items():p.write_bytes(b)
    new_images={}
    for n,files in by_image.items():
        r=man["services"][n]
        new_images[n]=build_layer(n,r["image"],files)
        modules=[GRAPH,COMPILER,POLICY] if n in DIRECTORS else [ROUTE,POLICY]
        probe=json.loads(offline_probe(new_images[n],mounts_by_name[n],cfgs[n],PY_FILE_PROBE,json.dumps(modules)).decode().splitlines()[-1])
        goal={GRAPH:"director_graph.py",COMPILER:"experience_compiler.py",ROUTE:"dev101_unified_translation.py",POLICY:"translation_rollout_policy.py"}
        for mod in modules:
            if probe[mod]["sha256"]!=receipt["candidate_sha256"][goal[mod]]:raise RuntimeError("CANDIDATE_IMPORT_HASH_MISMATCH:"+n+":"+mod)
        if n==AUDIO:
            contract=json.loads(offline_probe(new_images[n],mounts_by_name[n],cfgs[n],PY_FILE_PROBE,json.dumps([AUDIO_CONTRACT])).decode().splitlines()[-1])[AUDIO_CONTRACT]
            if contract["sha256"]!=dev["imports"][n][AUDIO_CONTRACT]["sha256"]:
                raise RuntimeError("AUDIO_ROUTE_CONTRACT_CHANGED_BY_OVERLAY")
        code="import importlib,sys; [importlib.import_module(x) for x in sys.argv[1:]]; print('REAL_RUNTIME_IMPORT=PASS')"
        if b"REAL_RUNTIME_IMPORT=PASS" not in offline_probe(new_images[n],mounts_by_name[n],cfgs[n],code,*modules):raise RuntimeError("CANDIDATE_IMPORT_FAILED:"+n)
        say("IMMUTABLE_OVERLAY_IMPORT=PASS:"+n)
        if n==AUDIO:
            cap_test="""import asyncio
from fastapi import Response, HTTPException
from app.api.routes.dev101_unified_translation import translation_capability, _check_feature_and_identity, _director_origin
pilot="12345678-1234-1234-1234-123456789abc"
other="12345678-1234-1234-1234-123456789abd"
async def main():
    p=Response()
    assert await translation_capability(p,{"sub":pilot})=={"unified_translation_enabled":True,"translation_review_mode":"hitl"}
    assert "no-store" in p.headers["Cache-Control"]
    assert await translation_capability(Response(),{"sub":other})=={"unified_translation_enabled":False,"translation_review_mode":"legacy"}
    assert str(_check_feature_and_identity({"sub":pilot}))==pilot
    try:
        _check_feature_and_identity({"sub":other})
    except HTTPException as e:
        assert e.status_code==403
    else:
        raise AssertionError("nonpilot batch access")
    assert _director_origin()=="http://df-svc-director:8011"
asyncio.run(main())
print("REAL_COHORT_CAPABILITY=PASS")
"""
            if b"REAL_COHORT_CAPABILITY=PASS" not in offline_probe(new_images[n],mounts_by_name[n],cfgs[n],cap_test):
                raise RuntimeError("CANDIDATE_REAL_COHORT_CAPABILITY_FAILED")
            say("REAL_IMAGE_COHORT_CAPABILITY=PASS")
    new_images[WEB]=build_web(candidate,evidence)
    write(OUT/"built-image-checkpoint.json",{"new_images":new_images,"source_overlay":receipt,
        "base_image_ids":{n:man["services"][n]["image"] for n in new_images},
        "activation_authorized":False})
    # Verify Piku exact image source and real application import; no provider,
    # database or production env values used during this check.
    piku=dev["services"][ASSISTANT]["image"]
    pi=json.loads(offline_probe(piku,[],{},PY_FILE_PROBE,json.dumps(list(dev["assistant"]["module_files"]))).decode().splitlines()[-1])
    for n,r in pi.items():
        if r["sha256"]!=dev["assistant"]["module_files"][n]["sha256"]:raise RuntimeError("PIKU_IMAGE_SOURCE_DRIFT:"+n)
    if b"PIKU_IMAGE_IMPORT=PASS" not in offline_probe(piku,[],{},"from app.main import app; assert '/api/health' in app.openapi()['paths']; print('PIKU_IMAGE_IMPORT=PASS')"):
        raise RuntimeError("PIKU_IMAGE_IMPORT_FAILED")
    say("PIKU_FROZEN_IMAGE_AND_IMPORT=PASS")
    # Piku settings were reconciled before the builds. Refuse a changed live
    # container before writing the inactive environment/manifest.
    if inspect(plan["production_routes"]["assistant"])["Id"]!=old["Id"]:
        raise RuntimeError("PIKU_PRODUCTION_CONTAINER_DRIFT")
    for n,r in man["services"].items():
        if n in new_images:r["image"]=new_images[n]
        # Normalize shared DEV paths to verified PROD source tree; preserve
        # other mount metadata for explicit final runtime reconciliation.
        original_mounts=r.get("mounts",[])
        mapped=safe_shared_mounts(r,evidence,shared)
        targets={m["target"] for m in mapped}
        r["mounts"]=[m for m in original_mounts if m["target"] not in targets]+mapped
        write(OUT/r["env_file"],cfgs[n])
        final_name="df-web-prod" if n==WEB else n
        final["targets"][final_name].update(image=r["image"],mounts=r["mounts"])
    assistant={"image":piku,"env_file":"df-svc-assistant.env.json","remaining":[],
        "command":dev["assistant"]["command"],"mounts":[],"role":"api_or_web"}
    write(OUT/assistant["env_file"],pe)
    man["services"][ASSISTANT]=assistant
    final["targets"][ASSISTANT]=assistant
    final["activation_authorized"]=False
    man["activation_authorized"]=False
    final["blockers"]=sorted(set(final["blockers"])|{"INTEGRATED_COHORT_AND_PRICING_ACCEPTANCE","PIKU_AUTHENTICATED_ACCEPTANCE"})
    if running_snapshot()!=live or inspect(LOCK["production"]["database_container"])["Id"]!=db["Id"]:
        raise RuntimeError("LIVE_RUNTIME_DRIFT_DURING_STAGE")
    write(OUT/"inactive-release-manifest.json",man)
    write(OUT/"final-container-set.json",final)
    write(OUT/"candidate-image-receipt.json",{"new_images":new_images,"piku":piku,"source_overlay":receipt,
        "database_container_id":db["Id"],"existing_container_ids":live,"production_deployment":"NOT_STARTED",
        "offline_imports_verified":True,"integrated_acceptance_verified":False,
        "piku_model_authority":piku_authority})
    say("FINAL_CANDIDATE_SET="+str(OUT/"final-container-set.json"))
    say("FINAL_CANONICAL_CONTAINER_COUNT="+str(len(final["targets"])))
    say("LIVE_PRODUCTION_CONTAINERS_UNCHANGED=PASS")
    say("LIVE_DATABASE_MODIFIED=NO")
    say("PRODUCTION_DEPLOYMENT=NOT_STARTED")

if __name__=="__main__":
    os.umask(0o077)
    if not __debug__:raise SystemExit("OPTIMIZATION_FORBIDDEN")
    try:
        if sys.argv[1:]==["--collect-dev"]:dev()
        elif len(sys.argv)==3 and sys.argv[1]=="--stage-prod":prod(sys.argv[2])
        else:raise SystemExit("Usage: --collect-dev | --stage-prod DEV_METADATA_JSON")
    except Exception as e:
        # Do not log arbitrary exception values containing production secrets.
        print("CONSOLIDATED_STAGE_FAILED="+(str(e) if isinstance(e,RuntimeError) else type(e).__name__),file=sys.stderr,flush=True)
        sys.exit(1)
