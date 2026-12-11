#!/usr/bin/env python3
"""Deploy audited longform modules from an immutable Git checkout on DEV.

No source is generated or patched. Existing dependency images are retained.
This is a scoped source-overlay release, not a full clean platform build.
Run in a maintenance window with generation ingress quiesced.
"""
import ast
import copy
import json
import os
from pathlib import Path
import socket
import subprocess
import tempfile
import time
from datetime import datetime, timezone

ROOT = Path(__file__).resolve().parents[2]
P = "services/svc-pricing/app/app/"
F = "services/svc-fusion-extension/app/app/"
C = "services/shared/python/desifaces_shared/pricing/client.py"
RC = "services/shared/python/desifaces_shared/pricing/request_context.py"
PRICING = "df-svc-pricing"
GEN = "df-svc-fusion-extension-worker"
STITCH = "df-svc-fusion-extension-stitch-worker"
AUDIO = "df-svc-audio"
AUDIO_WORKER = "df-svc-audio-worker"
AUDIO_SOURCE = "services/svc-audio/app/app/services/tts_service.py"
AUDIO_BASE = "4d7986c00a3d"
SERVICES = {
    AUDIO: {AUDIO_SOURCE: "/app/app/services/tts_service.py"},
    AUDIO_WORKER: {AUDIO_SOURCE: "/app/app/services/tts_service.py"},
    PRICING: {
        P+"api/routes/reservations.py": "/app/app/api/routes/reservations.py",
        P+"services/reservations/reservation_service.py": "/app/app/services/reservations/reservation_service.py",
    },
    GEN: {
        F+"workers/longform_worker.py": "/app/app/workers/longform_worker.py",
        F+"services/cinematic_media.py": "/app/app/services/cinematic_media.py",
        F+"services/stitch_service.py": "/app/app/services/stitch_service.py",
        F+"services/longform_reservation_lease.py": "/app/app/services/longform_reservation_lease.py",
        F+"services/longform_orchestrator.py": "/app/app/services/longform_orchestrator.py",
        C: None,
        RC: None,
    },
    STITCH: {
        F+"workers/stitch_worker.py": "/app/app/workers/stitch_worker.py",
        F+"services/cinematic_media.py": "/app/app/services/cinematic_media.py",
        F+"workers/v3_scene_coordinator.py": "/app/app/workers/v3_scene_coordinator.py",
        F+"services/longform_reservation_lease.py": "/app/app/services/longform_reservation_lease.py",
        F+"services/longform_orchestrator.py": "/app/app/services/longform_orchestrator.py",
        F+"services/stitch_service.py": "/app/app/services/stitch_service.py",
        C: None,
    },
}
GUARD = """
SELECT
 (SELECT count(*) FROM public.longform_jobs
  WHERE status IN ('queued','running','stitching','stitching_running','pricing_pending'))
 +
 (SELECT count(*) FROM public.pricing_credit_reservations WHERE status='reserved')
 +
 (SELECT count(*) FROM public.v3_studio_stage_runs
  WHERE state='generating' AND coalesce(metadata_json #>>
    '{fusion_parent_pricing,state}','') IN ('reserved','commit_pending'))
 +
 (SELECT count(*) FROM public.v3_studio_stage_attempts
  WHERE state='running' AND created_at > now()-interval '2 hours')
 +
 (SELECT count(*) FROM public.studio_jobs
  WHERE status NOT IN ('failed','succeeded') AND NOT (
    id='e435768d-4bb8-45da-8a9f-98021aeb4a7d' AND status='pricing_pending'
    AND attempt_count=0 AND updated_at <= '2026-10-04 19:15:28.183426+00'::timestamptz))
 +
 (SELECT count(*) FROM public.studio_job_steps s
  LEFT JOIN public.studio_jobs j ON j.id=s.job_id
  WHERE s.status IN ('running','processing','generating')
    AND (j.id IS NULL OR j.status NOT IN ('failed','succeeded')));
"""
def run(*args, data=None, env=None):
    p = subprocess.run(args,input=data,env=env,stdout=subprocess.PIPE,stderr=subprocess.PIPE)
    if p.returncode:
        raise RuntimeError("COMMAND_FAILED:"+args[0]+":"+str(p.returncode))
    return p.stdout

def inspect(name):
    return json.loads(run("docker","inspect",name))[0]

