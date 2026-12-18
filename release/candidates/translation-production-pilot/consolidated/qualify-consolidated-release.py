#!/usr/bin/env python3
"""Qualify the exact consolidated candidate, not the previous release.
Temporary isolated restoration of an existing production backup only.
No live DB writes, provider calls, public ports, worker polling or cutover.
"""
import base64
import hashlib
import json
import os
import re
import secrets
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

HOME=Path.home()
ROOT=Path(__file__).resolve().parent
LOCK=json.loads((ROOT/"release-lock.json").read_text())
ACCOUNT="user_apple_iap_test1@desifaces.ai"
CANDIDATE=None
LIVE_SNAPSHOT=None
STAGE=HOME/"desifaces-prod-app-staging-jih_z0hd"
SOURCE=STAGE/"source-parity-9a7p17ry"
PRE=HOME/"desifaces-prod-pilot-prerequisites-ia9_7sj_"
BASE=HOME/"desifaces-prod-baseline-20261216T181928Z/desifaces-production.dump"
RESTORE=HOME/"desifaces-prod-rehearsal-20261216T211117Z-c4ee116070/restore-receipt.json"
DDL=HOME/"desifaces-prod-schema-rehearsal-qftwgemg/additive-offline-candidate.sql"
D=["sudo","-n","docker"]
PORTS={"core":8000,"fusion":8002,"face":8003,"audio":8004,
       "dashboard":8005,"fusion-extension":8006,"commerce":8008,
       "pricing":8009,"director":8011,"assistant":8012,"music":8007,"marketing":8010}
BLOCKERS={
    "PUBLIC_WEB_TRANSLATION_COHORT_COMPATIBILITY",
    "AUTHENTICATED_PROVIDER_END_TO_END_ACCEPTANCE",
    "DEV_PRICING_END_TO_END_LEDGER_AND_UI_ACCEPTANCE",
    "PRODUCTION_PAYMENTS_AND_ENTITLEMENTS_ACCEPTANCE",
    "PIKU_AUTHENTICATED_ACCEPTANCE",
    "IN_FLIGHT_WORKER_OWNERSHIP_AND_DRAIN",
    "FRESH_PRODUCTION_BACKUP_AND_MIGRATION_LOCK_REVIEW",
    "ATOMIC_INGRESS_SWITCH_AND_ROLLBACK",
}
OUT=None
NET=None
CREATED=[]
RESULT={}
ENVFILES=[]
PLAN=None
PREFIX=None

def say(x):print(x,flush=True)
def run(*args,data=None,timeout=90,check=True):
    p=subprocess.run(args,input=data,capture_output=True,timeout=timeout)
    if check and p.returncode:
        log=OUT/("private-error-"+secrets.token_hex(4)+".log")
        log.write_bytes(p.stdout+b"\n"+p.stderr)
        raise RuntimeError("COMMAND_FAILED:"+args[0]+":"+str(p.returncode)+":private_log="+str(log))
    return p.stdout if check else p
def inspect(name):return json.loads(run(*D,"inspect",name))[0]
def image(name):return json.loads(run(*D,"image","inspect",name))[0]
def env(c):return dict(x.split("=",1) for x in c["Config"].get("Env",[]) if "=" in x)
def jsonread(path):return json.loads(path.read_text())
def digest(path):
    with path.open("rb") as f:
        h=hashlib.sha256()
        for chunk in iter(lambda:f.read(1048576),b""):h.update(chunk)
    return h.hexdigest()
def verify_live():
    for n,cid in PLAN["production_container_ids"].items():
        c=inspect(n)
        if c["Id"]!=cid or not c["State"]["Running"]:
            raise RuntimeError("PRODUCTION_RUNTIME_DRIFT:"+n)
    db=inspect("df-pg-recovery-stage")
    if db["Id"]!=PLAN["production_db_container_id"] or not any(
        m.get("Name")=="desifaces-recovery-pg16-stage" for m in db["Mounts"]):
        raise RuntimeError("PRODUCTION_DATABASE_DRIFT")
    return db
def envfile(name,e):
    p=OUT/(name+".env")
    for k,v in e.items():
        if not re.fullmatch(r"[A-Za-z_][A-Za-z_0-9]*",k) or any(c in v for c in "\r\n\x00"):
            raise RuntimeError("UNSAFE_CLONE_ENV_FORMAT:"+name+":"+k)
    p.write_text("".join(k+"="+v+"\n" for k,v in e.items()))
    ENVFILES.append(p)
    return str(p)

