#!/usr/bin/env python3
"""Prepare the exact 29-role production candidate following certified DEV auth.
All restore/migration/API acceptance runs are isolated on the production host.
Never activate, replace, restart or modify any serving resource.
"""
import hashlib, importlib.util, json, os, re, secrets, shutil, socket, subprocess, sys, tempfile, time, traceback
from pathlib import Path
HERE=Path(__file__).resolve().parent
HOME=Path.home()
DEV_REV="fb38cd7c0cfbdbff7bdbe352b8d387ab12a81a29"
WEB_REV="6c87285920ee316f6a27743471d1ecd167c72341"
DEV_RECEIPT=HOME/"desifaces-dev-auth-qualification-8_uojlu9"
ORIGINAL=HOME/"desifaces-consolidated-stage-y3rmep9m"
ORIGINAL_QUAL=HOME/"desifaces-consolidated-pricing-recheck-qw8j9l0b"
IMAGES={
    "core":"sha256:539009c8a43b6589aed1776df421cab2b0ce5f8626f58bfa79e86296110c6cf1",
    "pricing":"sha256:ff54aced2cdc506e8abe15555e1c552ad045b375e3ce4bcfaca5ff4389ffb4f9",
    "web":"sha256:bd25fd4640cefba0cf6d04e6f45ab46bd6d9550dc3a5b0ea8e78a4aa4ac81103",
}
MODULES={
    "core":{"app.routes.auth":"1354828470075726fb9cfd4a0048574c09e86399"},
    "pricing":{"app.api.deps":"ddad5b8b73703f4a76e3d63b7ded8564143112f0",
               "app.api.routes.credits":"de24baadddaa180ea122fe5a373fbed2cde5b32b"},
}
WEB_FILES={
    "app/api/gateway/[service]/[...path]/route.ts":("gateway.ts","b60b2c396f8da6d4294efc3f5a958a046fb3ceb9"),
    "tests/test-gateway-auth.mjs":("test-gateway-auth.mjs","8e9a343408aba3089a348c6b8e887ab2db317476"),
}
AUTH_DEFAULTS={"JWT_SECRET":"","JWT_ISSUER":"desifaces","JWT_AUDIENCE":"desifaces_clients","JWT_ALG":"HS256"}
def load(name,file):
    spec=importlib.util.spec_from_file_location(name,HERE/file)
    module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module);return module
billing=load("billing_resume","resume-consolidated-billing-qualification.py")
b=billing.b; f=b.f; q=billing.q
s=load("consolidated_stage","stage-consolidated-release.py")
def require(ok,code):
    if not ok:raise RuntimeError(code)
def say(message):print(message,flush=True)
def blob(data):return hashlib.sha1(b"blob "+str(len(data)).encode()+b"\0"+data).hexdigest()
def save(path,obj):
    path.write_text(json.dumps(obj,indent=2));path.chmod(0o600)
def snapshot():
    return {n:q.inspect(n)["Id"] for n in q.run(*q.D,"ps","--format","{{.Names}}").decode().splitlines()}
def image_labels(c):return c["Config"].get("Labels") or {}
def auth_config(live_core,staged_core,staged_pricing):
    # Preserve the existing production issuer and signing authority. Do not
    # import DEV secrets, rotate JWT keys, or alter other payment settings.
    expected={k:live_core.get(k,d).strip() for k,d in AUTH_DEFAULTS.items()}
    require(all(expected.values()) and expected["JWT_ALG"]=="HS256","PRODUCTION_CORE_SIGNING_CONFIG_REVIEW")
    for k,d in AUTH_DEFAULTS.items():
        require(staged_core.get(k,d).strip()==expected[k],"STAGED_CORE_SESSION_COMPATIBILITY_FAILED:"+k)
    new=dict(staged_pricing)
    for k,v in expected.items():
        new[k]=v
    internal=(new.get("DF_PRICING_INTERNAL_BEARER") or new.get("SVC_TO_SVC_BEARER") or "").strip()
    require(internal and internal.removeprefix("Bearer ").strip()!=expected["JWT_SECRET"],"PRODUCTION_INTERNAL_AUTHORITY_REVIEW")
    return new

