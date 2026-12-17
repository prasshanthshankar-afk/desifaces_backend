#!/usr/bin/env python3
"""Repair/test only the two failed isolated runtime contracts.

No live service restart, provider requests, or live DB writes.
Mount only certified, hash-verified shared source. No host secret mounts.
"""
import importlib.util
import json
import os
import re
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path, PurePosixPath

ROOT=Path(__file__).resolve().parent
spec=importlib.util.spec_from_file_location("qualification",ROOT/"final-release-qualification.py")
q=importlib.util.module_from_spec(spec)
spec.loader.exec_module(q)
HOME=Path.home()
PREVIOUS=HOME/"desifaces-final-release-qualification-zpkif_da"
CONFIG=HOME/"desifaces-final-release-config-2td2o3kh"/"inactive-release-manifest.json"
SERVICES=("df-svc-pricing","df-svc-music")
SOURCE=q.SOURCE/"effective-shared"
D=q.D

def say(s):print(s,flush=True)
def module_names(raw):
    return sorted(set(re.findall(r"""ModuleNotFoundError:\s*No module named ['"]([A-Za-z_][\w.]*)['"]""",raw)))
def shared_relative(source):
    if not source:return None
    parts=PurePosixPath(source).parts
    for i in range(len(parts)-1):
        if parts[i:i+2]==("services","shared"):
            rest=parts[i+2:]
            if ".." in rest:return None
            return Path(*rest)
    return None
def permitted_target(target):
    p=PurePosixPath(target)
    return p.is_absolute() and len(p.parts)>=3 and p.parts[:2]==("/","app") and ".." not in p.parts and not any(x.startswith(".") for x in p.parts[2:])

def certified_mounts(rt,hashes):
    output=[]
    for m in rt.get("mounts",[]):
        if m.get("type")!="bind":continue
        rel=shared_relative(m.get("source"))
        if rel is None or not permitted_target(m.get("target","")):continue
        src=SOURCE/rel
        if src.is_symlink() or not src.exists() or not src.resolve().is_relative_to(SOURCE.resolve()):
            raise RuntimeError("CERTIFIED_SHARED_MOUNT_MISSING")
        files=[src] if src.is_file() else sorted(p for p in src.rglob("*") if p.is_file())
        if not files:raise RuntimeError("EMPTY_SHARED_MOUNT")
        for f in files:
            if f.is_symlink() or not f.resolve().is_relative_to(SOURCE.resolve()):raise RuntimeError("UNSAFE_SHARED_MOUNT")
            k="effective-shared/"+f.relative_to(SOURCE).as_posix()
            if hashes.get(k)!=q.digest(f):raise RuntimeError("SHARED_SOURCE_HASH_MISMATCH")
        output.append((str(src),m["target"]))
    if len({x[1] for x in output})!=len(output):raise RuntimeError("DUPLICATE_SHARED_MOUNT_TARGET")
    return output

def logs_state(name):
    c=q.inspect(name);s=c["State"]
    p=q.run(*D,"logs","--tail","100",name,check=False)
    raw=(p.stdout+b"\n"+p.stderr)
    (q.OUT/(name+"-private.log")).write_bytes(raw)
    return {"status":s.get("Status"),"exit_code":s.get("ExitCode"),"oom":s.get("OOMKilled"),
            "missing_modules":module_names(raw.decode(errors="replace")),"log_bytes":len(raw),
            "startup_completed":b"Application startup complete" in raw}
