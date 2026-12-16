#!/usr/bin/env python3
"""DEV-only release of the completed-story resume fix.

All candidates built/tested before cutover; original containers retained.
No database migrations, ledger edits, provider generation, or PROD access.
"""
import ast
import copy
import datetime
import importlib.util
import json
import os
from pathlib import Path, PurePosixPath
import socket
import subprocess
import sys
import time
import uuid

ROOT=Path(__file__).resolve().parents[2]
WEB_REPO=Path.home()/"workspace/desifaces-web"
WEB_BASE="35b641e4935f394f06bbd8a26174f8be3ee74eed"
WEB="ecef480a40e56fd0975d901803ceefe20af14e30"
BACKEND_BASE="a72e887ca19caec646e9c60b6b3db10f44e928da"
BRANCH="fix/dev-saved-workflow-resume-20261216"
WEB_IMAGE="sha256:8d68df3fec6cd167851b5d8e6d6d2cd23a85d48694da0507367f30f1a7b29adb"
DIRECTOR="df-svc-director"
WEB_NAME="df-web-dev"
ROUTE="services/svc-director/app/app/studio_routes.py"
STORY="ea96622b-ffe7-5010-b348-240abd7973fa"
WORKFLOW="75e8879f-35ab-48db-9c3a-5e1149643e3c"

def say(s): print(s,flush=True)
def run(*args,input=None,env=None):
    p=subprocess.run(args,input=input,env=env,stdout=subprocess.PIPE,stderr=subprocess.PIPE)
    if p.returncode: raise RuntimeError("COMMAND_FAILED:"+args[0]+":"+str(p.returncode))
    return p.stdout
def git(repo,*args): return run("git","-C",str(repo),*args).decode().strip()
def inspect(name): return json.loads(run("docker","inspect",name))[0]
def image(name): return run("docker","image","inspect",name,"--format","{{.Id}}").decode().strip()
def helper():
    spec=importlib.util.spec_from_file_location("release_helper",ROOT/"scripts/ops/deploy-dev-longform-git.py")
    mod=importlib.util.module_from_spec(spec);spec.loader.exec_module(mod);return mod
def build(out,name,*args):
    with (out/(name+".log")).open("wb") as f:
        subprocess.run(["docker","build",*args],stdout=f,stderr=subprocess.STDOUT,check=True)
def mounted_targets(c):
    return sorted((m["Type"],m.get("Name") or m["Source"],m["Destination"],m["RW"]) for m in c.get("Mounts") or [])
def reject_shadow(c,path):
    target=PurePosixPath(path)
    for m in c.get("Mounts") or []:
        p=PurePosixPath(m["Destination"])
        if target==p or p in target.parents or target in p.parents:
            raise RuntimeError("CODE_MOUNT_REQUIRES_REVIEW:"+m["Destination"])
def aliases(name,c):
    return {n:{"Aliases":list(dict.fromkeys([name]+[a for a in v.get("Aliases") or [] if a!=c["Id"][:12] and not a.startswith(name+"-rollback-")]))}
            for n,v in c["NetworkSettings"]["Networks"].items()}
def config(name,c,im,rev,mod):
    hc=mod.reconcile_host_config(name,c)
    if hc.get("AutoRemove") or any(v.get("IPAMConfig") for v in c["NetworkSettings"]["Networks"].values()):
        raise RuntimeError("UNSUPPORTED_RUNTIME_CONFIG:"+name)
    cfg=copy.deepcopy(c["Config"]);cfg["Image"]=im
    if cfg.get("Hostname")==c["Id"][:12]:cfg["Hostname"]=""
    cfg["Labels"]=dict(cfg.get("Labels") or {});cfg["Labels"]["org.opencontainers.image.revision"]=rev
    cfg["HostConfig"]=hc;cfg["NetworkingConfig"]={"EndpointsConfig":aliases(name,c)}
    return cfg
def equal_config(c,other):
    for key in ("Env","Cmd","Entrypoint","User","WorkingDir","Healthcheck"):
        a=c["Config"].get(key);b=other["Config"].get(key)
        if key=="Env":a=sorted(a or []);b=sorted(b or [])
        if a!=b:raise RuntimeError("RUNTIME_CONFIG_CHANGED:"+key)
    if mounted_targets(c)!=mounted_targets(other):raise RuntimeError("RUNTIME_MOUNTS_CHANGED")
    if c["HostConfig"].get("PortBindings")!=other["HostConfig"].get("PortBindings"):raise RuntimeError("RUNTIME_PORTS_CHANGED")