def collect_dev():
    require(socket.gethostname().split(".")[0]=="desifaces-dev","DEV_HOST_REQUIRED")
    q.D=["docker"]
    q.OUT=Path(tempfile.mkdtemp(prefix="desifaces-auth-promotion-evidence-",dir=HOME))
    r=q.jsonread(DEV_RECEIPT/"receipt.json")
    a=q.jsonread(DEV_RECEIPT/"dev-activation-receipt.json")
    require(r["backend_revision"]==a["backend_revision"]==DEV_REV and r["web_revision"]==a["web_revision"]==WEB_REV,"DEV_REVISION_DRIFT")
    require(r["isolated_auth_ledger"]=="PASS" and r["cleanup"] and r["live_container_identities_unchanged"] and a["dev_activation"]=="PASS","DEV_AUTH_CERTIFICATION_REQUIRED")
    require(r["candidate_images"]==a["images"]==IMAGES,"DEV_CERTIFIED_IMAGE_DRIFT")
    require(Path(a["qualification"])==DEV_RECEIPT/"receipt.json","DEV_RECEIPT_LINK_DRIFT")
    for role,im in IMAGES.items():
        n="df-web-dev" if role=="web" else "df-svc-"+role
        c=q.inspect(n);i=q.image(im)
        require(c["State"]["Running"] and c["Image"]==i["Id"]==im,"DEV_LIVE_CERTIFIED_IMAGE_DRIFT:"+role)
        require(image_labels(i).get("org.opencontainers.image.revision")== (WEB_REV if role=="web" else DEV_REV),"DEV_IMAGE_REVISION_DRIFT:"+role)
        require(not s.image_has_baked_credentials(i),"DEV_IMAGE_CONTAINS_CREDENTIAL_CONFIGURATION:"+role)
        if role in MODULES:
            result=json.loads(q.run(*q.D,"exec",n,"python","-c",s.PY_FILE_PROBE,json.dumps(list(MODULES[role]))).decode().splitlines()[-1])
            require({x:y["blob"] for x,y in result.items()}==MODULES[role],"DEV_RUNTIME_AUTH_SOURCE_DRIFT:"+role)
    piku=q.inspect("df-svc-assistant")
    require(piku["State"]["Running"] and piku["Image"]==s.LOCK["backend"]["assistant_observed_dev_image"],"DEV_PIKU_FROZEN_IMAGE_DRIFT")
    # Only code-image IDs/revisions and certification receipt hashes cross
    # environments. No environment values, user IDs, DB contents or tokens.
    print(json.dumps({"backend_revision":DEV_REV,"web_revision":WEB_REV,"images":IMAGES,
        "qualification_sha256":q.digest(DEV_RECEIPT/"receipt.json"),
        "activation_sha256":q.digest(DEV_RECEIPT/"dev-activation-receipt.json")},sort_keys=True))

def verified_shared(original,target,evidence,overlay):
    before=original/"effective-shared"
    source=s.SOURCE/"effective-shared"
    expected={p.relative_to(source).as_posix() for p in source.rglob("*") if p.is_file()}
    current=set()
    for p in before.rglob("*"):
        require(not p.is_symlink(),"SHARED_SYMLINK_REVIEW")
        if not p.is_file():continue
        rel=p.relative_to(before).as_posix();current.add(rel)
        digest=q.digest(p)
        base=evidence["file_hashes"].get("effective-shared/"+rel)
        change=overlay["candidate_sha256"].get(p.name)
        require(digest==base or (p.name in ("director_graph.py","experience_compiler.py","dev101_unified_translation.py","translation_rollout_policy.py") and digest==change),"SHARED_SOURCE_HASH_DRIFT:"+p.name)
        if rel not in expected:
            require(p.name=="translation_rollout_policy.py" and digest==change,"UNEXPECTED_SHARED_SOURCE:"+p.name)
    require(expected<=current,"MISSING_SHARED_SOURCE")
    shutil.copytree(before,target,symlinks=False)
    return {p.relative_to(target).as_posix():q.digest(p) for p in target.rglob("*") if p.is_file()}