def safe_create(role,image,extra,cmd,mounts):
    name=q.PREFIX+"-"+role
    if q.run(*D,"inspect",name,check=False).returncode==0:raise RuntimeError("NAME_COLLISION")
    q.CREATED.append(name)
    args=[]
    for src,target in mounts:args.extend(["--mount","type=bind,source="+src+",target="+target+",readonly"])
    q.run(*D,"create","--pull=never","--network",q.NET,"--name",name,
          "--label","desifaces.run="+q.PREFIX,"--label","desifaces.purpose=isolated-pricing-music-qualification",
          "--restart=no","--no-healthcheck","--pids-limit","192","--cpus","0.5","--memory","1024m",
          *extra,*args,image,*cmd)
    c=q.inspect(name)
    if c["HostConfig"]["NetworkMode"]!=q.NET or c["HostConfig"].get("PortBindings") or c["HostConfig"].get("Privileged"):
        raise RuntimeError("UNSAFE_OFFLINE_CONTAINER")
    for m in c.get("Mounts",[]):
        if m["Type"]=="bind" and (m["Source"],m["Destination"]) in mounts and not m["RW"]:continue
        if m["Type"]=="volume" and re.fullmatch(r"[a-f0-9]{64}",m.get("Name","")) and m["Name"] not in q.LIVE_VOLUMES:continue
        raise RuntimeError("UNEXPECTED_MOUNT")
    q.run(*D,"start",name)
    if set(q.inspect(name)["NetworkSettings"]["Networks"])!={q.NET}:raise RuntimeError("OFFLINE_NETWORK_MISMATCH")
    return name

IMPORT_PROBE=r"""
import importlib,json,sys
try:
    mod=importlib.import_module('app.main')
    app=mod.app
    paths={r.path for r in app.routes}
    print(json.dumps({'import':'PASS','health_route_present':'/api/health' in paths}),flush=True)
except ModuleNotFoundError as e:
    print(json.dumps({'import':'FAIL','missing_module':e.name}),flush=True)
    raise SystemExit(3)
except Exception as e:
    print(json.dumps({'import':'FAIL','exception':type(e).__name__}),flush=True)
    raise SystemExit(4)
"""
def probe_import(role,im,extra,mounts):
    name=safe_create(role+"-import",im,extra+["--entrypoint","python"],["-c",IMPORT_PROBE],mounts)
    q.run(*D,"wait",name,timeout=90)
    p=q.run(*D,"logs",name,check=False)
    raw=(p.stdout+b"\n"+p.stderr)
    (q.OUT/(name+"-private.log")).write_bytes(raw)
    result={"import":"FAIL"}
    for line in raw.decode(errors="replace").splitlines():
        try:d=json.loads(line)
        except ValueError:continue
        if isinstance(d,dict) and d.get("import") in ("PASS","FAIL"):result=d
    # Print only controlled fields, never app log contents.
    result={k:v for k,v in result.items() if k in ("import","health_route_present","missing_module","exception") and
            (isinstance(v,bool) or isinstance(v,str) and re.fullmatch(r"[A-Za-z0-9_.]+",v))}
    say("CANDIDATE_IMPORT="+json.dumps({"service":role,**result}))
    return result.get("import")=="PASS" and result.get("health_route_present") is True