def create(name,im,extra,args=(),shared=()):
    # Names are generated, scope is isolated, no host ports, no restart policy,
    # no network namespace sharing and no mount of any production volume.
    n=PREFIX+"-"+name
    if run(*D,"inspect",n,check=False).returncode==0:raise RuntimeError("OFFLINE_NAME_COLLISION")
    CREATED.append(n)
    run(*D,"create","--pull=never","--network",NET,"--name",n,
        "--label","desifaces.purpose=final-release-qualification",
        "--label","desifaces.run="+PREFIX,"--restart=no",
        "--no-healthcheck","--pids-limit","256",*extra,im,*args)
    c=inspect(n)
    assert c["Config"]["Labels"]["desifaces.run"]==PREFIX
    assert c["HostConfig"]["NetworkMode"]==NET and not c["HostConfig"].get("PortBindings")
    assert not c["HostConfig"].get("Privileged") and not c["HostConfig"].get("Devices")
    for m in c.get("Mounts",[]):
        if m["Type"]=="bind" and (m["Source"],m["Destination"]) in shared and not m["RW"]:
            continue
        if m["Type"]=="volume" and m.get("Name") and m["Name"] not in LIVE_VOLUMES:
            # Anonymous volumes auto-created by the image only.
            if re.fullmatch(r"[a-f0-9]{64}",m["Name"]):continue
        raise RuntimeError("UNEXPECTED_CLONE_MOUNT:"+name)
    run(*D,"start",n)
    c=inspect(n)
    assert set(c["NetworkSettings"]["Networks"])=={NET}
    return n

def restore(db_image,pw):
    r=jsonread(RESTORE)
    sr=jsonread(DDL.with_name("migration-rehearsal-receipt.json"))
    rr=jsonread(PRE/"route-rehearsal-receipt.json")
    route=PRE/"additive-pilot-route.sql"
    if not r["schema_text_match"] or digest(BASE)!=r["archive_sha256"]:
        raise RuntimeError("BACKUP_IDENTITY_MISMATCH")
    if not all(sr.get(k) for k in ("existing_rows_preserved","existing_schema_preserved","new_objects_equivalent")):
        raise RuntimeError("SCHEMA_REHEARSAL_REQUIRED")
    if digest(route)!=rr["route_sql_sha256"] or rr["offline_route_and_worker_sql"]!="PASS":
        raise RuntimeError("ROUTE_REHEARSAL_IDENTITY_MISMATCH")
    n=create("db",db_image,["--cpus","0.75","--memory","1g","--network-alias","desifaces-db",
        "--env-file",envfile("db",{"POSTGRES_USER":"desifaces_admin","POSTGRES_DB":"desifaces","POSTGRES_PASSWORD":pw})])
    for _ in range(60):
        p=run(*D,"exec",n,"pg_isready","-h","127.0.0.1","-U","desifaces_admin","-d","desifaces",check=False)
        if not p.returncode:break
        time.sleep(2)
    else:raise RuntimeError("CLONE_DB_NOT_READY")
    with BASE.open("rb") as f,(OUT/"private-restore.log").open("wb") as log:
        subprocess.run([*D,"exec","-i",n,"pg_restore","--exit-on-error","--single-transaction",
          "--no-owner","--no-privileges","-U","desifaces_admin","-d","desifaces"],
          stdin=f,stdout=log,stderr=subprocess.STDOUT,timeout=900,check=True)
    sql=DDL.read_bytes()+b"\nSET application_name='desifaces_prod_route_pilot_migration';\n"+route.read_bytes()
    run(*D,"exec","-i",n,"psql","-X","-q","-v","ON_ERROR_STOP=1","-U","desifaces_admin","-d","desifaces",data=sql,timeout=180)
    say("ISOLATED_RESTORE_AND_ADDITIVE_SCHEMA=PASS")
    RESULT["isolated_restore"]="PASS"
    return n

def family(n):return "web" if n=="df-web-dev" else n.removeprefix("df-svc-")

