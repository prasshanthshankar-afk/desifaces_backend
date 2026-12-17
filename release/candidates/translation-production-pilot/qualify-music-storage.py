#!/usr/bin/env python3
"""Isolated Music startup with no storage provisioning or provider traffic.

Record corrected pricing import path and current disabled-payment parity in an
inactive manifest. Production app, database, worker and storage state unchanged.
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
from pathlib import Path

ROOT=Path(__file__).resolve().parent
spec=importlib.util.spec_from_file_location("targeted",ROOT/"qualify-pricing-music.py")
m=importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)
q=m.q
HOME=Path.home()
D=q.D
PRICING_RECEIPT=HOME/"desifaces-targeted-pricing-music-gb7x9ajv/targeted-qualification-receipt.json"
CONFIG=m.CONFIG
WORKERS=("df-svc-pricing-reservation-expirer","df-svc-music-worker")
def say(s):print(s,flush=True)
def is_false(v):return str(v).strip().lower() in ("false","0","no","off")

def collect_workers():
    if socket.gethostname().split(".")[0]!="desifaces-dev":raise SystemExit("DEV_HOST_REQUIRED")
    result={}
    for n in WORKERS:
        c=json.loads(subprocess.check_output(["docker","inspect",n]))[0]
        e=q.env(c);path=e.get("PYTHONPATH","")
        m.validate_pythonpath(path)
        result[n]={"image":c["Image"],"running":bool(c["State"]["Running"]),"pythonpath":path}
    print(json.dumps(result))

STORAGE_READ=r"""
import json,os,sys
from azure.storage.blob import BlobServiceClient
e=os.environ
c=BlobServiceClient.from_connection_string(e['AZURE_STORAGE_CONNECTION_STRING'],retry_total=0,connection_timeout=5,read_timeout=8)
r={}
for name in sys.argv[1:]:
 try:
  p=c.get_container_client(name).get_container_properties(timeout=8)
  r[name]={'present':True,'access':'PASS'}
 except Exception as exc:
  r[name]={'present':False,'access':'FAIL','type':type(exc).__name__,'http_status':getattr(exc,'status_code',None)}
print(json.dumps(r))
"""
def storage_read(man):
    n="df-svc-music"
    cfg=q.jsonread(CONFIG.parent/man["services"][n]["env_file"])
    live_name=q.PLAN["production_routes"]["music"]
    live=q.env(q.inspect(live_name))
    v=cfg.get("AZURE_STORAGE_CONNECTION_STRING")
    if not v or v!=live.get("AZURE_STORAGE_CONNECTION_STRING"):
        return {"status":"REVIEW_REQUIRED","reason":"STORAGE_AUTHORITY_NOT_IDENTICAL"}
    names=[]
    for k,d in (("MUSIC_INPUT_CONTAINER","music-input"),("MUSIC_OUTPUT_CONTAINER","music-output")):
        a=cfg.get(k,d);b=live.get(k,d)
        if a!=b or not re.fullmatch(r"[a-z0-9][a-z0-9-]{1,61}[a-z0-9]",a):
            return {"status":"REVIEW_REQUIRED","reason":"CONTAINER_IDENTITY_MISMATCH"}
        names.append(a)
    try:
        raw=q.run(*D,"exec",live_name,"python","-c",STORAGE_READ,*names,timeout=35)
        outcome=json.loads(raw.decode().strip().splitlines()[-1])
        ok=set(outcome)==set(names) and all(v.get("access")=="PASS" for v in outcome.values())
        return {"status":"PASS" if ok else "FAIL","containers":outcome}
    except Exception as exc:return {"status":"REVIEW_REQUIRED","reason":type(exc).__name__}

# Assert the setting exists in the immutable candidate source, not just Git.
CONTRACT=r"""
import ast,json
from pathlib import Path
root=Path('/app/app')
src=root/'services/azure_storage_service.py'
cfg=root/'config.py'
if not src.is_file() or not cfg.is_file():raise SystemExit(2)
s=src.read_text();c=cfg.read_text()
ast.parse(s);ast.parse(c)
assert 'AZURE_STORAGE_AUTO_CREATE_CONTAINER' in s and 'AZURE_STORAGE_AUTO_CREATE_CONTAINER' in c
print(json.dumps({'storage_autocreate_contract':True}))
"""
def offline_music(man,runtime):
    n="df-svc-music";r=man["services"][n];rt=runtime[n];im=q.image(r["image"])
    cfg=q.jsonread(CONFIG.parent/r["env_file"])
    env=q.env(im);env.update(cfg)
    env=q.clone_env(env,secrets.token_urlsafe(24),secrets.token_urlsafe(48),set())
    # This flag is existing app configuration, never a production change.
    env["AZURE_STORAGE_AUTO_CREATE_CONTAINER"]="false"
    env["DATABASE_URL"]="postgresql://unused:unused@127.0.0.1:5432/unused"
    env["DF_DATABASE_URL"]=env["DATABASE_URL"]
    env["REDIS_URL"]="redis://127.0.0.1:6379/0"
    env["FAL_KEY"]="isolated-test"
    extra=["--env-file",q.envfile("music",env)]
    if rt.get("working_dir"):extra+=["--workdir",rt["working_dir"]]
    if rt.get("user"):extra+=["--user",rt["user"]]
    check=m.safe_create("contract",r["image"],extra+["--entrypoint","python"],["-c",CONTRACT],[])
    q.run(*D,"wait",check,timeout=30)
    raw=q.run(*D,"logs",check)
    if b'"storage_autocreate_contract": true' not in raw:raise RuntimeError("STORAGE_AUTO_CREATE_CONTRACT_UNVERIFIED")
    say("MUSIC_CANDIDATE_STORAGE_AUTOCREATE_CONTRACT=PASS")
    if rt.get("mounts") and any(x.get("type")=="bind" for x in rt["mounts"]):raise RuntimeError("NEW_MUSIC_BIND_MOUNT_REVIEW")
    # Actual complete app import in a container with absolutely no network.
    if not m.probe_import("music",r["image"],extra,[]):return {"import":"FAIL","health":"NOT_RUN"}
    command=q.contract(r,im);ep=command["Entrypoint"] or [];cmd=ep[1:]+list(command["Cmd"] or [])
    name=m.safe_create("music",r["image"],extra+["--entrypoint",ep[0] if ep else ""],cmd,[])
    port=int(env.get("PORT") or "8007")
    health=q.check(name,port,"/api/health",attempts=30)
    api=health and q.check(name,port,"/openapi.json")
    catalog=health and q.check(name,port,"/api/music/catalog")
    # Existing q.PYPROBE accepts JSON for catalog, but verify its structure too.
    if catalog:
        probe=r"""
