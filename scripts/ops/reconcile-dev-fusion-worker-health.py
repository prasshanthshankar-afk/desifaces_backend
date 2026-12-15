#!/usr/bin/env python3
"""DEV-only configuration repair; preserve the exact live Fusion worker image.
No provider calls, application source changes, or database writes by this script.
Requires quiesced generation ingress; uses existing deployment safety helpers.
"""
import copy
import datetime
import importlib.util
import json
import os
from pathlib import Path
import socket
import subprocess
import time

ROOT=Path(__file__).resolve().parent
spec=importlib.util.spec_from_file_location("deploy",ROOT/"deploy-dev-longform-git.py")
deploy=importlib.util.module_from_spec(spec)
spec.loader.exec_module(deploy)
NAME="df-svc-fusion-worker"
PROBE="""import asyncio
from pathlib import Path
from app.db import get_pool

def worker_exists():
    for path in Path('/proc').glob('[0-9]*/cmdline'):
        try:
            args=path.read_bytes().split(bytes([0]))
        except (FileNotFoundError, PermissionError, ProcessLookupError):
            continue
        if b'app.workers.fusion_worker' in args and b'-m' in args:
            return True
    return False

async def check():
    assert worker_exists(), 'Fusion worker process missing'
    pool=await get_pool()
    async with pool.acquire() as conn:
        assert await conn.fetchval('SELECT 1')==1
    await pool.close()
asyncio.run(check())
"""

def mounts(c):
    return sorted((m["Type"],m.get("Name") or m.get("Source"),m["Destination"],m["RW"]) for m in c.get("Mounts",[]))

def main():
    if socket.gethostname().split(".")[0]!="desifaces-dev":
        raise SystemExit("DEV only")
    if os.environ.get("DF_DEV_MAINTENANCE")!="confirmed":
        raise SystemExit("Quiesce generation ingress first")
    os.umask(0o077)
    original=deploy.inspect(NAME)
    assert original["State"]["Running"]
    assert original["Image"]=="sha256:37a3d580c2d2b0d1c292314b973471a132958aaf143d02f5af7e88cdcdc98246", "Unexpected worker image"
    deploy.idle()
    print("ACTIVE_WORK_GUARD=PASS",flush=True)
    # Exercise the exact replacement probe in the current worker before cutover.
    deploy.run("docker","exec",NAME,"python","-c",PROBE)
    print("WORKER_PROCESS_AND_DB_PROBE=PASS",flush=True)
    config=copy.deepcopy(original["Config"])
    config["Image"]=original["Image"]
    if config.get("Hostname")==original["Id"][:12]: config["Hostname"]=""
    config["Healthcheck"]={"Test":["CMD","python","-c",PROBE],"Interval":30000000000,"Timeout":10000000000,"StartPeriod":20000000000,"Retries":3}
    if original["HostConfig"].get("AutoRemove") or any(v.get("IPAMConfig") for v in original["NetworkSettings"]["Networks"].values()):
        raise RuntimeError("Unsupported runtime configuration")
    config["HostConfig"]=deploy.reconcile_host_config(NAME,original)
    config["NetworkingConfig"]={"EndpointsConfig":{n:{"Aliases":list(dict.fromkeys([NAME]+[a for a in (v.get("Aliases") or []) if a!=original["Id"][:12] and not a.startswith(NAME+"-rollback-")]))} for n,v in original["NetworkSettings"]["Networks"].items()}}
    stamp=datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    tmp=NAME+"-candidate-"+stamp
    backup=NAME+"-rollback-"+stamp
    stopped=renamed=activated=False
    cid=None
    protected={n:deploy.inspect(n)["Id"] for n in deploy.run("docker","ps","--format","{{.Names}}").decode().splitlines() if n!=NAME}
    try:
        cid=deploy.create_container(tmp,config)
        candidate=deploy.inspect(tmp)
        assert candidate["Image"]==original["Image"]
        assert mounts(candidate)==mounts(original), "Effective mount mismatch"
        for key in ("Env","Cmd","Entrypoint","WorkingDir","User"):
            assert candidate["Config"].get(key)==original["Config"].get(key), "Configuration mismatch: "+key
        print("CANDIDATE_CONFIGURATION=PASS",flush=True)
        deploy.idle()
        assert deploy.inspect(NAME)["Id"]==original["Id"]
        deploy.run("docker","stop",NAME);stopped=True
        deploy.run("docker","rename",NAME,backup);renamed=True
        deploy.idle()
        deploy.run("docker","rename",tmp,NAME);activated=True
        deploy.run("docker","start",NAME)
        for _ in range(45):
            current=deploy.inspect(NAME)
            if not current["State"]["Running"] or current["RestartCount"]:
                raise RuntimeError("Replacement worker not stable")
            if current["State"].get("Health",{}).get("Status")=="healthy": break
            time.sleep(2)
        else: raise RuntimeError("Replacement worker health failed")
        deploy.run("docker","exec",NAME,"python","-c",PROBE)
        assert all(deploy.inspect(n)["Id"]==i and deploy.inspect(n)["State"]["Running"] for n,i in protected.items()), "Protected runtime changed"
        receipt=Path.home()/("fusion-worker-health-"+stamp+".json")
        receipt.write_text(json.dumps({"image":original["Image"],"original_id":original["Id"],"new_id":cid,"rollback":backup,"scope":"process and database readiness; not job heartbeat"},indent=2))
        print("FUSION_WORKER_HEALTH=PASS")
        print("PROTECTED_SERVICES_UNCHANGED=PASS")
        print("RECEIPT="+str(receipt))
    except BaseException:
        if cid:
            deploy.run("docker","rm","-f",cid)
        else:
            p=subprocess.run(["docker","inspect",tmp],capture_output=True)
            if p.returncode==0:
                c=json.loads(p.stdout)[0]
                if not c["State"]["Running"] and c["Image"]==original["Image"]:
                    deploy.run("docker","rm",c["Id"])
        if renamed: deploy.run("docker","rename",backup,NAME)
        if stopped: deploy.run("docker","start",NAME)
        assert deploy.inspect(NAME)["Id"]==original["Id"] and deploy.inspect(NAME)["State"]["Running"]
        print("ROLLBACK=PASS")
        raise
    print("APPLICATION_CODE_CHANGED=NO")
    print("PRODUCTION_TOUCHED=NO")

if __name__=="__main__": main()