def clone_env(e,pw,secret,aliases):
    """Use synthetic credentials and only known local service destinations."""
    dburl="postgresql://desifaces_admin:"+pw+"@desifaces-db:5432/desifaces"
    out={}
    for k,v in e.items():
        if not isinstance(v,str):raise RuntimeError("INVALID_ENV_VALUE_TYPE:"+k)
        up=k.upper()
        if up in ("DATABASE_URL","DF_DATABASE_URL","POSTGRES_URL","DB_URL") or v.startswith(("postgres://","postgresql://","postgresql+")):
            out[k]=dburl
        elif v.startswith(("redis://","rediss://")) or up in ("REDIS_URL","DF_REDIS_URL"):
            try:path=urlsplit(v).path
            except ValueError:path=""
            out[k]="redis://desifaces-redis:6379"+(path if re.fullmatch(r"/[0-9]+",path or "") else "/0")
        elif up in ("DB_PASSWORD","POSTGRES_PASSWORD","DATABASE_PASSWORD","PGPASSWORD"):out[k]=pw
        elif "CONNECTION_STRING" in up:
            out[k]="DefaultEndpointsProtocol=https;AccountName=isolatedtest;AccountKey="+base64.b64encode(b"x"*64).decode()+";EndpointSuffix=core.windows.net" if "STORAGE" in up or "BLOB" in up else "isolated-test"
        elif re.search(r"SECRET|PASSWORD|PASSWD|BEARER|TOKEN|CREDENTIAL|PRIVATE_KEY|API_KEY|ACCOUNT_KEY|SIGNING_KEY|ACCESS_KEY|CLIENT_KEY|DSN|FAL_KEY|AZURE_OPENAI_KEY",up):
            # Keep secret names, never the production secret.
            out[k]=secret
        elif up in ("DB_HOST","POSTGRES_HOST","DATABASE_HOST","PGHOST"):out[k]="desifaces-db"
        elif up in ("DB_USER","POSTGRES_USER","DATABASE_USER","PGUSER"):out[k]="desifaces_admin"
        elif up in ("DB_NAME","POSTGRES_DB","DATABASE_NAME","PGDATABASE"):out[k]="desifaces"
        elif up=="REDIS_HOST":out[k]="desifaces-redis"
        elif re.match(r"^https?://",v,re.I):
            try:
                u=urlsplit(v)
                if u.hostname in aliases and not u.username and not u.password:
                    out[k]=urlunsplit(("http",u.netloc,u.path,"",""))
                else:out[k]="http://unreachable.invalid"
            except ValueError:out[k]="http://unreachable.invalid"
        elif any(x in v for x in "\n\r\x00"):out[k]="isolated-test"
        else:out[k]=v
    out.update(DATABASE_URL=dburl,DF_DATABASE_URL=dburl,REDIS_URL="redis://desifaces-redis:6379/0",
        JWT_SECRET=secret,JWT_HMAC_SECRET=secret,
        PYTHONDONTWRITEBYTECODE="1",NEXT_TELEMETRY_DISABLED="1",
        HTTP_PROXY="",HTTPS_PROXY="",ALL_PROXY="",NO_PROXY="*",
        http_proxy="",https_proxy="",all_proxy="",no_proxy="*")
    return out

def contract(r,im):
    result={}
    for k in ("Entrypoint","Cmd"):
        c=r["command"].get(k,{"image_default":True})
        if c.get("review"):raise RuntimeError("COMMAND_REVIEW")
        result[k]=im["Config"].get(k) if c.get("image_default") else c.get("override")
    return result

# Probe from an explicit test process inside each container. No external HTTP.
PYPROBE="""import json,sys,urllib.request
u='http://127.0.0.1:'+sys.argv[1]+sys.argv[2]
with urllib.request.urlopen(u,timeout=5) as r:
 b=r.read(4000000)
 if r.status!=200:raise RuntimeError('status')
 if sys.argv[2]!='/auth/login':
  j=json.loads(b)
  if sys.argv[2]=='/openapi.json':
   assert isinstance(j.get('paths'),dict)
  elif sys.argv[2]=='/api/music/catalog':
   for key in ('modes','band_packs','scene_packs','camera_edits','duet_layouts'):
    assert isinstance(j.get(key),list) and j[key]
  elif 'countries' in sys.argv[2]:
   rows=j if isinstance(j,list) else j.get('countries',j.get('items',j.get('data',[])))
   assert isinstance(rows,list) and len(rows)>=200
 print('PASS')
"""
NODEPROBE="""fetch('http://127.0.0.1:'+process.argv[1]+process.argv[2],{redirect:'manual'}).then(async r=>{if(r.status!==200)process.exit(2);const b=await r.text();if(b.length<100)process.exit(3);console.log('PASS')}).catch(()=>process.exit(1))"""
def check(n,port,path,web=False,attempts=1):
    for _ in range(attempts):
        c=inspect(n)
        if not c["State"]["Running"]:return False
        args=["node","-e",NODEPROBE,str(port),path] if web else ["python","-c",PYPROBE,str(port),path]
        p=run(*D,"exec",n,*args,timeout=10,check=False)
        if not p.returncode and b"PASS" in p.stdout:return True
        time.sleep(2)
    return False
def save_logs(name):
    p=run(*D,"logs","--tail","80",name,check=False)
    (OUT/(name+"-private.log")).write_bytes(p.stdout+b"\n"+p.stderr)

def candidate_shared_mounts(record):
    allowed=[]
    root=(CANDIDATE/"effective-shared").resolve()
    for m in record.get("mounts",[]):
        if m.get("type")!="bind":continue
        src=Path(m["source"]);target=m["target"]
        # Only the exact candidate's immutable staged shared source.
        if not src.is_absolute() or src.is_symlink() or not src.resolve().is_relative_to(root):
            # Non-code mounts (caches, logs, etc.) are deliberately excluded
            # from the isolated test. They must still be reviewed for cutover.
            if "/app/services/shared" in target or "desifaces_shared" in target:
                raise RuntimeError("UNVERIFIED_CANDIDATE_SHARED_SOURCE")
            continue
        if m.get("rw") or not src.exists() or not target.startswith("/app/") or ".." in Path(target).parts:
            raise RuntimeError("UNSAFE_CANDIDATE_SHARED_MOUNT")
        allowed.append((str(src),target))
    return allowed