def test_role(n,man,runtime,hashes,pw,synthetic,dev):
    role=n.removeprefix("df-svc-")
    record=man["services"][n]
    rt=runtime[n]
    im=q.image(record["image"])
    mounts=certified_mounts(rt,hashes)
    say("CERTIFIED_SHARED_MOUNT_TARGETS="+json.dumps({"service":role,"targets":[t for _,t in mounts]}))
    omissions=[m.get("target") for m in rt.get("mounts",[]) if m.get("type")=="bind" and m.get("target") not in {t for _,t in mounts}]
    say("NONSHARED_BIND_TARGET_COUNT="+json.dumps({"service":role,"count":len(omissions)}))
    e=q.env(im);e.update(q.jsonread(CONFIG.parent/record["env_file"]))
    d=dev[n]
    if d["image"]!=rt["image"] or not d["health_pass"] or not d["running"]:
        raise RuntimeError("DEV_RUNTIME_OR_HEALTH_DRIFT")
    validate_pythonpath(d["pythonpath"])
    previous_path=e.get("PYTHONPATH","")
    if d["pythonpath"]:
        e["PYTHONPATH"]=d["pythonpath"]
    else:e.pop("PYTHONPATH",None)
    say("DEV_IMPORT_PATH_PARITY="+json.dumps({"service":role,"path_reconciled":previous_path!=d["pythonpath"],"dev_health":"PASS"}))
    e=q.clone_env(e,pw,synthetic,{"desifaces-db","desifaces-redis","df-svc-pricing","df-svc-music","svc-pricing","svc-music"})
    # Suppress optional provider/payment loops in this isolated acceptance run
    # only. Never change their staged or real production configuration.
    e.update(DF_PAYMENT_GATEWAY_ENABLED="false",DF_GOOGLE_PLAY_IAP_ENABLE="false")
    extra=["--env-file",q.envfile(role,e)]
    if rt.get("working_dir"):extra+=["--workdir",rt["working_dir"]]
    if rt.get("user"):extra+=["--user",rt["user"]]
    if not probe_import(role,record["image"],extra,mounts):
        return {"import":"FAIL","health":"NOT_RUN"}
    cmd=q.contract(record,im)
    ep=cmd["Entrypoint"] or []
    effective=ep[1:]+list(cmd["Cmd"] or [])
    port=int(e.get("PORT") or {"pricing":8009,"music":8007}[role])
    assert 1<=port<=65535
    extra+=["--network-alias",n,"--network-alias","svc-"+role]
    name=safe_create(role,record["image"],extra+["--entrypoint",ep[0] if ep else ""],effective,mounts)
    ok=q.check(name,port,"/api/health",attempts=45)
    state=logs_state(name)
    say("TARGETED_STARTUP_STATE="+json.dumps({"service":role,**state}))
    api=ok and q.check(name,port,"/openapi.json")
    say("TARGETED_HEALTH="+role+":"+("PASS" if ok else "FAIL"))
    say("TARGETED_OPENAPI="+role+":"+("PASS" if api else "FAIL"))
    return {"import":"PASS","health":"PASS" if ok else "FAIL","openapi":"PASS" if api else "FAIL","verified_dev_pythonpath":d["pythonpath"],
            "candidate_image":record["image"],"verified_readonly_shared_mounts":[{"source":s,"target":t} for s,t in mounts],
            "state":state,"omitted_bind_targets":omissions}

def dev_collect():
    if socket.gethostname().split(".")[0]!="desifaces-dev":raise SystemExit("DEV_HOST_REQUIRED")
    result={}
    for n in SERVICES:
        c=json.loads(subprocess.check_output(["docker","inspect",n]))[0]
        e=q.env(c)
        path=e.get("PYTHONPATH","")
        validate_pythonpath(path)
        port=int(e.get("PORT") or {"df-svc-pricing":8009,"df-svc-music":8007}[n])
        probe=subprocess.run(["docker","exec",n,"python","-c",
          "import sys,urllib.request; r=urllib.request.urlopen('http://127.0.0.1:'+sys.argv[1]+'/api/health',timeout=5); assert r.status==200",str(port)],capture_output=True,timeout=15)
        result[n]={"image":c["Image"],"running":bool(c["State"]["Running"]),
          "pythonpath":path,"port":port,"health_pass":probe.returncode==0}
    print(json.dumps(result))

def validate_pythonpath(path):
    if not isinstance(path,str) or len(path)>1000:raise RuntimeError("PYTHONPATH_REVIEW_REQUIRED")
    for part in path.split(":"):
        if not part:continue
        if not re.fullmatch(r"/(?:app|usr/local/lib|usr/lib|repo)(?:/[A-Za-z0-9_.+-]+)*",part) or ".." in PurePosixPath(part).parts:
            raise RuntimeError("PYTHONPATH_REVIEW_REQUIRED")