def build_web(candidate,evidence,old_overlay):
    # Reconstruct from the original verified Git tree; regenerate and compare
    # the approved production-only cohort overlay. No edited local web tree.
    patch=s.load_patch()
    overlay=patch.generate(ORIGINAL/"baseline",candidate/"candidate")
    require(overlay==old_overlay,"PRODUCTION_COHORT_SOURCE_DRIFT")
    for test,args in (("test_translation_rollout_policy.py",[]),("test_cohort_overlay.py",[str(candidate/"candidate")]),
                      ("test_cohort_compiler.py",[str(candidate/"candidate")])):
        q.run(sys.executable,str(HERE/test),*args,timeout=90)
    ctx=candidate/"web-source";ctx.mkdir()
    for k in sorted(evidence["file_hashes"]):
        if not k.startswith("web/web/"):continue
        p=s.SOURCE/k
        require(not p.is_symlink(),"WEB_SOURCE_SYMLINK_REVIEW")
        s.verify_source_file(p,evidence)
        rel=p.relative_to(s.SOURCE/"web/web")
        if any(x==".env" or x.startswith(".env.") for x in rel.parts):continue
        to=ctx/rel;to.parent.mkdir(parents=True,exist_ok=True);shutil.copy2(p,to)
    (ctx/"components/MultiPersonDirector.tsx").write_bytes((candidate/"candidate/MultiPersonDirector.tsx").read_bytes())
    for path,(name,expected) in WEB_FILES.items():
        data=(HERE/"auth-web-source"/name).read_bytes()
        require(blob(data)==expected,"PINNED_WEB_AUTH_BLOB_DRIFT:"+name)
        p=ctx/path;p.parent.mkdir(parents=True,exist_ok=True);p.write_bytes(data)
    require(all(x in (ctx/"components/ProductShell.tsx").read_text() for x in q.LOCK["web"]["expected_navigation"]),"APPROVED_WEB_NAVIGATION_DRIFT")
    dockerfile=ctx/"Dockerfile"
    recipe=dockerfile.read_text()
    frozen=q.LOCK["web"]["observed_dev_image"]
    require(q.image(frozen)["Id"]==frozen,"FROZEN_WEB_DEPENDENCIES_MISSING")
    base="desifaces-consolidated-base:web-"+frozen.removeprefix("sha256:")[:16]
    q.run(*q.D,"tag",frozen,base)
    anchors=[
        ("FROM node:22-alpine AS deps\nWORKDIR /app\nCOPY package*.json ./\nRUN npm install","FROM "+base+" AS deps"),
        ("FROM node:22-alpine AS build\nWORKDIR /app","FROM "+base+" AS build\nWORKDIR /app\nRUN rm -rf /app/.next /app/public"),
        ("FROM node:22-alpine AS runtime\nWORKDIR /app","FROM "+base+" AS runtime\nWORKDIR /app\nRUN rm -rf /app/.next /app/public"),
    ]
    for old,new in anchors:
        require(recipe.count(old)==1,"WEB_RECIPE_ANCHOR_DRIFT")
        recipe=recipe.replace(old,new,1)
    dockerfile.write_text(recipe)
    tag="desifaces-production-auth:web-"+secrets.token_hex(5)
    with (q.OUT/"private-web-build.log").open("wb") as log:
        subprocess.run([*q.D,"build","--pull=false","--network=none",
            "--label","org.opencontainers.image.revision="+WEB_REV,
            "--label","desifaces.cohort.overlay.sha256="+overlay["candidate_sha256"]["MultiPersonDirector.tsx"],
            "--build-arg","NEXT_PUBLIC_DF_UNIFIED_TRANSLATION_ENGINE_ENABLED=true","-t",tag,str(ctx)],
            stdout=log,stderr=subprocess.STDOUT,timeout=1800,check=True)
    im=q.image(tag)["Id"]
    q.run(*q.D,"run","--rm","--pull=never","--network=none",
        "--mount","type=bind,source="+str(ctx)+",target=/auth-source,readonly",
        "--entrypoint","node",im,"/auth-source/tests/test-gateway-auth.mjs",
        "/auth-source/app/api/gateway/[service]/[...path]/route.ts",timeout=90)
    say("PRODUCTION_WEB_AUTH_AND_COHORT_BUILD=PASS")
    return im