def validate_candidate(man,final,receipt,db):
    if man.get("activation_authorized") is not False or final.get("activation_authorized") is not False:
        raise RuntimeError("INACTIVE_CANDIDATE_REQUIRED")
    if set(final["targets"])!=set(LOCK["production"]["canonical_container_names"]):
        raise RuntimeError("CANONICAL_CONTAINER_SET_DRIFT")
    expected={("df-web-dev" if n=="df-web-prod" else n) for n in final["targets"] if n.startswith("df-svc-") or n=="df-web-prod"}
    if set(man["services"])!=expected or len(expected)!=27:
        raise RuntimeError("CANDIDATE_SERVICE_SET_DRIFT")
    if receipt.get("production_deployment")!="NOT_STARTED" or not receipt.get("offline_imports_verified"):
        raise RuntimeError("CANDIDATE_IMAGE_RECEIPT_REQUIRED")
    if receipt["database_container_id"]!=db["Id"] or receipt["existing_container_ids"]!=LIVE_SNAPSHOT:
        raise RuntimeError("CANDIDATE_LIVE_BASELINE_DRIFT")
    for n,r in man["services"].items():
        k="df-web-prod" if n=="df-web-dev" else n
        t=final["targets"][k]
        if r.get("remaining") or t.get("remaining") or r["image"]!=t["image"] or r["env_file"]!=t["env_file"] or r["command"]!=t["command"] or r["mounts"]!=t["mounts"]:
            raise RuntimeError("CANDIDATE_MANIFEST_DRIFT:"+n)
        if not re.fullmatch(r"sha256:[0-9a-f]{64}",r["image"]) or image(r["image"])["Id"]!=r["image"]:
            raise RuntimeError("CANDIDATE_IMAGE_IDENTITY_DRIFT:"+n)
        if Path(r["env_file"]).name!=r["env_file"]:raise RuntimeError("UNSAFE_ENV_FILE")
        f=CANDIDATE/r["env_file"]
        if not f.is_file() or f.is_symlink() or f.stat().st_mode&0o077:
            raise RuntimeError("INACTIVE_ENV_NOT_PRIVATE:"+n)
        candidate_shared_mounts(r)
    for n,i in receipt["new_images"].items():
        if man["services"][n]["image"]!=i:raise RuntimeError("BUILT_IMAGE_DRIFT:"+n)
    if man["services"]["df-svc-assistant"]["image"]!=receipt["piku"] or receipt["piku"]!=LOCK["backend"]["assistant_observed_dev_image"]:
        raise RuntimeError("PIKU_FROZEN_IMAGE_DRIFT")
    say("EXACT_CONSOLIDATED_29_CONTAINER_CANDIDATE=PASS")