import json,sys,urllib.request
with urllib.request.urlopen('http://127.0.0.1:'+sys.argv[1]+'/api/music/catalog',timeout=5) as r:
 d=json.load(r)
 for key in ('modes','band_packs','scene_packs','camera_edits','duet_layouts'):
  assert isinstance(d.get(key),list) and d[key]
 print('PASS')
"""
        p=q.run(*D,"exec",name,"python","-c",probe,str(port),check=False,timeout=10)
        catalog=p.returncode==0 and b"PASS" in p.stdout
    state=m.logs_state(name)
    out={"import":"PASS","health":"PASS" if health else "FAIL","openapi":"PASS" if api else "FAIL",
      "catalog":"PASS" if catalog else "FAIL","startup":state,"isolation":"network-none","storage_autocreate_disabled_in_test_only":True}
    say("MUSIC_ISOLATED_RESULT="+json.dumps(out))
    return out

def inactive_config(man,runtime,worker,price,music,storage):
    if price.get("health")!="PASS" or price.get("openapi")!="PASS":raise RuntimeError("PRICING_RECEIPT_NOT_CERTIFIED")
    n="df-svc-pricing";r=man["services"][n]
    if price["candidate_image"]!=r["image"]:raise RuntimeError("PRICING_IMAGE_DRIFT")
    pp=price["verified_dev_pythonpath"];m.validate_pythonpath(pp)
    out=Path(tempfile.mkdtemp(prefix="desifaces-inactive-pricing-music-reconciled-",dir=HOME))
    for name,rec in man["services"].items():
        path=CONFIG.parent/rec["env_file"];cfg=q.jsonread(path)
        if name==n:
            if pp:cfg["PYTHONPATH"]=pp
            else:cfg.pop("PYTHONPATH",None)
            live=q.env(q.inspect(q.PLAN["production_routes"]["pricing"]))
            # Matching disabled Google Play switches is preservation of
            # existing behavior, not a payment verification or enablement.
            if (is_false(live.get("DF_GOOGLE_PLAY_IAP_ENABLE","")) and is_false(cfg.get("DF_GOOGLE_PLAY_IAP_ENABLE",""))
                and not any(live.get(k) or cfg.get(k) for k in ("GOOGLE_PLAY_SERVICE_ACCOUNT_JSON","GOOGLE_PLAY_SERVICE_ACCOUNT_JSON_PATH"))):
                rec["remaining"]=[k for k in rec["remaining"] if k!="GOOGLE_PLAY_PRODUCTION_CREDENTIAL_REVIEW"]
                rec["google_play_release_state"]="PRESERVED_EXISTING_DISABLED_NOT_CERTIFIED_FOR_ENABLEMENT"
                say("GOOGLE_PLAY_EXISTING_DISABLED_PARITY=PASS")
            say("PRICING_INACTIVE_IMPORT_PATH_RECONCILED=PASS")
        if name in WORKERS:
            d=worker.get(name,{})
            if d.get("running") and d.get("image")==runtime[name]["image"]==rec["image"]:
                ppw=d["pythonpath"];m.validate_pythonpath(ppw)
                if ppw:cfg["PYTHONPATH"]=ppw
                else:cfg.pop("PYTHONPATH",None)
                say("INACTIVE_WORKER_IMPORT_PATH_PARITY="+name)
            else:say("WORKER_IMPORT_PATH_REVIEW_REQUIRED="+name)
        (out/rec["env_file"]).write_text(json.dumps(cfg,indent=2))
    man["activation_authorized"]=False
    man["pricing_targeted_receipt"]=str(PRICING_RECEIPT)
    man["music_isolated_test"]=music
    man["music_production_storage_read"]=storage
    (out/"inactive-release-manifest.json").write_text(json.dumps(man,indent=2))
    say("INACTIVE_RECONCILED_MANIFEST="+str(out/"inactive-release-manifest.json"))
    return out

def main():
    if not __debug__ or socket.gethostname().split(".")[0]!="desifaces-clean-os-20261110":raise SystemExit("PRODUCTION_HOST_REQUIRED")
    if len(sys.argv)!=2:raise SystemExit("DEV_WORKER_EVIDENCE_REQUIRED")
    os.umask(0o077);worker=q.jsonread(Path(sys.argv[1]))
    q.OUT=Path(tempfile.mkdtemp(prefix="desifaces-music-storage-qualification-",dir=HOME));say("MUSIC_QUALIFICATION_DIRECTORY="+str(q.OUT))
    q.PLAN=q.jsonread(q.STAGE/"candidate-manifest.json");db=q.verify_live()
    q.LIVE_VOLUMES={m.get("Name") for n in q.PLAN["production_container_ids"] for m in q.inspect(n).get("Mounts",[]) if m["Type"]=="volume"}
    man=q.jsonread(CONFIG);assert not man["activation_authorized"] and man["production_database_container"]==db["Id"]
    price=q.jsonread(PRICING_RECEIPT)["results"]["df-svc-pricing"]
    runtime=q.jsonread(q.SOURCE/"source-evidence.json")["runtime"]
    result={};storage={};out=None
    try:
        if int(re.search(r"MemAvailable:\s+(\d+)",Path("/proc/meminfo").read_text()).group(1))<3*1024*1024:
            raise RuntimeError("INSUFFICIENT_MEMORY_HEADROOM")
        storage=storage_read(man)
        say("MUSIC_EXISTING_PRODUCTION_STORAGE_READ="+json.dumps(storage))
        q.PREFIX="df-music-offline-"+secrets.token_hex(5)
        q.NET="none"
        result=offline_music(man,runtime)
        out=inactive_config(man,runtime,worker,price,result,storage)
    except Exception as exc:
        result["exception"]=type(exc).__name__
        (q.OUT/"private-error.txt").write_text(str(exc))
        say("MUSIC_QUALIFICATION_ERROR="+type(exc).__name__)
    finally:
        # 'none' is Docker's built-in network and must never be deleted.
        q.NET=None
        q.cleanup()
        q.verify_live()
        (q.OUT/"music-storage-qualification-receipt.json").write_text(json.dumps({"music":result,"storage":storage,
          "inactive_configuration":str(out) if out else None,"live_database_modified":False,"activation_authorized":False},indent=2))
        say("RECEIPT="+str(q.OUT/"music-storage-qualification-receipt.json"))
        say("LIVE_PRODUCTION_CONTAINERS_UNCHANGED=PASS")
        say("LIVE_DATABASE_MODIFIED=NO")
        say("PRODUCTION_DEPLOYMENT=NOT_STARTED")
    return 0 if all(result.get(x)=="PASS" for x in ("health","openapi","catalog")) and storage.get("status")=="PASS" else 2
if __name__=="__main__":
    if sys.argv[1:]==["--collect-workers"]:collect_workers()
    else:sys.exit(main())