def stage(dev,db):
    require(dev.get("backend_revision")==DEV_REV and dev.get("web_revision")==WEB_REV and dev.get("images")==IMAGES,"DEV_PROMOTION_EVIDENCE_DRIFT")
    require(re.fullmatch("[a-f0-9]{64}",dev.get("qualification_sha256","")) and re.fullmatch("[a-f0-9]{64}",dev.get("activation_sha256","")),"DEV_RECEIPT_HASH_MISSING")
    q.CANDIDATE=ORIGINAL
    old_man=q.jsonread(ORIGINAL/"inactive-release-manifest.json")
    final=q.jsonread(ORIGINAL/"final-container-set.json")
    prior=q.jsonread(ORIGINAL/"candidate-image-receipt.json")
    q.validate_candidate(old_man,final,prior,db)
    f.check_receipt(q.jsonread(ORIGINAL_QUAL/"qualification-receipt.json"),old_man,ORIGINAL)
    say("PRIOR_QUALIFIED_PRODUCTION_MANIFEST_PARITY=PASS")
    # Inspect only, never probe an invalid token against a live customer's account.
    live_core=q.env(q.inspect(q.PLAN["production_routes"]["core"]))
    cfgs={n:q.jsonread(ORIGINAL/r["env_file"]) for n,r in old_man["services"].items()}
    cfgs["df-svc-pricing"]=auth_config(live_core,cfgs["df-svc-core"],cfgs["df-svc-pricing"])
    say("PRODUCTION_JWT_AUTHORITY_AND_SESSION_PRESERVATION=PASS")
    for role,im in IMAGES.items():
        if role=="web":continue
        n="df-svc-"+role
        old=q.image(old_man["services"][n]["image"])
        new=q.image(im)
        require(new["Id"]==im and image_labels(new).get("org.opencontainers.image.revision")==DEV_REV,"CERTIFIED_DEV_IMAGE_NOT_LOADED:"+role)
        require(not s.image_has_baked_credentials(new),"DEV_IMAGE_CREDENTIAL_REVIEW:"+role)
        layers=old["RootFS"]["Layers"]
        require(new["RootFS"]["Layers"][:len(layers)]==layers,"CERTIFIED_DEV_BASE_IMAGE_DRIFT:"+role)
        for k in ("Env","Entrypoint","Cmd","Healthcheck","WorkingDir","User","ExposedPorts","Volumes"):
            require(old["Config"].get(k)==new["Config"].get(k),"AUTH_IMAGE_CONFIG_DRIFT:"+role+":"+k)
    candidate=Path(tempfile.mkdtemp(prefix="desifaces-consolidated-stage-auth-",dir=HOME))
    say("AUTH_UPDATED_PRODUCTION_CANDIDATE_DIRECTORY="+str(candidate))
    evidence=q.jsonread(s.SOURCE/"source-evidence.json")
    require(evidence["web"]["revision"]==q.LOCK["web"]["frozen_source"] and evidence["backend"]["revision"]==q.LOCK["backend"]["saved_workflow_source_base"],"ORIGINAL_SOURCE_PROVENANCE_DRIFT")
    sharedhash=verified_shared(ORIGINAL,candidate/"effective-shared",evidence,prior["source_overlay"])
    web=build_web(candidate,evidence,prior["source_overlay"])
    images={"df-svc-core":IMAGES["core"],"df-svc-pricing":IMAGES["pricing"],"df-web-dev":web}
    for n,r in old_man["services"].items():
        if n in images:r["image"]=images[n]
        for m in r.get("mounts",[]):
            p=Path(m.get("source","/"))
            if m["type"]=="bind" and p.is_relative_to(ORIGINAL/"effective-shared"):
                m["source"]=str(candidate/"effective-shared"/p.relative_to(ORIGINAL/"effective-shared"))
        k="df-web-prod" if n=="df-web-dev" else n
        final["targets"][k].update(image=r["image"],mounts=r["mounts"])
        save(candidate/r["env_file"],cfgs[n])
    q.CANDIDATE=candidate
    # Verify the actual imports, including mount resolution, against the Git
    # blobs of the DEV-certified source. All settings are synthetic.
    s.D=q.D;s.OUT=q.OUT
    for role,modules in MODULES.items():
        n="df-svc-"+role;r=old_man["services"][n]
        mounts=[{"source":src,"target":dst} for src,dst in q.candidate_shared_mounts(r)]
        p=json.loads(s.offline_probe(r["image"],mounts,cfgs[n],s.PY_FILE_PROBE,json.dumps(list(modules))).decode().splitlines()[-1])
        require({x:y["blob"] for x,y in p.items()}==modules,"PRODUCTION_AUTH_RUNTIME_GIT_SOURCE_DRIFT:"+role)
        if role=="pricing":
            require(b"JWT_DEPENDENCY=PASS" in s.offline_probe(r["image"],mounts,cfgs[n],"import jwt; assert jwt.__version__=='2.13.0'; print('JWT_DEPENDENCY=PASS')"),"PRICING_JWT_DEPENDENCY_DRIFT")
        say("PRODUCTION_AUTH_RUNTIME_GIT_SOURCE_PARITY=PASS:"+role)
    prior["new_images"].update(images)
    prior.update(auth_promotion=dev,production_web_auth_revision=WEB_REV,
                 effective_shared_sha256=sharedhash,integrated_acceptance_verified=False)
    save(candidate/"inactive-release-manifest.json",old_man)
    save(candidate/"final-container-set.json",final)
    save(candidate/"candidate-image-receipt.json",prior)
    q.validate_candidate(old_man,final,prior,db)
    return candidate,old_man,final