def api_stack(man,final,pw,only=None):
    routes=PLAN["production_routes"]
    runtime=jsonread(SOURCE/"source-evidence.json")["runtime"]
    configs=man["services"]
    aliases={"desifaces-db","desifaces-redis"}
    enabled={n:r for n,r in configs.items() if final["targets"]["df-web-prod" if n=="df-web-dev" else n]["role"]=="api_or_web"}
    if set(map(family,enabled))!=set(PORTS)|{"web"}:
        raise RuntimeError("API_SET_DRIFT")
    for n in enabled:
        role=family(n)
        aliases.update((n,"svc-"+role,role))
        if role in routes:aliases.add(routes[role])
    synthetic=secrets.token_urlsafe(48)
    internal=secrets.token_urlsafe(48)
    running={}
    for n,r in enabled.items():
        role=family(n)
        if only is not None and role not in only:continue
        try:
            im=image(r["image"])
            e=env(im)
            e.update(jsonread(CANDIDATE/r["env_file"]))
            e=clone_env(e,pw,synthetic,aliases)
            # These flags apply only in the isolated network. Production
            # payment/provider configuration stays exactly unchanged.
            e.update(DF_PAYMENT_GATEWAY_ENABLED="false",DF_APPLE_IAP_ENABLE="false",DF_GOOGLE_PLAY_IAP_ENABLE="false",GOOGLE_PLAY_VALIDATE_PURCHASES="0",DF_PRICING_INTERNAL_BEARER=internal,SVC_TO_SVC_BEARER=internal)
            if role=="music":e.update(AZURE_STORAGE_AUTO_CREATE_CONTAINER="false",FAL_KEY="isolated-test")
            if role=="pricing":e.update(DF_OFFLINE_PRICING_ACCEPTANCE="1")
            if role=="assistant":e.update(OPENAI_API_KEY=synthetic,DF_OFFLINE_GATEWAY_ACCEPTANCE="1")
            cmd=contract(r,im)
            extra=["--cpus","0.40","--memory","1536m" if role=="web" else "1024m",
                "--env-file",envfile(n,e),"--network-alias",n,"--network-alias","svc-"+role,"--network-alias",role]
            if role in routes and routes[role] not in (n,"svc-"+role,role):extra+=["--network-alias",routes[role]]
            rt=runtime.get(n,{})
            if role=="assistant":rt={"working_dir":im["Config"].get("WorkingDir"),"user":im["Config"].get("User")}
            if rt.get("working_dir"):extra+=["--workdir",rt["working_dir"]]
            if rt.get("user"):extra+=["--user",rt["user"]]
            ep=cmd["Entrypoint"] or []
            args=list(cmd["Cmd"] or [])
            extra+=["--entrypoint",ep[0] if ep else ""]
            args=ep[1:]+args
            shared=candidate_shared_mounts(r)
            for src,target in shared:extra+=["--mount","type=bind,source="+src+",target="+target+",readonly"]
            name=create(role,r["image"],extra,args,shared)
            port=e.get("PORT") or PORTS.get(role) or (3000 if role=="web" else None)
            if not port or not str(port).isdigit() or not 1<=int(port)<=65535:raise RuntimeError("API_PORT_UNRESOLVED")
            running[role]=(name,int(port))
            say("EXACT_CANDIDATE_API_STARTED="+role)
        except Exception as exc:
            RESULT[n]="START_FAILED";BLOCKERS.add("ISOLATED_START:"+n)
            say("ISOLATED_API_START_FAILED="+n+":"+type(exc).__name__)
    for role,(name,port) in running.items():
        web=role=="web"
        try:ok=check(name,port,"/auth/login" if web else "/api/health",web,attempts=30)
        except Exception:ok=False
        RESULT[role+"_health"]="PASS" if ok else "FAIL"
        say("ISOLATED_SERVICE_HEALTH="+role+":"+RESULT[role+"_health"])
        if not ok:
            BLOCKERS.add("ISOLATED_HEALTH:"+role)
            save_logs(name)
            continue
        if not web:
            try:api=check(name,port,"/openapi.json")
            except Exception:api=False
            RESULT[role+"_openapi"]="PASS" if api else "FAIL"
            say("ISOLATED_OPENAPI="+role+":"+RESULT[role+"_openapi"])
            if not api:BLOCKERS.add("ISOLATED_OPENAPI:"+role)
        if role=="face":
            try:ok=check(name,port,"/api/face/config/countries?language=en")
            except Exception:ok=False
            RESULT["face_country_catalog"]="PASS" if ok else "FAIL"
            say("ISOLATED_FACE_COUNTRY_CATALOG="+RESULT["face_country_catalog"])
            if not ok:BLOCKERS.add("FACE_COUNTRY_CATALOG")
        if role=="assistant":
            # /api/ready verifies database, Redis, model construction and knowledge.
            ok=check(name,port,"/api/ready",attempts=3)
            RESULT["piku_readiness"]="PASS" if ok else "FAIL"
            say("ISOLATED_PIKU_READINESS="+RESULT["piku_readiness"])
            if not ok:BLOCKERS.add("PIKU_READINESS")
        if role=="music":
            ok=check(name,port,"/api/music/catalog",attempts=3)
            RESULT["music_catalog"]="PASS" if ok else "FAIL"
            if not ok:BLOCKERS.add("MUSIC_CATALOG")
    for n,r in configs.items():
        if only is not None or n in enabled:continue
        # Do not consume restored queues. Validate image/command, not live polling.
        try:contract(r,image(r["image"]))
        except Exception:BLOCKERS.add("WORKER_CONTRACT:"+n);continue
        say("WORKER_IMAGE_AND_COMMAND_PRESENT="+n)
    return running

