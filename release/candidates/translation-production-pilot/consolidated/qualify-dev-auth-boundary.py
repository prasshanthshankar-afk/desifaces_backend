#!/usr/bin/env python3
"""Build from frozen DEV images and Git source; certify on an isolated DEV snapshot.
No serving service is stopped, no live DB modification or production data access.
A passing receipt is a prerequisite, not permission to cut over.
"""
import hashlib, importlib.util, json, os, re, secrets, shutil, socket, subprocess, sys, tempfile, time
from pathlib import Path

HERE=Path(__file__).resolve().parent
ROOT=HERE.parents[3]
PARENT="2e1cd0164fdefdf90196d136a5d930c6e1c5f40e"
WEB_BASE="ecef480a40e56fd0975d901803ceefe20af14e30"
WEB_SHA="6c87285920ee316f6a27743471d1ecd167c72341"
WEB_BRANCH="fix/verified-billing-boundary-20261218"
PATCHES={
    "core":{"app.routes.auth":"services/svc-core/app/app/routes/auth.py"},
    "pricing":{"app.api.deps":"services/svc-pricing/app/app/api/deps.py",
               "app.api.routes.credits":"services/svc-pricing/app/app/api/routes/credits.py"},
}
def load(name,file):
    spec=importlib.util.spec_from_file_location(name,HERE/file)
    mod=importlib.util.module_from_spec(spec);spec.loader.exec_module(mod);return mod
b=load("billing_boundary","resume-consolidated-billing-qualification.py")
q=b.q
def git(repo,*args):
    return subprocess.check_output(["git","-C",str(repo),*args])
def say(line): print(line,flush=True)
def check(condition,label):
    if not condition: raise RuntimeError(label)
def snapshot():
    return {n:q.inspect(n)["Id"] for n in q.run("docker","ps","--format","{{.Names}}").decode().splitlines()}
def blob(data): return hashlib.sha256(data).hexdigest()
def build(tag,context,revision,network):
    log=q.OUT/("private-"+tag.split(":")[0]+"-build.log")
    with log.open("wb") as f:
        subprocess.run(["docker","build","--pull=false","--network="+network,
            "--label","org.opencontainers.image.revision="+revision,"-t",tag,str(context)],
            stdout=f,stderr=subprocess.STDOUT,timeout=1800,check=True)
    return q.image(tag)["Id"]
def resolved(name,module):
    code="import importlib,os,sys; print(os.path.realpath(importlib.import_module(sys.argv[1]).__file__))"
    return q.run("docker","exec",name,"python","-c",code,module).decode().strip().splitlines()[-1]
def backend(role,c,rev):
    name="df-svc-"+role
    ctx=q.OUT/("build-"+role);ctx.mkdir()
    base="desifaces-auth-baseline:"+role+"-"+c["Image"].split(":")[1][:12]
    q.run("docker","tag",c["Image"],base)
    lines=["FROM "+base]
    for module,source in PATCHES[role].items():
        dest=resolved(name,module)
        check(dest.startswith("/app/") and dest.endswith(".py"),"UNEXPECTED_MODULE_PATH:"+module)
        # Never build on top of a stale or locally modified effective route.
        old=q.run("docker","exec",name,"cat",dest)
        check(old==git(ROOT,"show",PARENT+":"+source),"DEV_RUNTIME_GIT_BASELINE_DRIFT:"+module)
        for mount in c.get("Mounts",[]):
            target=mount["Destination"].rstrip("/")
            check(dest!=target and not dest.startswith(target+"/"),"PATCH_SHADOWED_BY_MOUNT:"+module)
        artifact=ctx/Path(source).name
        artifact.write_bytes(git(ROOT,"show",rev+":"+source))
        lines.append("COPY "+artifact.name+" "+dest)
        lines.append("RUN python -m py_compile "+dest)
        say("GIT_RUNTIME_BASELINE=PASS:"+module)
    if role=="pricing":
        lines.append("RUN python -m pip install --disable-pip-version-check --no-deps PyJWT==2.13.0 && python -c 'import jwt; assert jwt.__version__ == \"2.13.0\"'")
    (ctx/"Dockerfile").write_text("\n".join(lines)+"\n")
    im=build("desifaces-auth-"+role+":"+rev[:12],ctx,rev,"default" if role=="pricing" else "none")
    say("IMMUTABLE_AUTH_IMAGE_BUILT="+role)
    return im