def qualification(dev_file,revision):
    require(__debug__ and socket.gethostname().split(".")[0]==q.LOCK["production"]["host"],"PRODUCTION_HOST_REQUIRED")
    require(re.fullmatch("[a-f0-9]{40}",revision),"PINNED_AUTOMATION_REQUIRED")
    os.umask(0o077)
    q.OUT=Path(tempfile.mkdtemp(prefix="desifaces-production-auth-qualification-",dir=HOME))
    say("PRODUCTION_AUTH_QUALIFICATION_DIRECTORY="+str(q.OUT))
    s.D=q.D;s.OUT=q.OUT
    q.PLAN=q.jsonread(q.STAGE/"candidate-manifest.json")
    db=q.verify_live();dbn=q.LOCK["production"]["database_container"]
    q.LIVE_SNAPSHOT=snapshot()
    q.LIVE_VOLUMES={m["Name"] for n in q.LIVE_SNAPSHOT for m in q.inspect(n).get("Mounts",[]) if m["Type"]=="volume"}
    require(int(re.search(r"MemAvailable:\s+(\d+)",Path("/proc/meminfo").read_text()).group(1))>=20*1024*1024
        and shutil.disk_usage("/").free>=15*1024**3 and os.getloadavg()[0]<=max(2,os.cpu_count()/2),"PRODUCTION_RESOURCE_HEADROOM_REQUIRED")
    out={"automation_git_revision":revision,"production_deployment":"NOT_STARTED","activation_authorized":False,
         "live_db_modified":False,"isolated_acceptance":"FAIL"}
    hashes={}
    base_blockers=set(q.BLOCKERS)
    try:
        candidate,man,final=stage(q.jsonread(dev_file),db)
        out["candidate_directory"]=str(candidate)
        filenames={"inactive-release-manifest.json","final-container-set.json","candidate-image-receipt.json"}|{v["env_file"] for v in man["services"].values()}
        hashes={k:q.digest(candidate/k) for k in filenames}
        out["candidate_manifest_sha256"]=hashes
        out["topology"]=b.topology(man,final)
        ingress=q.run("sudo","-n","cat","/etc/nginx/sites-enabled/desifaces-production-ingress.conf")
        (q.OUT/"existing-production-ingress.conf").write_bytes(ingress)
        require(hashlib.sha256(ingress).hexdigest()==out["topology"]["ingress_sha256"],"INGRESS_DRIFT")
        out["payment"]=b.payment(man)
        require(not out["payment"]["issues"],"PRODUCTION_PAYMENT_POLICY_REVIEW")
        out["mount_resolution"]=b.mount_resolution(man,out["payment"])
        require(not out["mount_resolution"]["unresolved"],"PRODUCTION_MOUNT_REVIEW")
        schema=q.run(*q.D,"exec",dbn,"sh","-ec",'pg_dump --schema-only --no-owner --no-privileges --lock-wait-timeout=5000 -U "$POSTGRES_USER" -d "$POSTGRES_DB"',timeout=120)
        require(b.normalize(schema)==b.normalize(q.BASE.with_name("production-schema.sql").read_bytes()),"PRODUCTION_SCHEMA_BASELINE_DRIFT")
        (q.OUT/"current-production-schema.sql").write_bytes(schema)
        out["backup"]=f.backup(dbn)
        say("FRESH_PRODUCTION_BACKUP=PASS")
        q.PREFIX="df-prod-auth-offline-"+secrets.token_hex(5)
        net=q.PREFIX+"-net"
        q.run(*q.D,"network","create","--internal","--label","desifaces.run="+q.PREFIX,net)
        q.NET=net
        ni=json.loads(q.run(*q.D,"network","inspect",net))[0]
        require(ni["Internal"] and not ni.get("Containers"),"ISOLATION_NETWORK_REQUIRED")
        pw=secrets.token_urlsafe(32)
        clone,out["migration"]=b.fresh_restore(db,Path(out["backup"]["path"]),schema,pw)
        q.RESULT["isolated_restore"]="PASS"
        redis=q.inspect(q.LOCK["production"]["redis_container"])
        q.create("redis",redis["Image"],["--cpus","0.2","--memory","256m","--network-alias","desifaces-redis"],["redis-server","--save","","--appendonly","no"])
        protected=billing.PROTECTED
        before=b.fingerprint(clone,protected)
        running=q.api_stack(man,final,pw)
        require(set(running)==set(q.PORTS)|{"web"} and all(q.RESULT.get(k+"_health")=="PASS" for k in running),"COMPLETE_API_STACK_REQUIRED")
        require(all(q.RESULT.get(k+"_openapi")=="PASS" for k in q.PORTS),"COMPLETE_OPENAPI_REQUIRED")
        b.compare_fingerprints(before,b.fingerprint(clone,protected),"BILLING_STARTUP_FINANCIAL_DRIFT")
        p=q.run(*q.D,"exec","-i",running["pricing"][0],"python","-",q.ACCOUNT,str(running["web"][1]),str(running["pricing"][1]),
            data=billing.BILLING_TEST.encode(),timeout=420,check=False)
        (q.OUT/"private-authenticated-billing.log").write_bytes(p.stdout+b"\n"+p.stderr)
        for line in p.stdout.decode(errors="replace").splitlines():
            if re.fullmatch(r"(AUTHENTICATED_[A-Z_]+|BILLING_(?:RUNNER_INITIALIZED|APPROVED_ACCOUNT_RESOLVED))=(PASS|FAIL)",line) or re.fullmatch(r"BILLING_HTTP_STATUS=[A-Z_]+:\d{3}",line):say(line)
        require(p.returncode==0 and b"AUTHENTICATED_BILLING_READONLY=PASS" in p.stdout,"PRODUCTION_ISOLATED_AUTH_BILLING_FAILED")
        b.compare_fingerprints(before,b.fingerprint(clone,protected),"BILLING_READONLY_FINANCIAL_DRIFT")
        q.RESULT["authenticated_billing"]="PASS"
        say("PRODUCTION_ISOLATED_BILLING_DATA_PRESERVATION=PASS")
        # Real installed pricing routes and engine; mutation of clone only.
        q.run_acceptance(running)
        mandatory=("isolated_restore","authenticated_billing","isolated_real_pricing_api","piku_readiness","face_country_catalog","music_catalog",
                   "WEB_APPROVED_NAVIGATION","WEB_AUDIO_COHORT","WEB_PRICING_BALANCE","WEB_PIKU_PRIVACY","WEB_PIKU_BALANCE")
        require(all(q.RESULT.get(x)=="PASS" for x in mandatory) and not (q.BLOCKERS-base_blockers),"FULL_ISOLATED_ACCEPTANCE_FAILED")
        out["isolated_acceptance"]="PASS"
        say("EXACT_UPDATED_PRODUCTION_CANDIDATE_ISOLATED_ACCEPTANCE=PASS")
    except Exception as exc:
        out["error"]=type(exc).__name__
        (q.OUT/"private-qualification-error.txt").write_text(traceback.format_exc())
        msg=str(exc)
        say("PRODUCTION_AUTH_QUALIFICATION_ERROR="+(msg if re.fullmatch("[A-Z][A-Z0-9_: .-]{0,200}",msg) else type(exc).__name__))
    finally:
        q.cleanup()
        out["cleanup"]="OFFLINE_CLEANUP_REVIEW" not in q.BLOCKERS
        out["results"]=q.RESULT
        out["live_container_identities_unchanged"]=snapshot()==q.LIVE_SNAPSHOT and q.verify_live()["Id"]==db["Id"]
        out["candidate_unchanged"]=bool(hashes) and all(q.digest(q.CANDIDATE/k)==v for k,v in hashes.items())
        try:
            if out["live_container_identities_unchanged"]:
                out["queue"]=q.cutover_evidence()
                out["lease_ages"]=f.lease_age(dbn)
                out["database_locks"]=f.jsql(q.D,dbn,"""SELECT row_to_json(q) FROM (
                  SELECT count(*) FILTER(WHERE state='idle in transaction') AS idle_in_transaction,
                  count(*) FILTER(WHERE wait_event_type='Lock') AS lock_waiters,
                  count(*) FILTER(WHERE xact_start<now()-interval '5 minutes') AS transactions_over_5min
                  FROM pg_stat_activity WHERE datname=current_database() AND pid<>pg_backend_pid()) q""")
                # Inspect worker process presence without exporting raw command lines.
                workers={}
                for name in q.LIVE_SNAPSHOT:
                    p=q.run(*q.D,"top",name,"-eo","args",check=False,timeout=15)
                    if p.returncode:workers[name]="review"
                    else:
                        count=sum(bool(re.search(rb"(?:app\.workers\.|studio_coach_refresh|reservation_expirer|marketing_scheduler|celery\b)",line)) for line in p.stdout.splitlines()[1:])
                        if count:workers[name]=count
                out["worker_process_inventory"]=workers
                say("PRODUCTION_QUEUE_STATUS="+json.dumps(out["queue"]["status_inventory"]))
                say("PRODUCTION_CURRENT_LEASE_AGES="+json.dumps(out["lease_ages"]))
                say("PRODUCTION_DATABASE_LOCKS="+json.dumps(out["database_locks"]))
                say("PRODUCTION_WORKER_PROCESS_INVENTORY="+json.dumps(workers))
        except Exception:
            q.BLOCKERS.add("CUTOVER_EVIDENCE_REVIEW")
            (q.OUT/"private-cutover-evidence-error.txt").write_text(traceback.format_exc())
        out["remaining_live_release_gates"]=sorted(q.BLOCKERS)
        if not out["cleanup"] or not out["candidate_unchanged"] or not out["live_container_identities_unchanged"] or "CUTOVER_EVIDENCE_REVIEW" in q.BLOCKERS:
            out["isolated_acceptance"]="FAIL"
        save(q.OUT/"production-auth-qualification-receipt.json",out)
        say("PRODUCTION_AUTH_QUALIFICATION_RECEIPT="+str(q.OUT/"production-auth-qualification-receipt.json"))
        say("LIVE_PRODUCTION_CONTAINERS_UNCHANGED="+("PASS" if out["live_container_identities_unchanged"] else "REVIEW"))
        say("PRODUCTION_AUTH_ISOLATED_GATE="+out["isolated_acceptance"])
        say("REMAINING_LIVE_RELEASE_GATES="+json.dumps(out["remaining_live_release_gates"]))
        say("LIVE_DATABASE_MODIFIED=NO")
        say("PRODUCTION_DEPLOYMENT=NOT_STARTED")
    return 0 if out["isolated_acceptance"]=="PASS" else 2

