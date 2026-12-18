#!/usr/bin/env python3
"""Activate only the qualified DEV trio. Exact runtime configuration and
original containers are retained; restore serving containers on any failure.
Requires DEV maintenance (no new work) and a successful isolated receipt.
"""
import importlib.util,json,os,re,socket,subprocess,sys,time,uuid
from pathlib import Path
HERE=Path(__file__).resolve().parent
ROOT=HERE.parents[3]
def load(name,path):
    spec=importlib.util.spec_from_file_location(name,path)
    mod=importlib.util.module_from_spec(spec);spec.loader.exec_module(mod);return mod
dev=load("dev_auth",HERE/"qualify-dev-auth-boundary.py")
ops=load("existing_dev_release",ROOT/"scripts/ops/deploy-dev-saved-workflow-resume.py")
h=ops.helper()
check=dev.check
def run(*args): return h.run(*args)
def snapshot():
    return {n:h.inspect(n)["Id"] for n in run("docker","ps","--format","{{.Names}}").decode().splitlines()}
def health(name):
    for _ in range(45):
        c=h.inspect(name)
        check(c["State"]["Running"],"DEV_CANDIDATE_EXITED:"+name)
        if name=="df-web-dev":
            cmd=["node","-e","fetch('http://127.0.0.1:3000/auth/login',{signal:AbortSignal.timeout(3000)}).then(r=>{if(r.status!==200||!r.headers.get('content-type')?.includes('text/html'))process.exit(1)}).catch(()=>process.exit(1))"]
        else:
            cmd=["python","-c","import os,json,urllib.request; u='http://127.0.0.1:'+os.environ['PORT']+'/api/health'; assert isinstance(json.load(urllib.request.urlopen(u,timeout=3)),dict)"]
        p=subprocess.run(["docker","exec",name,*cmd],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
        if not p.returncode and c["State"].get("Health",{}).get("Status") in (None,"healthy"):return
        time.sleep(2)
    raise RuntimeError("DEV_HEALTH_FAILED:"+name)
def platform():
    subprocess.run([sys.executable,str(ROOT/"scripts/ops/certify-dev-platform-readonly.py")],check=True)
def main():
    check(__debug__ and socket.gethostname().split(".")[0]=="desifaces-dev","DEV_HOST_REQUIRED")
    check(os.environ.get("DF_DEV_MAINTENANCE")=="confirmed","DEV_MAINTENANCE_REQUIRED")
    os.umask(0o077)
    p=Path(sys.argv[1]).resolve()
    check(p.parent.parent==Path.home() and p.parent.name.startswith("desifaces-dev-auth-qualification-") and p.name=="receipt.json","INVALID_QUALIFICATION_RECEIPT")
    r=json.loads(p.read_text())
    rev=os.environ.get("DF_RELEASE_SHA","")
    check(re.fullmatch("[a-f0-9]{40}",rev) and dev.git(ROOT,"rev-parse","HEAD").decode().strip()==rev==r["backend_revision"],"RELEASE_PIN_DRIFT")
    check(r["web_revision"]==dev.WEB_SHA and r["isolated_auth_ledger"]=="PASS" and r["cleanup"] and r["live_container_identities_unchanged"],"DEV_ISOLATED_AUTH_GATE_REQUIRED")
    check(snapshot()==r["live_baseline_ids"],"LIVE_DEV_RUNTIME_DRIFT")
    names={"core":"df-svc-core","pricing":"df-svc-pricing","web":"df-web-dev"}
    orig={role:h.inspect(name) for role,name in names.items()}
    for role,c in orig.items():
        check(c["Image"]==r["baseline_images"][role],"DEV_BASE_IMAGE_DRIFT:"+role)
        check(ops.image(r["candidate_images"][role])==r["candidate_images"][role],"CANDIDATE_IMAGE_MISSING:"+role)
        if role=="web":ops.reject_shadow(c,"/app")
        for module,source in dev.PATCHES.get(role,{}).items():
            # Resolve and compare effective source once more against the
            # original reviewed Git blob before creating replacements.
            cmd="import importlib,os,sys; print(os.path.realpath(importlib.import_module(sys.argv[1]).__file__))"
            path=run("docker","exec",names[role],"python","-c",cmd,module).decode().strip().splitlines()[-1]
            check(run("docker","exec",names[role],"cat",path)==dev.git(ROOT,"show",dev.PARENT+":"+source),"DEV_SOURCE_CHANGED:"+module)
            ops.reject_shadow(c,path)
    h.idle()
    platform()
    stamp=uuid.uuid4().hex[:10]
    staged={};backups={};changed=[];success=False
    try:
        for role,name in names.items():
            tmp=name+"-auth-candidate-"+stamp
            cfg=ops.config(name,orig[role],r["candidate_images"][role],dev.WEB_SHA if role=="web" else rev,h)
            # No secret values are written to a log or changed.
            staged[role]=h.create_container(tmp,cfg)
            c=h.inspect(staged[role])
            check(c["Image"]==r["candidate_images"][role] and not c["State"]["Running"],"STAGED_IMAGE_DRIFT:"+role)
            ops.equal_config(orig[role],c)
        h.idle()
        check(snapshot()==r["live_baseline_ids"],"LIVE_DEV_RUNTIME_DRIFT")
        for role,name in names.items():
            old=orig[role]["Id"];backup=name+"-auth-rollback-"+stamp
            changed.append(role)
            run("docker","stop",old)
            run("docker","rename",old,backup)
            backups[role]=backup
            run("docker","rename",staged[role],name)
            run("docker","start",staged[role])
            health(name);ops.equal_config(orig[role],h.inspect(name))
            actual=h.inspect(name)["NetworkSettings"]["Networks"]
            for net,want in ops.aliases(name,orig[role]).items():
                check(net in actual and set(want["Aliases"]).issubset(actual[net].get("Aliases") or []),"NETWORK_ALIAS_DRIFT")
            for module,source in dev.PATCHES.get(role,{}).items():
                cmd="import importlib,os,sys; print(os.path.realpath(importlib.import_module(sys.argv[1]).__file__))"
                path=run("docker","exec",name,"python","-c",cmd,module).decode().strip().splitlines()[-1]
                check(run("docker","exec",name,"cat",path)==dev.git(ROOT,"show",rev+":"+source),"DEPLOYED_GIT_SOURCE_DRIFT:"+module)
            print("DEV_ACTIVATED="+role,flush=True)
        platform()
        for n,old in r["live_baseline_ids"].items():
            if n not in names.values():check(h.inspect(n)["Id"]==old,"PROTECTED_DEV_SERVICE_CHANGED:"+n)
        success=True
    finally:
        if not success:
            for role,name in reversed(list(names.items())):
                if role in staged:
                    run("docker","rm","-f",staged[role])
                if role in changed:
                    old=orig[role]["Id"]
                    c=h.inspect(old)
                    if c["Name"].lstrip("/")!=name:run("docker","rename",old,name)
                    if not c["State"]["Running"]:run("docker","start",old)
                    health(name)
            check(snapshot()==r["live_baseline_ids"],"DEV_ROLLBACK_IDENTITY_MISMATCH")
            print("DEV_AUTH_ROLLBACK=PASS",flush=True)
        else:
            (p.parent/"dev-activation-receipt.json").write_text(json.dumps({"qualification":str(p),"backend_revision":rev,"web_revision":dev.WEB_SHA,"images":r["candidate_images"],"rollback_containers":backups,"dev_activation":"PASS","provider_browser_acceptance_required":True,"production_touched":False},indent=2))
            print("DEV_AUTH_ACTIVATION=PASS",flush=True)
            print("DEV_AUTH_ACTIVATION_RECEIPT="+str(p.parent/"dev-activation-receipt.json"),flush=True)
        print("PRODUCTION_TOUCHED=NO",flush=True)
if __name__=="__main__":main()