def web(c):
    check(c["Image"]==q.LOCK["web"]["observed_dev_image"],"FROZEN_DEV_WEB_IMAGE_DRIFT")
    repo=Path.home()/"workspace/desifaces-web"
    subprocess.run(["git","-C",str(repo),"fetch","origin",WEB_BRANCH],check=True)
    check(git(repo,"rev-parse","FETCH_HEAD").decode().strip()==WEB_SHA,"WEB_GIT_PIN_DRIFT")
    paths=git(repo,"diff","--name-only",WEB_BASE,WEB_SHA).decode().splitlines()
    check(set(paths)=={"web/app/api/gateway/[service]/[...path]/route.ts","web/tests/test-gateway-auth.mjs"},"WEB_CHANGE_SCOPE_DRIFT")
    source=q.OUT/"web-source";source.mkdir()
    archive=q.OUT/"web-source.tar"
    with archive.open("wb") as f:subprocess.run(["git","-C",str(repo),"archive",WEB_SHA,"web"],stdout=f,check=True)
    subprocess.run(["tar","-xf",str(archive),"-C",str(source)],check=True);archive.unlink()
    ctx=source/"web"
    check(not any(p.is_file() for p in ctx.rglob(".env*") if p.name not in (".env.example", ".env.sample", ".env.template")),"ENV_FILE_IN_BUILD_CONTEXT")
    df=ctx/"Dockerfile"
    recipe=df.read_text()
    base="desifaces-auth-baseline:web-"+c["Image"].split(":")[1][:12]
    q.run("docker","tag",c["Image"],base)
    anchors=[
        ("FROM node:22-alpine AS deps\nWORKDIR /app\nCOPY package*.json ./\nRUN npm install","FROM "+base+" AS deps"),
        ("FROM node:22-alpine AS build\nWORKDIR /app","FROM "+base+" AS build\nWORKDIR /app\nRUN rm -rf /app/.next /app/public"),
        ("FROM node:22-alpine AS runtime\nWORKDIR /app","FROM "+base+" AS runtime\nWORKDIR /app\nRUN rm -rf /app/.next /app/public"),
    ]
    for a,v in anchors:
        check(recipe.count(a)==1,"FROZEN_WEB_DOCKERFILE_DRIFT")
        recipe=recipe.replace(a,v,1)
    df.write_text(recipe)
    nav=(ctx/"components/ProductShell.tsx").read_text()
    check(all(x in nav for x in q.LOCK["web"]["expected_navigation"]),"APPROVED_NAVIGATION_DRIFT")
    tag="desifaces-auth-web:"+WEB_SHA[:12]
    log=q.OUT/"private-web-build.log"
    with log.open("wb") as f:
        subprocess.run(["docker","build","--pull=false","--network=none",
            "--label","org.opencontainers.image.revision="+WEB_SHA,
            "--build-arg","NEXT_PUBLIC_DF_UNIFIED_TRANSLATION_ENGINE_ENABLED=true","-t",tag,str(ctx)],
            stdout=f,stderr=subprocess.STDOUT,timeout=1800,check=True)
    im=q.image(tag)["Id"]
    # Execute the route regression test using the frozen Node/dependencies.
    q.run("docker","run","--rm","--pull=never","--network=none",
        "--mount","type=bind,source="+str(ctx)+",target=/auth-source,readonly",
        "--entrypoint","node",im,"/auth-source/tests/test-gateway-auth.mjs",
        "/auth-source/app/api/gateway/[service]/[...path]/route.ts",timeout=90)
    say("LATEST_WEB_BUILD_AND_AUTH_TESTS=PASS")
    return im