def main():
    if not __debug__ or socket.gethostname().split(".")[0]!="desifaces-clean-os-20261110":raise SystemExit("PRODUCTION_HOST_REQUIRED")
    if len(sys.argv)!=2:raise SystemExit("DEV_IMPORT_PATH_EVIDENCE_REQUIRED")
    dev=json.loads(Path(sys.argv[1]).read_text())
    os.umask(0o077)
    q.OUT=Path(tempfile.mkdtemp(prefix="desifaces-targeted-pricing-music-",dir=HOME))
    say("TARGETED_DIRECTORY="+str(q.OUT))
    q.PLAN=q.jsonread(q.STAGE/"candidate-manifest.json")
    db=q.verify_live()
    q.LIVE_VOLUMES={m.get("Name") for n in q.PLAN["production_container_ids"] for m in q.inspect(n).get("Mounts",[]) if m["Type"]=="volume"}
    man=q.jsonread(CONFIG)
    assert not man["activation_authorized"] and man["production_database_container"]==db["Id"]
    evidence=q.jsonread(q.SOURCE/"source-evidence.json")
    runtime=evidence["runtime"]
    for n in SERVICES:
        role=n.removeprefix("df-svc-")
        logs=list(PREVIOUS.glob("*-"+role+"-private.log"))
        for log in logs:
            raw=log.read_text(errors="replace")
            say("PREVIOUS_FAILURE="+json.dumps({"service":role,"missing_modules":module_names(raw),"log_bytes":log.stat().st_size}))
    prod_pricing=q.PLAN["production_routes"]["pricing"]
    prod_env=q.env(q.inspect(prod_pricing))
    for k in ("DF_GOOGLE_PLAY_IAP_ENABLE","DF_PAYMENT_GATEWAY_ENABLED","GOOGLE_PLAY_VALIDATE_PURCHASES"):
        v=prod_env.get(k,"unset").lower()
        say("LIVE_PRICING_SWITCH="+json.dumps({"key":k,"state":v if v in ("true","false","0","1","unset") else "REVIEW"}))
    for k in ("GOOGLE_PLAY_SERVICE_ACCOUNT_JSON","GOOGLE_PLAY_SERVICE_ACCOUNT_JSON_PATH"):
        say("LIVE_PRICING_CREDENTIAL_PRESENCE="+json.dumps({"key":k,"present":bool(prod_env.get(k))}))
    result={}
    try:
        if shutil.disk_usage("/").free<15*1024**3 or int(re.search(r"MemAvailable:\s+(\d+)",Path("/proc/meminfo").read_text()).group(1))<8*1024*1024:
            raise RuntimeError("INSUFFICIENT_HEADROOM")
        q.PREFIX="df-targeted-offline-"+secrets.token_hex(5)
        net=q.PREFIX+"-net"
        q.run(*D,"network","create","--internal","--label","desifaces.run="+q.PREFIX,net)
        q.NET=net
        ni=json.loads(q.run(*D,"network","inspect",net))[0];assert ni["Internal"] and not ni.get("Containers")
        pw=secrets.token_urlsafe(32);synthetic=secrets.token_urlsafe(48)
        q.restore(db["Image"],pw)
        redis=q.inspect("df-redis-recovery-stage")
        q.create("redis",redis["Image"],["--cpus","0.2","--memory","256m","--network-alias","desifaces-redis"],["redis-server","--save","","--appendonly","no"])
        for n in SERVICES:
            try:result[n]=test_role(n,man,runtime,evidence["file_hashes"],pw,synthetic,dev)
            except Exception as exc:
                result[n]={"health":"NOT_CERTIFIED","error_type":type(exc).__name__}
                (q.OUT/(n+"-private-error.txt")).write_text(str(exc))
                say("TARGETED_ERROR="+n+":"+type(exc).__name__)
    finally:
        q.cleanup()
        q.verify_live()
        (q.OUT/"targeted-qualification-receipt.json").write_text(json.dumps({"results":result,"live_database_modified":False,"activation_authorized":False},indent=2))
        say("TARGETED_RECEIPT="+str(q.OUT/"targeted-qualification-receipt.json"))
        say("LIVE_PRODUCTION_CONTAINERS_UNCHANGED=PASS")
        say("LIVE_DATABASE_MODIFIED=NO")
        say("PRODUCTION_DEPLOYMENT=NOT_STARTED")
    return 0 if len(result)==2 and all(x.get("health")==x.get("openapi")=="PASS" for x in result.values()) else 2

if __name__=="__main__":
    if sys.argv[1:]==["--collect-dev"]:dev_collect()
    else:sys.exit(main())