def create_container(name, config):
    # Docker inspect includes runtime-only endpoint fields. Pass only the
    # supported create configuration and report the actual daemon error.
    payload=copy.deepcopy(config)
    result=subprocess.run(["curl","-sS","--unix-socket","/var/run/docker.sock",
        "-H","Content-Type: application/json","-X","POST","--data-binary","@-",
        "-w","\\n%{http_code}","http://localhost/containers/create?name="+name],
        input=json.dumps(payload).encode(),stdout=subprocess.PIPE,stderr=subprocess.PIPE)
    if result.returncode:
        raise RuntimeError("DOCKER_TRANSPORT_FAILED:"+name+":"+str(result.returncode))
    body,separator,status=result.stdout.rpartition(b"\n")
    if not separator or len(status)!=3 or not status.isdigit():
        raise RuntimeError("DOCKER_CREATE_RESPONSE_INVALID:"+name)
    obj=json.loads(body)
    if status!=b"201" or not obj.get("Id"):
        # Keep daemon diagnostics on the DEV host, without dumping config/env.
        msg=str(obj.get("message","unknown Docker error"))
        raise RuntimeError("DOCKER_CREATE_FAILED:"+name+":"+status.decode()+":"+msg)
    return obj["Id"]

def reconcile_host_config(name, orig):
    """Reject unsafe stale namespace dependencies; reconstruct resolved mounts."""
    hc=copy.deepcopy(orig["HostConfig"])
    # Inspect.Mounts describes the effective mounts, including inherited
    # volumes. Recreate those explicitly rather than referencing deleted
    # historical containers through VolumesFrom.
    inherited=hc.get("VolumesFrom") or []
    if inherited:
        if hc.get("Tmpfs"):
            raise RuntimeError("INHERITED_TMPFS_REQUIRES_REVIEW:"+name)
        mounts=[]
        for m in orig.get("Mounts",[]):
            kind=m["Type"]
            if kind not in ("bind","volume"):
                raise RuntimeError("UNSUPPORTED_INHERITED_MOUNT:"+name+":"+kind)
            entry={"Type":kind,"Source":m["Name"] if kind=="volume" else m["Source"],
                   "Target":m["Destination"],"ReadOnly":not m["RW"]}
            if kind=="bind" and m.get("Propagation"):
                entry["BindOptions"]={"Propagation":m["Propagation"]}
            mounts.append(entry)
        hc["VolumesFrom"]=[]
        hc["Binds"]=[]
        hc["Mounts"]=mounts
        print("INHERITED_MOUNTS_RECONCILED="+name+":"+str(len(mounts)),flush=True)
    # A stale self-referential Docker legacy link is not a service dependency.
    # Never discard links to other services or namespace-sharing dependencies.
    links=[]
    for link in hc.get("Links") or []:
        target=link.split(":",1)[0].lstrip("/")
        if target.startswith(name+"-rollback-"):
            probe=subprocess.run(["docker","inspect",target],stdout=subprocess.PIPE,stderr=subprocess.PIPE)
            if probe.returncode!=0:
                print("STALE_SELF_LINK_REMOVED="+name+":"+target,flush=True)
                continue
        links.append(link)
    hc["Links"]=links or None
    for key in ("NetworkMode","PidMode","IpcMode","UTSMode"):
        value=hc.get(key) or ""
        if value.startswith("container:"):
            target=value.split(":",1)[1]
            probe=subprocess.run(["docker","inspect",target],stdout=subprocess.PIPE,stderr=subprocess.PIPE)
            if probe.returncode:
                raise RuntimeError("STALE_NAMESPACE_DEPENDENCY:"+name+":"+key+":"+target)
    return hc

def git_file(ref,path):
    return run("git","-C",str(ROOT),"show",ref+":"+path)

def idle():
    count=run("docker","exec","-i","desifaces-db","sh","-ec",
        'psql -X -At -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$POSTGRES_DB"',
        data=GUARD.encode()).decode().strip()
    if count!="0": raise RuntimeError("ACTIVE_WORK="+count)

def imported_client(name):
    return run("docker","exec",name,"python","-c",
        "import os; import desifaces_shared.pricing.client as c; print(os.path.realpath(c.__file__))").decode().strip()

def health():
    for port in (18006,18009):
        run("curl","-fsS","--max-time","5",f"http://127.0.0.1:{port}/api/health")

