#!/usr/bin/env python3
"""One guarded release qualification. No live cutover or production DB writes.

Only disposable, resource-capped containers on a private internal network.
This intentionally cannot declare provider, pricing, worker, or public ingress
acceptance from isolated API health checks.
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
STAGE=HOME/"desifaces-prod-app-staging-jih_z0hd"
SOURCE=STAGE/"source-parity-9a7p17ry"
PRE=HOME/"desifaces-prod-pilot-prerequisites-ia9_7sj_"
BASE=HOME/"desifaces-prod-baseline-20261216T181928Z/desifaces-production.dump"
RESTORE=HOME/"desifaces-prod-rehearsal-20261216T211117Z-c4ee116070/restore-receipt.json"
DDL=HOME/"desifaces-prod-schema-rehearsal-qftwgemg/additive-offline-candidate.sql"
D=["sudo","-n","docker"]
PORTS={"core":8000,"fusion":8002,"face":8003,"audio":8004,
       "dashboard":8005,"fusion-extension":8006,"commerce":8008,
       "pricing":8009,"director":8011,"assistant":8012}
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

def create(name,im,extra,args=(),shared=False):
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
        if shared and m["Type"]=="bind" and m["Source"]==str(SOURCE/"effective-shared") and m["Destination"]=="/app/services/shared" and not m["RW"]:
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
        elif re.search(r"SECRET|PASSWORD|PASSWD|BEARER|TOKEN|CREDENTIAL|PRIVATE_KEY|API_KEY|ACCOUNT_KEY|SIGNING_KEY|ACCESS_KEY|CLIENT_KEY|DSN",up):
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
        PYTHONDONTWRITEBYTECODE="1",NEXT_TELEMETRY_DISABLED="1")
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

def api_stack(man,config,pw):
    routes=PLAN["production_routes"]
    runtime=jsonread(SOURCE/"source-evidence.json")["runtime"]
    configs=man["services"]
    aliases={"desifaces-db","desifaces-redis"}
    enabled={n:r for n,r in configs.items() if n=="df-web-dev" or family(n) in PORTS or family(n) in ("music","marketing")}
    # Existing Piku is retained in production; this exercises its original
    # API image on the clone, not a not-yet-certified changed DEV version.
    assistant=routes.get("assistant")
    if assistant:
        c=inspect(assistant)
        enabled["df-svc-assistant"]={"image":c["Image"],"command":{"Cmd":{"override":c["Config"].get("Cmd")},"Entrypoint":{"override":c["Config"].get("Entrypoint")}}}
        runtime["df-svc-assistant"]={"ports":list((c["Config"].get("ExposedPorts") or {}).keys()),"mounts":[],"working_dir":c["Config"].get("WorkingDir"),"user":c["Config"].get("User")}
    for n in enabled:
        role=family(n)
        aliases.update((n,"svc-"+role,role))
        if role in routes:aliases.add(routes[role])
    synthetic=secrets.token_urlsafe(48)
    running={}
    for n,r in enabled.items():
        role=family(n)
        try:
            im=image(r["image"])
            e=env(im)
            e.update(env(inspect(assistant)) if n=="df-svc-assistant" else jsonread(config.parent/r["env_file"]))
            e=clone_env(e,pw,synthetic,aliases)
            cmd=contract(r,im)
            extra=["--cpus","0.30","--memory","1536m" if role=="web" else "768m",
                "--env-file",envfile(n,e),"--network-alias",n,"--network-alias","svc-"+role,"--network-alias",role]
            if role in routes and routes[role] not in (n,"svc-"+role,role):extra+=["--network-alias",routes[role]]
            rt=runtime.get(n,{})
            if rt.get("working_dir"):extra+=["--workdir",rt["working_dir"]]
            if rt.get("user"):extra+=["--user",rt["user"]]
            ep=cmd["Entrypoint"] or []
            args=list(cmd["Cmd"] or [])
            # Docker's --entrypoint override clears the image's default CMD,
            # so pass the exact effective command after the image.
            extra+=["--entrypoint",ep[0] if ep else ""]
            args=ep[1:]+args
            shared=any(m.get("target")=="/app/services/shared" for m in rt.get("mounts",[]))
            if shared:
                extra+=["--mount","type=bind,source="+str(SOURCE/"effective-shared")+",target=/app/services/shared,readonly"]
            name=create(role,r["image"],extra,args,shared)
            ports=rt.get("ports",[])
            port=e.get("PORT") or PORTS.get(role) or (ports[0].split("/")[0] if len(ports)==1 else None)
            if role=="web" and not port:port=3000
            if not port or not str(port).isdigit() or not 1<=int(port)<=65535:raise RuntimeError("API_PORT_UNRESOLVED")
            running[role]=(name,int(port))
            say("ISOLATED_API_STARTED="+role)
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
            RESULT[role+"_openapi"]="PASS" if api else "UNVERIFIED"
            say("ISOLATED_OPENAPI="+role+":"+RESULT[role+"_openapi"])
            if not api:BLOCKERS.add("ISOLATED_OPENAPI:"+role)
        if role=="face":
            try:ok=check(name,port,"/api/face/config/countries?language=en")
            except Exception:ok=False
            RESULT["face_country_catalog"]="PASS" if ok else "FAIL"
            say("ISOLATED_FACE_COUNTRY_CATALOG="+RESULT["face_country_catalog"])
            if not ok:BLOCKERS.add("FACE_COUNTRY_CATALOG")
    for n,r in configs.items():
        if n in enabled:continue
        # Never consume copied queued jobs; validate immutable image and
        # command contract only. Live worker acceptance remains mandatory.
        try:contract(r,image(r["image"]))
        except Exception:BLOCKERS.add("WORKER_CONTRACT:"+n);continue
        say("WORKER_IMAGE_AND_COMMAND_PRESENT="+n)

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

def main():
    global OUT,NET,PLAN,PREFIX,LIVE_VOLUMES
    if not __debug__:raise SystemExit("PYTHON_OPTIMIZATION_FORBIDDEN")
    if socket.gethostname().split(".")[0]!="desifaces-clean-os-20261110":
        raise SystemExit("PRODUCTION_HOST_REQUIRED")
    os.umask(0o077)
    OUT=Path(tempfile.mkdtemp(prefix="desifaces-final-release-qualification-",dir=HOME))
    say("QUALIFICATION_DIRECTORY="+str(OUT))
    PLAN=jsonread(STAGE/"candidate-manifest.json")
    db=verify_live()
    LIVE_VOLUMES={m.get("Name") for n in PLAN["production_container_ids"] for m in inspect(n).get("Mounts",[]) if m["Type"]=="volume"}
    try:
        p=subprocess.Popen([sys.executable,"-u",str(ROOT/"final-config-closure.py")],stdout=subprocess.PIPE,stderr=subprocess.STDOUT,text=True)
        manifest=None
        for line in p.stdout:
            say(line.rstrip())
            if line.startswith("FINAL_CONFIG_MANIFEST="):manifest=Path(line.strip().split("=",1)[1])
        if p.wait() or manifest is None:raise RuntimeError("FINAL_CONFIG_CLOSURE_FAILED")
        man=jsonread(manifest)
        if man["activation_authorized"] or not man["pilot_only"]:raise RuntimeError("INACTIVE_PILOT_REQUIRED")
        if man["production_database_container"]!=db["Id"]:raise RuntimeError("MANIFEST_DB_DRIFT")
        for n,r in man["services"].items():
            for k in r["remaining"]:BLOCKERS.add("CONFIG:"+n+":"+k)
        read=Path("/proc/meminfo").read_text()
        avail=int(re.search(r"MemAvailable:\s+(\d+)",read).group(1))
        if avail<18*1024*1024 or shutil.disk_usage("/").free<15*1024**3 or os.getloadavg()[0]>max(2,os.cpu_count()/2):
            raise RuntimeError("INSUFFICIENT_PRODUCTION_RESOURCE_HEADROOM")
        PREFIX="df-final-offline-"+secrets.token_hex(5)
        net=PREFIX+"-net"
        run(*D,"network","create","--internal","--label","desifaces.run="+PREFIX,net)
        NET=net
        ni=json.loads(run(*D,"network","inspect",NET))[0]
        assert ni["Internal"] and not ni.get("Containers")
        pw=secrets.token_urlsafe(32)
        restore(db["Image"],pw)
        redis=inspect("df-redis-recovery-stage")
        create("redis",redis["Image"],["--cpus","0.2","--memory","256m","--network-alias","desifaces-redis"],["redis-server","--save","","--appendonly","no"])
        api_stack(man,manifest,pw)
    except Exception as exc:
        BLOCKERS.add("QUALIFICATION_EXECUTION:"+type(exc).__name__)
        # Exception messages can contain configuration data; private record only.
        (OUT/"private-qualification-error.txt").write_text(str(exc))
        say("QUALIFICATION_EXECUTION_ERROR="+type(exc).__name__)
    finally:
        cleanup()
        try:verify_live();say("LIVE_PRODUCTION_CONTAINERS_UNCHANGED=PASS")
        except Exception:BLOCKERS.add("LIVE_RUNTIME_DRIFT_REVIEW");say("LIVE_PRODUCTION_CONTAINERS_UNCHANGED=REVIEW")
        (OUT/"qualification-receipt.json").write_text(json.dumps({"results":RESULT,"blockers":sorted(BLOCKERS),
           "activation_authorized":False,"production_deployment":"NOT_STARTED","live_db_writes_by_this_script":False},indent=2))
        say("RECEIPT="+str(OUT/"qualification-receipt.json"))
        say("FULL_PRODUCTION_CUTOVER_BLOCKED="+json.dumps(sorted(BLOCKERS)))
        say("LIVE_DATABASE_MODIFIED_BY_RELEASE=NO")
        say("PRODUCTION_DEPLOYMENT=NOT_STARTED")
    return 2

if __name__=="__main__":
    sys.exit(main())