def shared(c):
    result=[]
    # Only Python shared code roots may be bound, never credentials, media,
    # Redis or database volumes. Preserve effective read-only imports.
    for m in c.get("Mounts",[]):
        target=m["Destination"]
        if m["Type"]=="bind" and re.fullmatch(r"/app/(?:desifaces_shared|shared|services/shared)(?:/.*)?",target):
            check("," not in m["Source"] and "," not in target,"UNSAFE_MOUNT_SYNTAX")
            result.append((m["Source"],target))
    return result
def restore(db,pw):
    path=q.OUT/"dev-only.dump"
    with path.open("wb") as f,(q.OUT/"private-backup.log").open("wb") as log:
        subprocess.run(["docker","exec","-e","PGOPTIONS=-c default_transaction_read_only=on",
            "desifaces-db","sh","-ec",'pg_dump -Fc --lock-wait-timeout=5000 -U "$POSTGRES_USER" -d "$POSTGRES_DB"'],
            stdout=f,stderr=log,timeout=900,check=True)
    digest=q.digest(path)
    n=q.create("db",db["Image"],["--memory","1g","--network-alias","desifaces-db",
        "--env-file",q.envfile("db",{"POSTGRES_USER":"desifaces_admin","POSTGRES_DB":"desifaces","POSTGRES_PASSWORD":pw})])
    for _ in range(60):
        if not q.run("docker","exec",n,"pg_isready","-h","127.0.0.1","-U","desifaces_admin","-d","desifaces",check=False).returncode:break
        time.sleep(1)
    else:raise RuntimeError("ISOLATED_DATABASE_UNAVAILABLE")
    with path.open("rb") as f,(q.OUT/"private-restore.log").open("wb") as log:
        subprocess.run(["docker","exec","-i",n,"pg_restore","--exit-on-error","--single-transaction","--no-owner","--no-privileges","-U","desifaces_admin","-d","desifaces"],
            stdin=f,stdout=log,stderr=subprocess.STDOUT,timeout=900,check=True)
    path.unlink()
    say("DEV_ONLY_SNAPSHOT_RESTORE=PASS")
    return n,digest
def stack(containers,ims,pw,key,service_key):
    aliases={"desifaces-db","desifaces-redis"}
    for role,c in containers.items():
        aliases.update((role,"svc-"+role,"df-svc-"+role) if role!="web" else ("web","df-web-dev"))
        for nw in c["NetworkSettings"]["Networks"].values():
            aliases.update(x for x in nw.get("Aliases") or [] if x)
    running={}
    for role,c in containers.items():
        im=ims.get(role,c["Image"])
        e=q.clone_env(q.env(c),pw,key,aliases)
        e.update(JWT_SECRET=key,DF_PRICING_INTERNAL_BEARER=service_key,SVC_TO_SVC_BEARER=service_key,
            DF_OFFLINE_PRICING_ACCEPTANCE="1",DF_APPLE_IAP_ENABLE="false",DF_GOOGLE_PLAY_IAP_ENABLE="false",
            DF_PAYMENT_GATEWAY_ENABLED="false",GOOGLE_PLAY_VALIDATE_PURCHASES="0")
        if role=="web":
            e.update(CORE_BASE_URL="http://core:8000",PRICING_BASE_URL="http://pricing:8009")
        conf=c["Config"]
        actual_port=3000 if role=="web" else int(e.get("PORT") or q.PORTS[role])
        extra=["--memory","768m" if role!="web" else "1024m","--env-file",q.envfile(role,e),"--network-alias",role]
        for a in (("df-web-dev",) if role=="web" else ("df-svc-"+role,"svc-"+role)):extra+=["--network-alias",a]
        if conf.get("WorkingDir"):extra+=["--workdir",conf["WorkingDir"]]
        if conf.get("User"):extra+=["--user",conf["User"]]
        ep=conf.get("Entrypoint") or []
        extra+=["--entrypoint",ep[0] if ep else ""]
        binds=shared(c)
        for src,target in binds:extra+=["--mount","type=bind,source="+src+",target="+target+",readonly"]
        n=q.create(role,im,extra,ep[1:]+(conf.get("Cmd") or []),binds)
        running[role]=(n,actual_port)
    for role,(name,port) in running.items():
        ok=q.check(name,port,"/auth/login" if role=="web" else "/api/health",role=="web",attempts=45)
        if not ok:q.save_logs(name)
        check(ok,"ISOLATED_HEALTH_FAILED:"+role)
        q.RESULT[role+"_health"]="PASS"
        if role!="web":
            check(q.check(name,port,"/openapi.json"),"OPENAPI_FAILED:"+role)
            q.RESULT[role+"_openapi"]="PASS"
        say("ISOLATED_HEALTH=PASS:"+role)
    return running