def self_test():
    import unittest
    class Checks(unittest.TestCase):
        def test_existing_core_authority_and_pricing_only(self):
            core={"JWT_SECRET":"production-only","JWT_AUDIENCE":"prod"}
            pricing={"JWT_SECRET":"staged-old","SVC_TO_SVC_BEARER":"service-only","DF_PAYMENT_GATEWAY_ENABLED":"false"}
            result=auth_config(core,dict(core),pricing)
            self.assertEqual(result["JWT_SECRET"],"production-only")
            self.assertEqual(result["JWT_AUDIENCE"],"prod")
            self.assertEqual(result["SVC_TO_SVC_BEARER"],"service-only")
            self.assertEqual(result["DF_PAYMENT_GATEWAY_ENABLED"],"false")
            self.assertEqual(pricing["JWT_SECRET"],"staged-old")
        def test_key_or_issuer_drift(self):
            for key in ("JWT_SECRET","JWT_ISSUER","JWT_AUDIENCE","JWT_ALG"):
                with self.assertRaises(RuntimeError):
                    auth_config({"JWT_SECRET":"prod"},{ "JWT_SECRET":"prod",key:"changed"},{"SVC_TO_SVC_BEARER":"internal"})
        def test_separate_internal_authority_required(self):
            with self.assertRaises(RuntimeError):
                auth_config({"JWT_SECRET":"prod"},{"JWT_SECRET":"prod"},{"SVC_TO_SVC_BEARER":"prod"})
        def test_web_git_blobs(self):
            for name,expected in WEB_FILES.values():
                self.assertEqual(blob((HERE/"auth-web-source"/name).read_bytes()),expected)
    return 0 if unittest.TextTestRunner(verbosity=2).run(unittest.defaultTestLoader.loadTestsFromTestCase(Checks)).wasSuccessful() else 1
if __name__=="__main__":
    os.umask(0o077)
    if sys.argv[1:]==["--self-test"]:sys.exit(self_test())
    if sys.argv[1:]==["--collect-dev"]:collect_dev()
    elif len(sys.argv)==3:sys.exit(qualification(Path(sys.argv[1]),sys.argv[2]))
    else:raise SystemExit("Usage: --collect-dev | --self-test | DEV_EVIDENCE_JSON AUTOMATION_REVISION")