def main():
    if socket.gethostname().split(".")[0]!="desifaces-dev":
        raise SystemExit("DEV host required")
    os.umask(0o077)
    if os.environ.get("DF_DEV_MAINTENANCE")!="confirmed":
        raise SystemExit("Quiesce DEV generation ingress and set DF_DEV_MAINTENANCE=confirmed")
    ref=run("git","-C",str(ROOT),"rev-parse","HEAD").decode().strip()
    if ref!=os.environ.get("DF_RELEASE_SHA"):
        raise SystemExit("Pinned release SHA required")
    if run("git","-C",str(ROOT),"status","--porcelain","--untracked-files=no").strip():
        raise SystemExit("Dirty source checkout")
    release=Path.home()/"desifaces-releases"/"longform-lifecycle-20261209"
    prior=json.loads(Path(os.environ["DF_BASELINE_RECEIPT"]).read_text())
    stamp=datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    output=Path(tempfile.mkdtemp(prefix="git-longform-"+stamp+"-",dir=release))
    originals={}; configs={}; images={}; maps={}
    protected={name:inspect(name)["Id"] for name in run("docker","ps","--format","{{.Names}}").decode().splitlines() if name not in SERVICES}
    idle()
    for name, entries in SERVICES.items():
        orig=inspect(name)
        if not orig["State"]["Running"] or (name not in (AUDIO,AUDIO_WORKER) and orig["Image"]!=prior["images"][name]):
            raise RuntimeError("UNEXPECTED_BASELINE:"+name)
        if orig["HostConfig"].get("AutoRemove") or any(x.get("IPAMConfig") for x in orig["NetworkSettings"]["Networks"].values()):
            raise RuntimeError("UNSUPPORTED_RUNTIME_CONFIGURATION:"+name)
        if name in (AUDIO,AUDIO_WORKER):
            if run("docker","exec",name,"cat","/app/app/services/tts_service.py")!=git_file(AUDIO_BASE,AUDIO_SOURCE):
                raise RuntimeError("AUDIO_BASELINE_DRIFT:"+name)
        originals[name]=orig
        build=output/name; build.mkdir()
        base="desifaces-git-base:"+name+"-"+ref[:12]
        tag="desifaces-git-dev:"+name+"-"+ref[:12]
        run("docker","tag",orig["Image"],base)
        lines=["FROM "+base]
        maps[name]={}
        client=imported_client(name) if C in entries else ""
        if client and (not client.startswith(("/app/","/repo/")) or not client.endswith("/pricing/client.py")):
            raise RuntimeError("UNEXPECTED_CLIENT_PATH")
        for i,(path,target) in enumerate(entries.items()):
            if target is None:
                target=client if path==C else str(Path(client).with_name("request_context.py"))
            for mount in orig.get("Mounts",[]):
                dest=mount["Destination"].rstrip("/")
                if target==dest or target.startswith(dest+"/"):
                    raise RuntimeError("SOURCE_MOUNT_OVERRIDE:"+name)
            raw=git_file(ref,path)
            compile(raw,path,"exec")
            filename=f"source-{i}.py"; (build/filename).write_bytes(raw)
            lines.append(f"COPY {filename} {target}")
            maps[name][path]=target
        (build/"Dockerfile").write_text("\n".join(lines)+"\n")
        run("docker","build","--network","none","--label","org.opencontainers.image.revision="+ref,"-t",tag,str(build))
        image=run("docker","image","inspect",tag,"--format","{{.Id}}").decode().strip()
        before=sorted(run("docker","exec",name,"python","-m","pip","freeze","--all").splitlines())
        after=sorted(run("docker","run","--rm","--network","none","--entrypoint","python",image,"-m","pip","freeze","--all").splitlines())
        if before!=after: raise RuntimeError("DEPENDENCY_DRIFT:"+name)
        env=dict(os.environ); variables=dict(x.split("=",1) for x in orig["Config"]["Env"])
        env.update(variables)
        cmd=["docker","run","--rm","--network","none","--entrypoint","python"]
        for k in variables: cmd.extend(["-e",k])
        if name in (AUDIO,AUDIO_WORKER):
            # Discover the live module resolution paths, including legacy shared
            # modules. Validate the candidate with identical read-only runtime
            # mounts and working directory; never mount over candidate source.
            live_probe="import sys, importlib.util, json; m=importlib.util.find_spec('gender_translation'); assert m and m.origin; print(json.dumps({'paths':sys.path,'origin':m.origin}))"
            resolution=json.loads(run("docker","exec",name,"python","-c",live_probe))
            print("AUDIO_SHARED_MODULE="+name+":"+resolution["origin"],flush=True)
            paths=[x for x in resolution["paths"] if x.startswith("/")]
            env["PYTHONPATH"]=":".join(dict.fromkeys(paths))
            if "PYTHONPATH" not in variables: cmd.extend(["-e","PYTHONPATH"])
            # Only mount directories needed for import resolution, read-only.
            for mount in orig.get("Mounts",[]):
                dest=mount["Destination"].rstrip("/")
                if any(p==dest or p.startswith(dest+"/") for p in paths+[resolution["origin"]]):
                    if "/app/app/services/tts_service.py".startswith(dest+"/") or dest=="/app/app/services/tts_service.py":
                        raise RuntimeError("AUDIO_SOURCE_MOUNT_OVERRIDE:"+name)
                    cmd.extend(["-v",mount["Source"]+":"+mount["Destination"]+":ro"])
            workdir=orig["Config"].get("WorkingDir")
            if workdir: cmd.extend(["-w",workdir])
        if name==PRICING:
            test="import inspect; from app.main import app; from app.services.reservations.reservation_service import renew_reservation; assert 'longform_jobs' not in inspect.getsource(renew_reservation); assert '/api/pricing/reservations/renew' in app.openapi()['paths']"
        elif name in (AUDIO,AUDIO_WORKER):
            test="import inspect; from app.services.tts_service import TTSService, _brand_spoken_text; assert _brand_spoken_text(\"desifaces\")==\"Desi Faces\"; assert \"authenticated_user_id\" in inspect.signature(TTSService.synthesize).parameters; from app.workers.audio_worker import AudioWorker"
        else:
            module="longform_worker" if name==GEN else "stitch_worker"
            test="import os, importlib; from desifaces_shared.pricing.client import PricingRenewRequest, SvcPricingClient; from app.services.longform_reservation_lease import maintain_parent_leases; from app.services.cinematic_media import prepare_image, speech_windows; assert callable(SvcPricingClient.renew); assert os.getenv('DF_LONGFORM_RESERVATION_LEASE_ENABLED')=='true'; importlib.import_module('app.workers."+module+"')"
        print("VALIDATING_CANDIDATE="+name,flush=True)
        p=subprocess.run([*cmd,image,"-c",test],env=env,stdout=subprocess.PIPE,stderr=subprocess.PIPE)
        if p.returncode:
            # Print only exception type and module name, never arbitrary provider
            # responses or environment values that may contain credentials.
            for line in p.stderr.decode(errors="replace").splitlines():
                if line.startswith(("ModuleNotFoundError:","ImportError:","AssertionError","SyntaxError:")):
                    print(line,flush=True)
            raise RuntimeError("CANDIDATE_VALIDATION_FAILED:"+name)

        config=copy.deepcopy(orig["Config"]);config["Image"]=image
        # Hostname is derived from the old container ID by Docker; preserve an
        # explicitly configured hostname, but let Docker assign generated IDs.
        if config.get("Hostname")==orig["Id"][:12]: config["Hostname"]=""
        config["HostConfig"]=reconcile_host_config(name,orig)
        config["NetworkingConfig"]={"EndpointsConfig":{n:{"Aliases":list(dict.fromkeys([name]+[a for a in (v.get("Aliases") or []) if a!=orig["Id"][:12] and not a.startswith(name+"-rollback-")]))} for n,v in orig["NetworkSettings"]["Networks"].items()}}
        if name==AUDIO_WORKER:
            # Worker is not an HTTP service. Verify process command and DB readiness.
            probe = "import asyncio\nfrom pathlib import Path\nfrom app.db import get_pool\nasync def check():\n    cmd=Path('/proc/1/cmdline').read_bytes().split(b'\\0')\n    assert any(b'audio_worker' in x for x in cmd), 'worker command not found'\n    pool=await get_pool()\n    async with pool.acquire() as conn:\n        assert await conn.fetchval('select 1')==1\n    await pool.close()\nasyncio.run(check())\n"
            config["Healthcheck"]={"Test":["CMD","python","-c",probe],"Interval":30000000000,"Timeout":10000000000,"StartPeriod":20000000000,"Retries":3}
        configs[name]=config;images[name]=image
        print("CANDIDATE_CERTIFIED="+name,flush=True)
    idle()
    backups={};stopped=[];created=[];staged={};attempted={}
    try:
        # Create the exact replacement containers under temporary names BEFORE
        # stopping any live service. Never start them until cutover. This
        # proves Docker accepts every configuration and avoids a second outage
        # for create-time errors. Published ports are bound only at start.
        for name in (PRICING,AUDIO,AUDIO_WORKER,GEN,STITCH):
            tmp=name+"-candidate-"+stamp
            print("STAGING_CONTAINER="+name,flush=True)
            attempted[name]=tmp
            cid=create_container(tmp,configs[name])
            staged[name]=(tmp,cid)
            if inspect(tmp)["Image"]!=images[name]:
                raise RuntimeError("STAGED_IMAGE_MISMATCH:"+name)
            print("CONTAINER_CREATE_CERTIFIED="+name,flush=True)
        idle()
        for name in (GEN,STITCH,AUDIO_WORKER,AUDIO,PRICING):
            if inspect(name)["Id"]!=originals[name]["Id"]: raise RuntimeError("BASELINE_CHANGED")
            run("docker","stop",name);stopped.append(name)
            backup=name+"-rollback-"+stamp;run("docker","rename",name,backup);backups[name]=backup
        idle()
        for name in (PRICING,AUDIO,AUDIO_WORKER,GEN,STITCH):
            tmp,cid=staged[name]
            run("docker","rename",tmp,name)
            created.append(name)
            print("STARTING_CONTAINER="+name,flush=True)
            run("docker","start",name)
            if name==PRICING:
                for _ in range(60):
                    try:
                        run("curl","-fsS","--max-time","5","http://127.0.0.1:18009/api/health");break
                    except RuntimeError: time.sleep(2)
                else: raise RuntimeError("PRICING_HEALTH_FAILED")
        for _ in range(6):
            time.sleep(5)
            for name in SERVICES:
                current=inspect(name)
                if not current["State"]["Running"] or current["RestartCount"] or current["Image"]!=images[name]:
                    raise RuntimeError("UNHEALTHY:"+name)
        health()
        run("docker","exec",AUDIO,"sh","-ec",'curl -fsS "http://127.0.0.1:${PORT}/api/health"')
        for name in (AUDIO,AUDIO_WORKER):
            for _ in range(30):
                if inspect(name).get("State",{}).get("Health",{}).get("Status")=="healthy": break
                time.sleep(2)
            else: raise RuntimeError("AUDIO_HEALTH_FAILED:"+name)
        for name,cid in protected.items():
            if inspect(name)["Id"]!=cid: raise RuntimeError("PROTECTED_SERVICE_CHANGED:"+name)
        for name,paths in maps.items():
            for path,target in paths.items():
                live=run("docker","exec",name,"cat",target)
                if live!=git_file(ref,path): raise RuntimeError("SOURCE_PARITY_FAILED:"+name+":"+path)
        receipt={"commit":ref,"images":images,"rollback_containers":backups,"activated_at":stamp,"source_files":maps}
        (output/"receipt.json").write_text(json.dumps(receipt,indent=2))
    except BaseException:
        for name in reversed(created): run("docker","rm","-f",name)
        for name in reversed(stopped):
            if name in backups: run("docker","rename",backups[name],name)
            run("docker","start",name)
        for name,tmp in attempted.items():
            if name in created: continue
            probe=subprocess.run(["docker","inspect",tmp],stdout=subprocess.PIPE,stderr=subprocess.PIPE)
            if probe.returncode==0:
                candidate=json.loads(probe.stdout)[0]
                if candidate["State"]["Running"] or candidate["Image"]!=images[name]:
                    raise RuntimeError("UNEXPECTED_STAGED_CONTAINER:"+tmp)
                run("docker","rm",candidate["Id"])
        for name in originals:
            if inspect(name)["Id"]!=originals[name]["Id"] or not inspect(name)["State"]["Running"]:
                raise RuntimeError("ROLLBACK_VERIFICATION_FAILED:"+name)
        print("ROLLBACK=PASS")
        raise
    print("GIT_DEPLOYMENT=PASS")
    print("DEPLOYED_MODULE_SOURCE_PARITY=PASS")
    print("PROTECTED_SERVICES_UNCHANGED=PASS")
    print("RECEIPT="+str(output/"receipt.json"))
    print("PRODUCTION_TOUCHED=NO")

if __name__=="__main__":
    main()