def proof(name,after):
    # Extract the exact candidate SQL before activation, so PostgreSQL proves
    # the lookup against the real story before either service is stopped.
    tree=ast.parse((ROOT/ROUTE).read_text())
    fn=next(n for n in tree.body if isinstance(n,ast.AsyncFunctionDef) and n.name=="_find_story_workflow")
    calls=[n for n in ast.walk(fn) if isinstance(n,ast.Call) and isinstance(n.func,ast.Attribute) and n.func.attr=="fetchval"]
    if len(calls)!=1:raise RuntimeError("UNEXPECTED_WORKFLOW_LOOKUP_SHAPE")
    sql=ast.literal_eval(calls[0].args[0])
    # The same existing story/workflow is read inside a PostgreSQL read-only
    # transaction using the actual Director database connection. No provider.
    code="""
import asyncio, json
from uuid import UUID
from app.db import open_business_pool,close_pools
from app.studio_routes import store
async def main():
    pool=await open_business_pool()
    try:
        async with pool.acquire() as c:
            async with c.transaction(readonly=True):
                story=UUID(%r); workflow=UUID(%r)
                account=await c.fetchval("select account_id from public.v3_studio_workflows where workflow_id=$1 and story_id=$2",workflow,story)
                assert account, "missing original workflow"
                view=await store.get_workflow(c,workflow_id=workflow,account_id=account)
                assert str(view.story_id)==str(story) and view.final_media_id
                data=view.model_dump(mode="json")
                assert sum(s["stage_type"]=="audio" and s["state"]=="approved" for s in data["stages"])==6
                assert any(s["stage_type"]=="fusion" and s["state"]=="approved" for s in data["stages"])
                if %r:
                    from app.studio_routes import _find_story_workflow
                    chosen=await _find_story_workflow(c,account_id=account,story_id=story,workflow_kind="shared_scene_conversation_story")
                else:
                    chosen=await c.fetchval(%r,account,story,"shared_scene_conversation_story")
                assert chosen==workflow, "legacy lookup did not recover original workflow"
                workflows=await c.fetch("select workflow_id::text,state,final_media_id::text from public.v3_studio_workflows where account_id=$1 and story_id=$2 order by workflow_id",account,story)
                print(json.dumps({"original":str(workflow),"state":data["state"],"final_media_id":str(view.final_media_id),"stages":[[s["stage_run_id"],s["stage_type"],s["state"]] for s in data["stages"]],"workflows":[dict(r) for r in workflows]},sort_keys=True))
    finally:
        await close_pools()
asyncio.run(main())
""" % (STORY,WORKFLOW,after,sql)
    return json.loads(run("docker","exec",name,"python","-c",code))
def ready(name):
    if name==WEB_NAME:
        argv=["node","-e","fetch('http://127.0.0.1:3000/auth/login',{signal:AbortSignal.timeout(3000)}).then(r=>{if(r.status!==200||!r.headers.get('content-type')?.includes('text/html'))process.exit(1)}).catch(()=>process.exit(1))"]
    else:
        argv=["node","-e","fetch(new URL('/api/health',process.env.DIRECTOR_BASE_URL),{signal:AbortSignal.timeout(4000)}).then(async r=>{if(!r.ok||typeof await r.json()!=='object')process.exit(1)}).catch(()=>process.exit(1))"]
    probe_container=WEB_NAME
    for _ in range(45):
        c=inspect(name)
        if not c["State"]["Running"]:raise RuntimeError("CANDIDATE_EXITED:"+name)
        if subprocess.run(["docker","exec",probe_container,*argv],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL).returncode==0:
            h=c["State"].get("Health",{}).get("Status")
            if h in (None,"healthy"):return
        time.sleep(2)
    raise RuntimeError("READINESS_FAILED:"+name)