# Compare imported runtime source with the exact Git blob identities, not
# mutable container tags or local source copies. Produce a fresh real Face
# pricing request from the installed resolver itself.
PRICING_SOURCE_PROBE=r"""
import hashlib,importlib,inspect,json,sys
from pathlib import Path
lock=json.loads(sys.argv[1]);role=sys.argv[2]
for module,entry in lock.items():
    m=importlib.import_module(module)
    b=Path(inspect.getsourcefile(m)).read_bytes()
    blob=hashlib.sha1(b"blob "+str(len(b)).encode()+b"\0"+b).hexdigest()
    if blob!=entry["blob"]:
        print("RUNTIME_GIT_SOURCE_MISMATCH="+module+":"+blob,flush=True)
        raise SystemExit(2)
    print("RUNTIME_GIT_SOURCE_MATCH="+module+":"+blob,flush=True)
if role=="face":
    from app.services.face_pricing import resolve_face_pricing
    result=resolve_face_pricing({"num_variants":1,"aspect_ratio":"1:1","provider":"openai"})
    print("CURRENT_FACE_CONTRACT="+json.dumps(result),flush=True)
"""
def run_current_pricing(running):
    lock=jsonread(ROOT/"pricing-contract-lock.json")
    assert lock["repository"]=="prasshanthshankar-afk/desifaces_backend"
    assert lock["revision"]==LOCK["backend"]["saved_workflow_source_base"]
    assert all(RESULT.get(n+"_health")=="PASS" for n in ("pricing","face"))
    assert all(RESULT.get(n+"_openapi")=="PASS" for n in ("pricing","face"))
    resolved=None
    for role in ("face","pricing"):
        name,_=running[role]
        p=run(*D,"exec",name,"python","-c",PRICING_SOURCE_PROBE,json.dumps(lock[role]),role,timeout=45,check=False)
        (OUT/(role+"-git-source-probe.log")).write_bytes(p.stdout+b"\n"+p.stderr)
        for line in p.stdout.decode(errors="replace").splitlines():
            if re.fullmatch(r"RUNTIME_GIT_SOURCE_(?:MATCH|MISMATCH)=[a-zA-Z0-9_.]+:[a-f0-9]{40}",line):say(line)
            elif role=="face" and line.startswith("CURRENT_FACE_CONTRACT="):
                resolved=json.loads(line.split("=",1)[1])
        if p.returncode:
            say("PRIVATE_SOURCE_PROBE_LOG="+str(OUT/(role+"-git-source-probe.log")))
            raise RuntimeError("PRICING_RUNTIME_GIT_SOURCE_PARITY_FAILED:"+role)
        # Verify every expected import, not just the process exit code.
        for module,entry in lock[role].items():
            assert ("RUNTIME_GIT_SOURCE_MATCH="+module+":"+entry["blob"]).encode() in p.stdout
    assert isinstance(resolved,dict)
    say("PRICING_RUNTIME_GIT_SOURCE_PARITY=PASS")
    name,_=running["pricing"]
    return run(*D,"exec","-i",name,"python","-",json.dumps(resolved),
               data=(ROOT/"real-pricing-api-acceptance.py").read_bytes(),timeout=300,check=False)

def run_acceptance(running):
    # The scripts run only in isolated candidate services; no real secret.
    if all(RESULT.get(n+"_health")=="PASS" for n in ("pricing","face")):
        try:
            p=run_current_pricing(running)
            (OUT/"private-pricing-acceptance.log").write_bytes(p.stdout+b"\n"+p.stderr)
            ok=p.returncode==0 and b"REAL_PRICEBOOK_RESERVATION_LEDGER_API_ACCEPTANCE=PASS" in p.stdout
        except Exception:
            ok=False
        RESULT["isolated_real_pricing_api"]="PASS" if ok else "FAIL"
        say("EXACT_CANDIDATE_PRICING_API_LEDGER="+RESULT["isolated_real_pricing_api"])
        if not ok:BLOCKERS.add("EXACT_CANDIDATE_PRICING_API_LEDGER")
    else:BLOCKERS.add("EXACT_CANDIDATE_PRICING_API_LEDGER")
    needed=("audio","assistant","web","core","dashboard","pricing")
    if all(RESULT.get(n+"_health")=="PASS" for n in needed) and RESULT.get("piku_readiness")=="PASS":
        name,_=running["assistant"]
        p=run(*D,"exec","-i",name,"python","-",str(running["web"][1]),data=(ROOT/"test-isolated-authenticated-gateway.py").read_bytes(),timeout=300,check=False)
        (OUT/"private-authenticated-gateway.log").write_bytes(p.stdout+b"\n"+p.stderr)
        for gate in ("WEB_APPROVED_NAVIGATION","WEB_AUDIO_COHORT","WEB_PRICING_BALANCE","WEB_PIKU_PRIVACY","WEB_PIKU_BALANCE"):
            ok=(gate+"=PASS").encode() in p.stdout
            RESULT[gate]="PASS" if ok else "FAIL"
            say(gate+"="+RESULT[gate])
            if not ok:BLOCKERS.add(gate)
        if p.returncode:BLOCKERS.add("AUTHENTICATED_GATEWAY_TEST")
    else:BLOCKERS.add("AUTHENTICATED_GATEWAY_TEST")

def cleanup():
    errors=[]
    for n in reversed(CREATED):
        try:
            p=run(*D,"inspect",n,check=False)
            if p.returncode:
                if b"No such object" in p.stderr or b"No such container" in p.stderr:continue
                errors.append(n);continue
            c=json.loads(p.stdout)[0]
            if c["Config"]["Labels"].get("desifaces.run")!=PREFIX:
                errors.append(n);continue
            p=run(*D,"rm","-f","-v",n,check=False)
            if p.returncode:errors.append(n)
        except Exception:errors.append(n)
    if NET:
        p=run(*D,"network","rm",NET,check=False)
        if p.returncode:errors.append(NET)
    for p in ENVFILES:p.unlink(missing_ok=True)
    say("OFFLINE_REHEARSAL_CLEANUP="+("FAIL" if errors else "PASS"))
    if errors:BLOCKERS.add("OFFLINE_CLEANUP_REVIEW")