def main():
    check(__debug__ and socket.gethostname().split(".")[0]=="desifaces-dev","DEV_HOST_REQUIRED")
    os.umask(0o077)
    rev=os.environ.get("DF_RELEASE_SHA","")
    check(re.fullmatch("[a-f0-9]{40}",rev) and git(ROOT,"rev-parse","HEAD").decode().strip()==rev,"RELEASE_PIN_REQUIRED")
    q.D=["docker"];q.BLOCKERS=set();q.OUT=Path(tempfile.mkdtemp(prefix="desifaces-dev-auth-qualification-",dir=Path.home()))
    say("DEV_AUTH_EVIDENCE_DIRECTORY="+str(q.OUT))
    q.LIVE_SNAPSHOT=snapshot()
    q.LIVE_VOLUMES={m["Name"] for n in q.LIVE_SNAPSHOT for m in q.inspect(n).get("Mounts",[]) if m["Type"]=="volume"}
    containers={k:q.inspect("df-web-dev" if k=="web" else "df-svc-"+k) for k in ("core","pricing","face","web")}
    core,pricing=map(lambda k:q.env(containers[k]),("core","pricing"))
    for k,default in [("JWT_SECRET",""),("JWT_ISSUER","desifaces"),("JWT_AUDIENCE","desifaces_clients"),("JWT_ALG","HS256")]:
        # No values or hashes of production or DEV secrets are printed.
        cv=core.get(k,default).strip();pv=pricing.get(k,default).strip()
        check(cv and cv==pv,"DEV_CORE_PRICING_AUTH_CONFIG_MISMATCH:"+k)
    check(core.get("JWT_ALG","HS256").strip()=="HS256","DEV_SIGNING_ALGORITHM_REVIEW")
    say("DEV_EXISTING_AUTH_CONFIGURATION_PARITY=PASS")
    check(shutil.disk_usage(Path.home()).free>=10*1024**3,"DEV_DISK_HEADROOM")
    ims={}
    receipt={"backend_revision":rev,"web_revision":WEB_SHA,"candidate_images":ims,"live_baseline_ids":q.LIVE_SNAPSHOT,"baseline_images":{k:v["Image"] for k,v in containers.items()},"isolated_auth_ledger":"FAIL","live_activation":False,"production_touched":False}
    try:
        for role in ("core","pricing"):ims[role]=backend(role,containers[role],rev)
        ims["web"]=web(containers["web"])
        check(int(re.search(r"MemAvailable:\s+(\d+)",Path("/proc/meminfo").read_text()).group(1))>=3500*1024,"DEV_RAM_HEADROOM")
        q.PREFIX="df-dev-auth-"+secrets.token_hex(5)
        net=q.PREFIX+"-net"
        q.run("docker","network","create","--internal","--label","desifaces.run="+q.PREFIX,net)
        q.NET=net
        check(json.loads(q.run("docker","network","inspect",net))[0]["Internal"],"CLONE_NETWORK_NOT_INTERNAL")
        pw=secrets.token_urlsafe(32)
        clone,digest=restore(q.inspect("desifaces-db"),pw);receipt["dev_backup_sha256"]=digest
        q.create("redis",q.inspect("desifaces-redis")["Image"],["--memory","128m","--network-alias","desifaces-redis"],["redis-server","--save","","--appendonly","no"])
        before=b.b.fingerprint(clone,b.PROTECTED)
        running=stack(containers,ims,pw,secrets.token_urlsafe(48),secrets.token_urlsafe(48))
        check(before==b.b.fingerprint(clone,b.PROTECTED),"STARTUP_FINANCIAL_DRIFT")
        p=q.run("docker","exec","-i",running["pricing"][0],"python","-",q.ACCOUNT,str(running["web"][1]),str(running["pricing"][1]),data=b.BILLING_TEST.encode(),timeout=420,check=False)
        (q.OUT/"private-authenticated-billing.log").write_bytes(p.stdout+b"\n"+p.stderr)
        for line in p.stdout.decode(errors="replace").splitlines():
            if re.fullmatch(r"(AUTHENTICATED_[A-Z_]+|BILLING_(?:RUNNER_INITIALIZED|APPROVED_ACCOUNT_RESOLVED))=(PASS|FAIL)",line) or re.fullmatch(r"BILLING_HTTP_STATUS=[A-Z_]+:\d{3}",line):say(line)
        check(p.returncode==0 and b"AUTHENTICATED_BILLING_READONLY=PASS" in p.stdout,"AUTHENTICATED_BILLING_GATE_FAILED")
        check(before==b.b.fingerprint(clone,b.PROTECTED),"BILLING_READONLY_FINANCIAL_DRIFT")
        say("AUTHENTICATED_BILLING_DATA_PRESERVATION=PASS")
        unit=git(ROOT,"show",rev+":"+str(HERE.relative_to(ROOT))+"/test-pricing-auth.py")
        result=q.run("docker","exec","-i",running["pricing"][0],"python","-",data=unit,timeout=120,check=False)
        (q.OUT/"private-pricing-unit.log").write_bytes(result.stdout+b"\n"+result.stderr)
        check(result.returncode==0,"ACTUAL_PRICING_DEPENDENCY_TEST_FAILED")
        p=q.run_current_pricing(running)
        (q.OUT/"private-pricebook-ledger.log").write_bytes(p.stdout+b"\n"+p.stderr)
        for line in p.stdout.decode(errors="replace").splitlines():
            if re.fullmatch(r"[A-Z_]+=(PASS|FAIL)",line):say(line)
        check(p.returncode==0 and b"REAL_PRICEBOOK_RESERVATION_LEDGER_API_ACCEPTANCE=PASS" in p.stdout,"REAL_PRICEBOOK_LEDGER_FAILED")
        receipt["isolated_auth_ledger"]="PASS"
    finally:
        q.cleanup()
        receipt["cleanup"]="OFFLINE_CLEANUP_REVIEW" not in q.BLOCKERS
        receipt["live_container_identities_unchanged"]=snapshot()==q.LIVE_SNAPSHOT
        (q.OUT/"receipt.json").write_text(json.dumps(receipt,indent=2))
        say("DEV_AUTH_QUALIFICATION_RECEIPT="+str(q.OUT/"receipt.json"))
        say("LIVE_DEV_CONTAINER_IDENTITIES_UNCHANGED="+("PASS" if receipt["live_container_identities_unchanged"] else "FAIL"))
        say("PRODUCTION_TOUCHED=NO")
        say("DEV_AUTH_CANDIDATE_ISOLATED_GATE="+receipt["isolated_auth_ledger"])
        check(receipt["cleanup"] and receipt["live_container_identities_unchanged"],"ISOLATED_CLEANUP_OR_LIVE_DRIFT")
if __name__=="__main__":main()