def main():
    if socket.gethostname().split(".")[0]!="desifaces-dev":raise SystemExit("DEV host required")
    if os.environ.get("DF_DEV_MAINTENANCE")!="confirmed":raise SystemExit("Pause DEV generation and set DF_DEV_MAINTENANCE=confirmed")
    os.umask(0o077)
    release=git(ROOT,"rev-parse","HEAD")
    if release!=os.environ["DF_RELEASE_SHA"]:raise RuntimeError("UNPINNED_BACKEND_RELEASE")
    supported={ROUTE,"scripts/ops/test-saved-workflow-resume.py","scripts/ops/deploy-dev-saved-workflow-resume.py"}
    if set(git(ROOT,"diff","--name-only",BACKEND_BASE,release).splitlines())!=supported:raise RuntimeError("BACKEND_SCOPE_CHANGED")
    if git(ROOT,"status","--porcelain","--untracked-files=no"):raise RuntimeError("DIRTY_BACKEND_CHECKOUT")
    mod=helper();mod.idle()
    stamp=datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ")+"-"+uuid.uuid4().hex[:6]
    out=Path.home()/("desifaces-saved-workflow-release-"+stamp);out.mkdir(mode=0o700)
    say("EVIDENCE_DIRECTORY="+str(out))
    orig={n:inspect(n) for n in (DIRECTOR,WEB_NAME)}
    if any(not c["State"]["Running"] for c in orig.values()):raise RuntimeError("ORIGINAL_SERVICE_NOT_RUNNING")
    if orig[WEB_NAME]["Image"]!=WEB_IMAGE:raise RuntimeError("UNEXPECTED_WEB_BASELINE")
    path=run("docker","exec",DIRECTOR,"python","-c","import os,app.studio_routes as r;print(os.path.realpath(r.__file__))").decode().strip().splitlines()[-1]
    if not path.endswith("/app/studio_routes.py") or not path.startswith("/"):raise RuntimeError("UNEXPECTED_DIRECTOR_MODULE_PATH")
    if run("docker","exec",DIRECTOR,"cat",path)!=run("git","-C",str(ROOT),"show",BACKEND_BASE+":"+ROUTE):raise RuntimeError("DIRECTOR_SOURCE_DRIFT")
    reject_shadow(orig[DIRECTOR],path);reject_shadow(orig[WEB_NAME],"/app")
    ready(DIRECTOR);ready(WEB_NAME)
    before=proof(DIRECTOR,False);(out/"before.json").write_text(json.dumps(before,indent=2))
    say("ORIGINAL_COMPLETED_CONVERSATION=PASS")
    say("POSTGRESQL_CANDIDATE_LOOKUP=PASS")
    subprocess.run([sys.executable,str(ROOT/"scripts/ops/test-saved-workflow-resume.py")],check=True)
    git(WEB_REPO,"fetch","origin",BRANCH)
    if git(WEB_REPO,"rev-parse","FETCH_HEAD")!=WEB:raise RuntimeError("WEB_RELEASE_PIN_MISMATCH")
    expected={"web/components/MultiPersonDirector.tsx","web/lib/contracts.ts","web/lib/artifact-taxonomy.ts","web/tests/artifact-taxonomy.test.ts","web/Dockerfile"}
    if set(git(WEB_REPO,"diff","--name-only",WEB_BASE,WEB).splitlines())!=expected:raise RuntimeError("WEB_SCOPE_CHANGED")
    source=out/"web-source";source.mkdir()
    archive=out/"web-source.tar"
    with archive.open("wb") as f:subprocess.run(["git","-C",str(WEB_REPO),"archive","--format=tar",WEB,"web"],stdout=f,check=True)
    subprocess.run(["tar","-xf",str(archive),"-C",str(source)],check=True);archive.unlink()
    wt="desifaces-web-resume-dev:"+WEB[:12]
    say("BUILDING_WEB_CANDIDATE")
    build(out,"web","--label","org.opencontainers.image.revision="+WEB,"--build-arg","NEXT_PUBLIC_DF_UNIFIED_TRANSLATION_ENGINE_ENABLED=true","-t",wt,str(source/"web"))
    say("WEB_BUILD_AND_CONTRACT_TESTS=PASS")
    context=out/"director-source";context.mkdir()
    (context/"studio_routes.py").write_bytes((ROOT/ROUTE).read_bytes())
    base="desifaces-resume-director-baseline:"+orig[DIRECTOR]["Image"].split(":")[1][:12]
    run("docker","image","tag",orig[DIRECTOR]["Image"],base)
    (context/"Dockerfile").write_text("FROM "+base+"\nCOPY studio_routes.py "+path+"\nRUN python -m py_compile "+path+"\n")
    dt="desifaces-director-resume-dev:"+release[:12]
    build(out,"director","--label","org.opencontainers.image.revision="+release,"-t",dt,str(context))
    ims={DIRECTOR:image(dt),WEB_NAME:image(wt)}
    # Isolated API import/OpenAPI, using the current runtime env and read-only
    # dependency mounts; no external network or DB connectivity.
    variables=dict(x.split("=",1) for x in orig[DIRECTOR]["Config"].get("Env") or [])
    env=dict(os.environ);env.update(variables)
    cmd=["docker","run","--rm","--network","none","--entrypoint","python"]
    for key in variables:cmd+=["-e",key]
    for m in orig[DIRECTOR].get("Mounts") or []:
        if m["Type"] not in ("bind","volume"):raise RuntimeError("UNSUPPORTED_DIRECTOR_IMPORT_MOUNT")
        source=m["Name"] if m["Type"]=="volume" else m["Source"]
        if any("," in x for x in (source,m["Destination"])):raise RuntimeError("UNSUPPORTED_MOUNT_SYNTAX")
        cmd+=["--mount","type="+m["Type"]+",source="+source+",target="+m["Destination"]+",readonly"]
    test="from app.main import app; p='/api/director/stories/{story_id}/studio-workflows'; assert any(r.path==p and 'GET' in (r.methods or []) for r in app.routes); assert any(r.path==p and 'POST' in (r.methods or []) for r in app.routes)"
    run(*cmd,ims[DIRECTOR],"-c",test,env=env)
    say("DIRECTOR_OFFLINE_ROUTE_CERTIFICATION=PASS")
    # Create both replacement containers before stopping either live service.
    staged={};backups={};protected={n:inspect(n)["Id"] for n in run("docker","ps","--format","{{.Names}}").decode().splitlines() if n not in orig}
    names=(DIRECTOR,WEB_NAME)
    try:
        for n in names:
            tmp=n+"-candidate-"+stamp
            cid=mod.create_container(tmp,config(n,orig[n],ims[n],release if n==DIRECTOR else WEB,mod))
            staged[n]=cid
            c=inspect(cid)
            if c["Image"]!=ims[n] or c["State"]["Running"]:raise RuntimeError("STAGED_STATE_MISMATCH")
            equal_config(orig[n],c)
            say("CONTAINER_CREATE_CERTIFIED="+n)
        mod.idle()
        for n in names:
            if inspect(n)["Id"]!=orig[n]["Id"]:raise RuntimeError("LIVE_SERVICE_CHANGED:"+n)
        for n in names:
            backups[n]=n+"-rollback-"+stamp
            run("docker","stop",orig[n]["Id"])
            run("docker","rename",orig[n]["Id"],backups[n])
            run("docker","rename",staged[n],n)
            run("docker","start",staged[n])
            ready(n);equal_config(orig[n],inspect(n));say("READINESS=PASS:"+n)
            actual=inspect(n)["NetworkSettings"]["Networks"]
            for net,want in aliases(n,orig[n]).items():
                if net not in actual or not set(want["Aliases"]).issubset(actual[net].get("Aliases") or []):raise RuntimeError("NETWORK_ALIAS_CHANGED:"+n)
        if run("docker","exec",DIRECTOR,"cat",path)!=(ROOT/ROUTE).read_bytes():raise RuntimeError("DEPLOYED_ROUTE_SOURCE_MISMATCH")
        after=proof(DIRECTOR,True)
        if before!=after:raise RuntimeError("SAVED_WORKFLOW_DATA_CHANGED")
        (out/"after.json").write_text(json.dumps(after,indent=2))
        say("ORIGINAL_WORKFLOW_AND_APPROVALS_PRESERVED=PASS")
        subprocess.run([sys.executable,str(ROOT/"scripts/ops/certify-dev-platform-readonly.py")],check=True)
        for n,cid in protected.items():
            if inspect(n)["Id"]!=cid:raise RuntimeError("PROTECTED_SERVICE_CHANGED:"+n)
        (out/"receipt.json").write_text(json.dumps({"web_commit":WEB,"backend_commit":release,"images":ims,"rollback_containers":backups,"original_workflow":WORKFLOW,"authenticated_browser_recheck_required":True,"production_touched":False},indent=2))
    except BaseException:
        # Remove only the exact staged objects; restart originals by ID.
        failures=[]
        for n in reversed(names):
            try:
                cid=staged.get(n)
                if cid:run("docker","rm","-f",cid)
                else:
                    try:partial=inspect(n+"-candidate-"+stamp)
                    except RuntimeError:partial=None
                    if partial and partial["Image"]==ims[n] and not partial["State"]["Running"]:run("docker","rm",partial["Id"])
                original=inspect(orig[n]["Id"])
                if original["Name"].lstrip("/")!=n:run("docker","rename",original["Id"],n)
                if not original["State"]["Running"]:run("docker","start",original["Id"])
                ready(n)
            except Exception:failures.append(n)
        say("ROLLBACK="+("FAIL:"+",".join(failures) if failures else "PASS"))
        raise
    say("DEV_SAVED_WORKFLOW_DEPLOYMENT=PASS")
    say("AUTHENTICATED_BROWSER_RECHECK_REQUIRED=YES")
    say("NEW_PROVIDER_GENERATION=NO")
    say("PRODUCTION_TOUCHED=NO")
    say("RECEIPT="+str(out/"receipt.json"))

if __name__=="__main__":main()