def cutover_evidence():
    # Count statuses only: no user IDs, prompts, media URLs, or records and
    # no updates to reservations, leases, workflows or job queues.
    def sql(q):
        p=run(*D,"exec","-i",LOCK["production"]["database_container"],"sh","-c",
            'psql -X -qAt -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$POSTGRES_DB"',
            data=("BEGIN READ ONLY; SET LOCAL statement_timeout='5s'; "+q+"; ROLLBACK;").encode(),timeout=15,check=False)
        if p.returncode:raise RuntimeError("QUEUE_READONLY_QUERY_FAILED")
        return p.stdout.decode().splitlines()
    rows=[];errors=[]
    columns=sql("""SELECT table_schema,table_name,column_name FROM information_schema.columns
        WHERE table_schema IN ('public','core') AND column_name IN ('status','state','job_status','run_status','queue_status')
        AND table_name ~* '(job|queue|workflow|stage|run|reservation|attempt|batch|schedule|outbox)'
        ORDER BY table_schema,table_name,column_name""")
    for line in columns:
        bits=line.split("|")
        if len(bits)!=3 or not all(re.fullmatch(r"[a-z_][a-z0-9_]*",x) for x in bits):continue
        schema,table,col=bits
        try:
            counts=[]
            for val in sql(f"SELECT {col}::text, count(*) FROM {schema}.{table} GROUP BY 1 ORDER BY 1"):
                a=val.split("|")
                if len(a)==2 and re.fullmatch(r"[A-Za-z0-9_. -]{0,80}",a[0]) and a[1].isdigit():
                    counts.append({"state":a[0],"count":int(a[1])})
            rows.append({"table":schema+"."+table,"column":col,"counts":counts})
        except Exception:errors.append(schema+"."+table)
    nginx=run("sudo","-n","nginx","-t",check=False,timeout=15)
    path="/etc/nginx/sites-enabled/desifaces-production-ingress.conf"
    checksum=run("sudo","-n","sha256sum",path,check=False,timeout=10)
    h=checksum.stdout.decode().split()
    ingress={"nginx_config_test":"PASS" if nginx.returncode==0 else "FAIL",
             "ingress_config_sha256":h[0] if checksum.returncode==0 and h and re.fullmatch(r"[0-9a-f]{64}",h[0]) else None}
    return {"status_inventory":rows,"query_errors":errors,"all_worker_queues_drained":False,
            "ingress":ingress,"live_database_changed":False}

def main():
    global OUT,NET,PLAN,PREFIX,LIVE_VOLUMES,CANDIDATE,LIVE_SNAPSHOT
    if not __debug__:raise SystemExit("PYTHON_OPTIMIZATION_FORBIDDEN")
    if socket.gethostname().split(".")[0]!=LOCK["production"]["host"]:
        raise SystemExit("PRODUCTION_HOST_REQUIRED")
    if len(sys.argv)!=2:raise SystemExit("CONSOLIDATED_CANDIDATE_DIRECTORY_REQUIRED")
    os.umask(0o077)
    CANDIDATE=Path(sys.argv[1]).resolve()
    if CANDIDATE.parent!=HOME or not CANDIDATE.name.startswith("desifaces-consolidated-stage-"):
        raise SystemExit("INVALID_CANDIDATE_DIRECTORY")
    OUT=Path(tempfile.mkdtemp(prefix="desifaces-consolidated-qualification-",dir=HOME))
    say("QUALIFICATION_DIRECTORY="+str(OUT))
    PLAN=jsonread(STAGE/"candidate-manifest.json")
    db=verify_live()
    LIVE_SNAPSHOT={n:inspect(n)["Id"] for n in run(*D,"ps","--format","{{.Names}}").decode().splitlines()}
    LIVE_VOLUMES={m.get("Name") for n in LIVE_SNAPSHOT for m in inspect(n).get("Mounts",[]) if m["Type"]=="volume"}
    manifest=CANDIDATE/"inactive-release-manifest.json"
    finalpath=CANDIDATE/"final-container-set.json"
    receiptpath=CANDIDATE/"candidate-image-receipt.json"
    initial_hashes={}
    test_blockers=None
    try:
        man=jsonread(manifest);final=jsonread(finalpath);receipt=jsonread(receiptpath)
        validate_candidate(man,final,receipt,db)
        initial_hashes={p.name:digest(p) for p in (manifest,finalpath,receiptpath)}
        for r in man["services"].values():
            p=CANDIDATE/r["env_file"];initial_hashes[p.name]=digest(p)
        baseline_blockers=set(BLOCKERS)
        read=Path("/proc/meminfo").read_text()
        avail=int(re.search(r"MemAvailable:\s+(\d+)",read).group(1))
        if avail<20*1024*1024 or shutil.disk_usage("/").free<15*1024**3 or os.getloadavg()[0]>max(2,os.cpu_count()/2):
            raise RuntimeError("INSUFFICIENT_PRODUCTION_RESOURCE_HEADROOM")
        PREFIX="df-consolidated-offline-"+secrets.token_hex(5)
        net=PREFIX+"-net"
        run(*D,"network","create","--internal","--label","desifaces.run="+PREFIX,net)
        NET=net
        ni=json.loads(run(*D,"network","inspect",NET))[0]
        assert ni["Internal"] and not ni.get("Containers")
        pw=secrets.token_urlsafe(32)
        restore(db["Image"],pw)
        redis=inspect("df-redis-recovery-stage")
        create("redis",redis["Image"],["--cpus","0.2","--memory","256m","--network-alias","desifaces-redis"],["redis-server","--save","","--appendonly","no"])
        running=api_stack(man,final,pw)
        run_acceptance(running)
        test_blockers=set(BLOCKERS)-baseline_blockers
        mandatory=("isolated_restore","isolated_real_pricing_api","piku_readiness","face_country_catalog","music_catalog",
          "WEB_APPROVED_NAVIGATION","WEB_AUDIO_COHORT","WEB_PRICING_BALANCE","WEB_PIKU_PRIVACY","WEB_PIKU_BALANCE")
        for gate in mandatory:
            if RESULT.get(gate)!="PASS":test_blockers.add("ISOLATED_GATE:"+gate)
        BLOCKERS.update(test_blockers)
    except Exception as exc:
        BLOCKERS.add("QUALIFICATION_EXECUTION:"+type(exc).__name__)
        (OUT/"private-qualification-error.txt").write_text(str(exc))
        say("QUALIFICATION_EXECUTION_ERROR="+type(exc).__name__)
    finally:
        cleanup()
        try:
            verify_live()
            now={n:inspect(n)["Id"] for n in run(*D,"ps","--format","{{.Names}}").decode().splitlines()}
            if now!=LIVE_SNAPSHOT:raise RuntimeError("LIVE_SET_DRIFT")
            if any(digest(CANDIDATE/k)!=v for k,v in initial_hashes.items()):raise RuntimeError("CANDIDATE_MANIFEST_CHANGED")
            say("LIVE_PRODUCTION_CONTAINERS_UNCHANGED=PASS")
        except Exception:
            BLOCKERS.add("LIVE_RUNTIME_DRIFT_REVIEW");say("LIVE_PRODUCTION_CONTAINERS_UNCHANGED=REVIEW")
        if "LIVE_RUNTIME_DRIFT_REVIEW" not in BLOCKERS:
            try:
                ev=cutover_evidence()
                (OUT/"read-only-cutover-evidence.json").write_text(json.dumps(ev,indent=2))
                say("READONLY_QUEUE_AND_INGRESS_EVIDENCE="+str(OUT/"read-only-cutover-evidence.json"))
                say("QUEUE_STATUS_TABLES="+str(len(ev["status_inventory"])))
                say("QUEUE_QUERY_ERRORS="+json.dumps(ev["query_errors"]))
                say("NGINX_CONFIG_TEST="+ev["ingress"]["nginx_config_test"])
            except Exception:
                BLOCKERS.add("CUTOVER_EVIDENCE_REVIEW")
                say("READONLY_CUTOVER_EVIDENCE=REVIEW")
        passed=test_blockers is not None and not test_blockers and not any(x.startswith(("OFFLINE_CLEANUP","LIVE_RUNTIME_DRIFT")) for x in BLOCKERS)
        (OUT/"qualification-receipt.json").write_text(json.dumps({"candidate_directory":str(CANDIDATE),"candidate_manifest_sha256":initial_hashes,
            "results":RESULT,"blockers":sorted(BLOCKERS),"isolated_candidate_acceptance":"PASS" if passed else "FAIL",
            "activation_authorized":False,"production_deployment":"NOT_STARTED","live_db_writes_by_this_script":False},indent=2))
        say("RECEIPT="+str(OUT/"qualification-receipt.json"))
        say("EXACT_CANDIDATE_ISOLATED_ACCEPTANCE="+("PASS" if passed else "FAIL"))
        say("REMAINING_LIVE_RELEASE_GATES="+json.dumps(sorted(BLOCKERS)))
        say("LIVE_DATABASE_MODIFIED_BY_RELEASE=NO")
        say("PRODUCTION_DEPLOYMENT=NOT_STARTED")
    return 0 if passed else 2

if __name__=="__main__":
    sys.exit(main())
