#!/usr/bin/env python3
"""Build isolated immutable pilot images; stage private PROD environment.
No live container replacement, production database changes, or provider generation.
"""
import hashlib, io, json, os, re, secrets, socket, subprocess, sys, tarfile, tempfile, time
from pathlib import Path
from urllib.parse import urlsplit
from uuid import UUID

ROOT=Path(__file__).resolve().parent
HOST=socket.gethostname().split(".")[0]
DEV=HOST=="desifaces-dev"
PROD=HOST=="desifaces-clean-os-20261110"
if not (DEV or PROD): raise SystemExit("UNRECOGNIZED_HOST")
os.umask(0o077)
D=["docker"] if DEV else ["sudo","-n","docker"]
HOME=Path.home()
STAGE=HOME/"desifaces-prod-app-staging-jih_z0hd"
RECON=STAGE/"reconciled-inactive-wgkuud31"
SOURCE=STAGE/"source-parity-9a7p17ry"
EFFECTIVE=STAGE/"effective-runtime-a_9f481i/effective-image-manifest.json"
BASE=HOME/"desifaces-prod-baseline-20261216T181928Z/desifaces-production.dump"
RESTORE=HOME/"desifaces-prod-rehearsal-20261216T211117Z-c4ee116070/restore-receipt.json"
DDL=HOME/"desifaces-prod-schema-rehearsal-qftwgemg/additive-offline-candidate.sql"
RECEIPT=DDL.with_name("migration-rehearsal-receipt.json")
SERVICES=("df-svc-audio","df-svc-translation-worker")
OUT=Path(tempfile.mkdtemp(prefix="desifaces-translation-pilot-stage-",dir=HOME))

def say(s): print(s,flush=True)
def run(*a,data=None,allow=False):
    p=subprocess.run(a,input=data,stdout=subprocess.PIPE,stderr=subprocess.PIPE,timeout=180)
    if p.returncode and not allow:
        log=OUT/("private-command-error-"+secrets.token_hex(4)+".log")
        log.write_bytes(p.stdout+b"\n"+p.stderr);log.chmod(0o600)
        raise RuntimeError("COMMAND_FAILED:"+a[0]+":"+str(p.returncode)+":private_log="+str(log))
    return p.stdout if not p.returncode else None
def inspect(n):return json.loads(run(*D,"inspect",n))[0]
def image_inspect(n):return json.loads(run(*D,"image","inspect",n))[0]
def env(n):return dict(x.split("=",1) for x in inspect(n)["Config"].get("Env",[]) if "=" in x)
def digest(b):return hashlib.sha256(b).hexdigest()
def filehash(p):
    h=hashlib.sha256()
    with p.open("rb") as f:
        for b in iter(lambda:f.read(1048576),b""):h.update(b)
    return h.hexdigest()
def write(p,v):
    p.write_text(json.dumps(v,indent=2));p.chmod(0o600)
def file_in(cid,rel):
    tar=run(*D,"cp",cid+":/app/app/"+rel,"-")
    with tarfile.open(fileobj=io.BytesIO(tar),mode="r:*") as tf:
        files=[x for x in tf.getmembers() if x.isfile()]
        if len(files)!=1:raise RuntimeError("UNEXPECTED_SOURCE_FILE:"+rel)
        return tf.extractfile(files[0]).read()
def cleanup(*args):
    subprocess.run([*D,*args],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
def psql(container,sql,*opts):
    return run(*D,"exec","-i",container,"psql","-X","-qAt","-v","ON_ERROR_STOP=1","-U","desifaces_admin","-d","desifaces",*opts,data=sql.encode()).decode().strip()
def inventory():
    return {n:inspect(n)["Id"] for n in run(*D,"ps","--format","{{.Names}}").decode().splitlines()}

# Test exact image modules while all network connectivity is disabled.
SMOKE=r"""
import json, os, sys
from uuid import UUID
from fastapi import HTTPException
from app.api import build_router
from app.services.unified_translation_policy import unified_engine_enabled
from app.api.routes.dev101_unified_translation import _check_feature_and_identity
from app.services.unified_translation_processor import process_translation_batch
from app.workers.unified_translation_worker import discover_pending_batches
owner='12345678-1234-1234-1234-123456789abc'
other='12345678-1234-1234-1234-123456789abd'
def paths():
    return {r.path for r in build_router().routes}
def reject(claims,code):
    try:_check_feature_and_identity(claims)
    except HTTPException as e:assert e.status_code==code
    else:raise AssertionError('unexpected authorization')
assert unified_engine_enabled()
assert _check_feature_and_identity({'sub':owner})==UUID(owner)
reject({'sub':other},403)
reject({'sub':owner,'is_service':True},403)
assert any(p.startswith('/api/audio/dev101/translation-batches') for p in paths())
assert 'app.api.routes.dev101_translation_preview' not in sys.modules
os.environ['DF_PROD_UNIFIED_TRANSLATION_PILOT_ENABLED']='false'
assert not unified_engine_enabled()
assert not any(p.startswith('/api/audio/dev101/translation-batches') for p in paths())
reject({'sub':owner},404)
print('REAL_IMAGE_IMPORT_AND_ROUTER_AUTHORIZATION=PASS')
"""
SYNTHETIC={
    "DF_RUNTIME_ENV":"production","DF_UNIFIED_TRANSLATION_ENGINE_ENABLED":"true",
    "DF_PROD_UNIFIED_TRANSLATION_PILOT_ENABLED":"true",
    "DF_PROD_UNIFIED_TRANSLATION_USER_IDS":"12345678-1234-1234-1234-123456789abc",
    "DF_DEV_PROVIDER_TRANSLATION_ENABLED":"false","DATABASE_URL":"postgresql://unused:unused@127.0.0.1:5432/unused",
    "JWT_SECRET":"isolated-test-not-a-production-secret","JWT_HMAC_SECRET":"isolated-test-not-a-production-secret",
    "PYTHONDONTWRITEBYTECODE":"1",
}
def stage_images(bases,shared):
    expected=json.loads((ROOT/"baseline-sha256.json").read_text())
    files={p:(ROOT/p).read_bytes() for p in expected}
    policy="services/unified_translation_policy.py"
    files[policy]=(ROOT/policy).read_bytes()
    result={}
    for n in SERVICES:
        base=bases[n];old=image_inspect(base)
        name="df-offline-translation-patch-"+secrets.token_hex(6)
        cid=run(*D,"create","--network","none","--name",name,
                "--label","desifaces.purpose=offline-translation-pilot",base).decode().strip()
        check=None
        try:
            c=inspect(cid)
            assert not c["State"]["Running"] and c["HostConfig"]["NetworkMode"]=="none" and not c["HostConfig"].get("PortBindings")
            for rel,sha in expected.items():
                if digest(file_in(cid,rel))!=sha:raise RuntimeError("IMMUTABLE_BASELINE_MISMATCH:"+n+":"+rel)
                if any(("/app/app/"+rel).startswith(m["Destination"].rstrip("/")+"/") for m in c.get("Mounts",[])):
                    raise RuntimeError("SOURCE_SHADOWED_BY_VOLUME")
            payload=io.BytesIO()
            with tarfile.open(fileobj=payload,mode="w") as tf:
                for rel,b in files.items():
                    p=tarfile.TarInfo("app/app/"+rel);p.size=len(b);p.mode=0o644
                    tf.addfile(p,io.BytesIO(b))
            run(*D,"cp","-a","-",cid+":/",data=payload.getvalue())
            for rel,b in files.items():
                assert digest(file_in(cid,rel))==digest(b)
            tag="desifaces-translation-pilot:"+n.removeprefix("df-")+"-"+digest(b"".join(files.values()))[:12]
            im=run(*D,"commit",cid,tag).decode().strip()
            cfg=image_inspect(im)["Config"]
            for k in ("Env","Entrypoint","Cmd","Healthcheck","WorkingDir","User","ExposedPorts","Volumes"):
                if cfg.get(k)!=old["Config"].get(k):raise RuntimeError("IMAGE_RUNTIME_CONFIG_CHANGED:"+k)
            check=run(*D,"create","--network","none",im).decode().strip()
            for rel,b in files.items():assert digest(file_in(check,rel))==digest(b)
            args=[*D,"run","--rm","--pull=never","--network","none","--read-only","--tmpfs","/tmp",
                  "--mount","type=bind,source="+str(shared)+",target=/app/services/shared,readonly",
                  "--entrypoint","python"]
            for k,v in SYNTHETIC.items():args.extend(["-e",k+"="+v])
            out=run(*args,im,"-c",SMOKE)
            if b"REAL_IMAGE_IMPORT_AND_ROUTER_AUTHORIZATION=PASS" not in out:raise RuntimeError("IMAGE_SMOKE_FAILED")
            result[n]=im
            say("PILOT_IMAGE_STAGED="+json.dumps({"service":n,"base":base,"candidate":im,"real_import_and_auth":"PASS"}))
        finally:
            if check:cleanup("rm","-v",check)
            cleanup("rm","-v",cid)
    return result

def safe_db(s):
    try:
        u=urlsplit(s);return u.scheme in ("postgresql","postgres","postgresql+asyncpg") and u.hostname=="desifaces-db" and u.username=="desifaces_admin" and u.path=="/desifaces"
    except Exception:return False

def prepare_prod_config(plan, images, account):
    if not re.fullmatch(r"[^@\s]{1,128}@[^@\s]{1,128}",account):raise RuntimeError("PILOT_ACCOUNT_REQUIRED")
    sql="BEGIN READ ONLY; SET LOCAL statement_timeout='5s'; SELECT id::text FROM core.users WHERE lower(email)=lower(:'email'); ROLLBACK;"
    owners=psql("df-pg-recovery-stage",sql,"-v","email="+account).splitlines()
    if len(owners)!=1:raise RuntimeError("PILOT_ACCOUNT_NOT_UNIQUE")
    ident=str(UUID(owners[0]))
    say("PRODUCTION_PILOT_ACCOUNT_RESOLVED=PASS")
    routes=plan["production_routes"]
    all_env={n:env(n) for n in set(routes.values())}
    # Production provider credentials are sourced from the same existing
    # production services; require one consistent value for each key.
    provider_keys=("OPENAI_API_KEY","SARVAM_API_KEY","AZURE_TRANSLATOR_KEY","AZURE_TRANSLATOR_REGION","GOOGLE_CLOUD_TRANSLATION_API_KEY")
    provider={}
    for k in provider_keys:
        vals={e[k] for e in all_env.values() if e.get(k,"").strip()}
        if len(vals)!=1:raise RuntimeError("PRODUCTION_PROVIDER_CONFIGURATION_AMBIGUOUS:"+k)
        provider[k]=next(iter(vals))
    # This fallback is the existing Compose contract, and must match Core.
    bearer={e["SVC_TO_SVC_BEARER"] for e in all_env.values() if e.get("SVC_TO_SVC_BEARER")}
    if len(bearer)!=1 or not all_env[routes["core"]].get("SVC_TO_SVC_BEARER"):raise RuntimeError("PRODUCTION_INTERNAL_BEARER_AMBIGUOUS")
    notification=next(iter(bearer))
    recon=json.loads((RECON/"reconciled-manifest.json").read_text())
    source=json.loads((SOURCE/"source-evidence.json").read_text())
    previous=json.loads(EFFECTIVE.read_text())["images"]
    previous.update(images)
    final={}
    # Read-only storage capability check against the existing Face credential.
    face=routes["face"];storage=all_env[face].get("AZURE_STORAGE_CONNECTION_STRING","")
    if not re.search(r"(?:^|;)AccountName=desifacesstore(?:;|$)",storage,re.I):
        raise RuntimeError("UNEXPECTED_PRODUCTION_STORAGE_ACCOUNT")
    probe=r"""import os
from azure.storage.blob import BlobServiceClient
c=BlobServiceClient.from_connection_string(os.environ['AZURE_STORAGE_CONNECTION_STRING'], connection_timeout=5, read_timeout=8, retry_total=0)
for n in ('audio-output','audio-input-v3','video-output'):
    c.get_container_client(n).get_container_properties(timeout=8)
print('EXISTING_PRODUCTION_STORAGE_READ=PASS')
"""
    tested=run(*D,"exec",face,"python","-c",probe,allow=True)
    storage_ok=bool(tested and b"EXISTING_PRODUCTION_STORAGE_READ=PASS" in tested)
    say("EXISTING_PRODUCTION_STORAGE_READ="+("PASS" if storage_ok else "REVIEW_REQUIRED"))
    for n,record in sorted(recon["services"].items()):
        if record.get("environment_file"):
            e=json.loads((RECON/record["environment_file"]).read_text())
            remaining=set(record["remaining_keys"])
        elif n=="df-svc-translation-worker":
            e=json.loads((RECON/recon["services"]["df-svc-audio"]["environment_file"]).read_text())
            remaining=set(recon["services"]["df-svc-audio"]["remaining_keys"])
        elif n=="df-svc-studio-coach-refresh-worker":
            e=json.loads((RECON/recon["services"]["df-svc-dashboard"]["environment_file"]).read_text())
            remaining={"DF_STUDIO_COACH_REFRESH_CONTEXTS_JSON"}
        else:
            raise RuntimeError("UNMAPPED_WORKER:"+n)
        # Remove explicit DEV trial cohort state. Production uses its own identity.
        for k in list(e):
            if k.startswith("DF_DEV_"):e.pop(k)
        if n!="df-web-dev":
            e["DF_RUNTIME_ENV"]="production";remaining.discard("DF_RUNTIME_ENV")
        # Keep the existing production internal authorization, do not invent secrets.
        if "DF_NOTIFICATIONS_BEARER" in remaining:
            e["DF_NOTIFICATIONS_BEARER"]=notification;remaining.discard("DF_NOTIFICATIONS_BEARER")
        if n in ("df-svc-audio","df-svc-audio-worker","df-svc-translation-worker","df-svc-director","df-svc-director-worker"):
            for k,v in provider.items():
                if not e.get(k):e[k]=v
                remaining.discard(k)
        if storage_ok and n in ("df-svc-audio","df-svc-audio-worker","df-svc-translation-worker"):
            if not e.get("AZURE_STORAGE_CONNECTION_STRING"):e["AZURE_STORAGE_CONNECTION_STRING"]=storage
            remaining.discard("AZURE_STORAGE_CONNECTION_STRING")
        if storage_ok and n.startswith("df-svc-fusion"):
            if not e.get("AZURE_VIDEO_OUTPUT_CONTAINER"):e["AZURE_VIDEO_OUTPUT_CONTAINER"]="video-output"
            remaining.discard("AZURE_VIDEO_OUTPUT_CONTAINER")
        if n in SERVICES:
            e["DF_UNIFIED_TRANSLATION_ENGINE_ENABLED"]="true"
            e["DF_PROD_UNIFIED_TRANSLATION_PILOT_ENABLED"]="true"
            e["DF_PROD_UNIFIED_TRANSLATION_USER_IDS"]=ident
            e["DF_DEV_PROVIDER_TRANSLATION_ENABLED"]="false"
        # Public web is intentionally NOT activated with restricted pilot flags.
        if n!="df-web-dev" and e.get("DATABASE_URL") and not safe_db(e["DATABASE_URL"]):
            remaining.add("DATABASE_URL_IDENTITY")
        if n!="df-web-dev" and e.get("DF_DATABASE_URL") and not safe_db(e["DF_DATABASE_URL"]):
            remaining.add("DF_DATABASE_URL_IDENTITY")
        if n=="df-svc-pricing":remaining.add("GOOGLE_PLAY_PRODUCTION_CREDENTIAL_REVIEW")
        cmd=source["runtime"][n]["command"]
        if any(v.get("review") for v in cmd.values()):remaining.add("COMMAND_REVIEW")
        fn=n+".env.json";write(OUT/fn,e)
        final[n]={"image":previous[n],"env_file":fn,"remaining":sorted(remaining),"command":cmd,"mounts":source["runtime"][n]["mounts"]}
        say("INACTIVE_CONFIG_STAGED="+json.dumps({"service":n,"unresolved":sorted(remaining)}))
    write(OUT/"inactive-release-manifest.json",{"services":final,"activation_authorized":False,"production_database_container":plan["production_db_container_id"],"pilot_only":True})
    say("PRODUCTION_CONFIG_STAGED=PASS")
    say("PRODUCTION_CONFIG_UNRESOLVED_SERVICES="+str(sum(bool(x["remaining"]) for x in final.values())))
    return final

# The current production DB is NOT used by the test container. Restore only
# the previously verified backup into a disposable internal-only network.
ROUTE_TEST=r"""
import asyncio,os,asyncpg
from app.services.dev_provider_translation import resolve_approved_translation_route,DevTranslationRejected
from app.workers.unified_translation_worker import discover_pending_batches
async def main():
    pool=await asyncpg.create_pool(os.environ['DATABASE_URL'],min_size=1,max_size=2,
        server_settings={'default_transaction_read_only':'on','statement_timeout':'5000'})
    try:
        for source,target in [('en-US','hi-IN')]:
            route=await resolve_approved_translation_route(pool,source_locale=source,target_locale=target)
            assert route.get('provider_code') and route.get('model_code')
            print('PRODUCTION_RESTORED_APPROVED_DIRECTION='+source+'->'+target+':PASS')
        assert await discover_pending_batches(pool)==[]
        print('PRODUCTION_RESTORED_PILOT_WORKER_SQL=PASS')
    finally:await pool.close()
asyncio.run(main())
"""
def offline_db_test(live,im,shared):
    receipt=json.loads(RESTORE.read_text());schema_receipt=json.loads(RECEIPT.read_text())
    if receipt["archive_sha256"]!=filehash(BASE) or not receipt["schema_text_match"]:raise RuntimeError("BACKUP_IDENTITY_MISMATCH")
    if not all(schema_receipt.get(k) for k in ("existing_rows_preserved","existing_schema_preserved","new_objects_equivalent")):raise RuntimeError("SCHEMA_REHEARSAL_REQUIRED")
    suffix=secrets.token_hex(6);net="df-offline-translation-"+suffix;db="df-offline-translation-db-"+suffix
    pw=secrets.token_urlsafe(32)
    dbfile=OUT/"offline-db.env";dbfile.write_text("POSTGRES_USER=desifaces_admin\nPOSTGRES_DB=desifaces\nPOSTGRES_PASSWORD="+pw+"\n")
    dbfile.chmod(0o600)
    run(*D,"network","create","--internal","--label","desifaces.purpose=offline-translation-pilot",net)
    cid=None
    try:
        ni=json.loads(run(*D,"network","inspect",net))[0]
        assert ni["Internal"] and not ni.get("Containers")
        cid=run(*D,"run","-d","--pull=never","--network",net,"--network-alias","offline-db","--name",db,
                "--cpus","1","--memory","1g","--pids-limit","128","--env-file",str(dbfile),
                "--label","desifaces.purpose=offline-translation-pilot",live["Image"]).decode().strip()
        cfg=inspect(cid)
        assert set(cfg["NetworkSettings"]["Networks"])=={net} and not cfg["HostConfig"].get("PortBindings")
        assert cfg.get("Mounts") and all(m["Type"]=="volume" and m.get("Name")!="desifaces-recovery-pg16-stage" for m in cfg.get("Mounts",[]))
        for _ in range(90):
            if run(*D,"exec",cid,"pg_isready","-h","127.0.0.1","-U","desifaces_admin","-d","desifaces",allow=True) is not None:break
            time.sleep(2)
        else:raise RuntimeError("OFFLINE_DATABASE_START_FAILED")
        with BASE.open("rb") as f, (OUT/"offline-restore.log").open("wb") as log:
            subprocess.run([*D,"exec","-i",cid,"pg_restore","--exit-on-error","--single-transaction",
                "--no-owner","--no-privileges","-U","desifaces_admin","-d","desifaces"],stdin=f,stdout=log,stderr=subprocess.STDOUT,check=True,timeout=900)
        say("OFFLINE_PRODUCTION_BACKUP_RESTORE=PASS")
        run(*D,"exec","-i",cid,"psql","-X","-q","-v","ON_ERROR_STOP=1","-U","desifaces_admin","-d","desifaces",data=DDL.read_bytes())
        say("OFFLINE_ADDITIVE_SCHEMA=PASS")
        envfile=OUT/"offline-route-test.env"
        e=dict(SYNTHETIC,DATABASE_URL="postgresql://desifaces_admin:"+pw+"@offline-db:5432/desifaces")
        envfile.write_text("".join(k+"="+v+"\n" for k,v in e.items()));envfile.chmod(0o600)
        try:
            args=[*D,"run","--rm","--pull=never","--network",net,"--read-only","--tmpfs","/tmp",
                  "--mount","type=bind,source="+str(shared)+",target=/app/services/shared,readonly",
                  "--env-file",str(envfile),"--entrypoint","python",im,"-c",ROUTE_TEST]
            result=run(*args)
            for line in result.decode().splitlines():
                if line.startswith("PRODUCTION_RESTORED_"):say(line)
            if b"PRODUCTION_RESTORED_PILOT_WORKER_SQL=PASS" not in result:raise RuntimeError("OFFLINE_ROUTE_TEST_FAILED")
        finally:envfile.unlink(missing_ok=True)
    finally:
        if cid:cleanup("rm","-f","-v",cid)
        cleanup("network","rm",net)
        dbfile.unlink(missing_ok=True)
        say("OFFLINE_RESTORE_CLEANUP=COMPLETE")

def main():
    original=inventory()
    say("STAGING_DIRECTORY="+str(OUT))
    subprocess.run([sys.executable,str(ROOT/"test_policy.py")],check=True)
    if DEV:
        bases={n:inspect(n)["Image"] for n in SERVICES}
        shared=HOME/"workspace/desifaces-runtime/services/shared"
        images=stage_images(bases,shared)
        write(OUT/"pilot-images.json",images)
        say("DEV_ISOLATED_IMAGE_CERTIFICATION=PASS")
    else:
        plan=json.loads((STAGE/"candidate-manifest.json").read_text())
        for n,cid in plan["production_container_ids"].items():
            if original.get(n)!=cid:raise RuntimeError("PRODUCTION_CONTAINER_DRIFT:"+n)
        live=inspect("df-pg-recovery-stage")
        if live["Id"]!=plan["production_db_container_id"] or not any(m.get("Name")=="desifaces-recovery-pg16-stage" for m in live.get("Mounts",[])):raise RuntimeError("LIVE_DATABASE_IDENTITY_MISMATCH")
        bases=json.loads(EFFECTIVE.read_text())["images"]
        shared=SOURCE/"effective-shared"
        images=stage_images(bases,shared)
        write(OUT/"pilot-images.json",images)
        final=prepare_prod_config(plan,images,sys.argv[1] if len(sys.argv)==2 else "")
        offline_db_test(live,images["df-svc-translation-worker"],shared)
        say("PRODUCTION_PILOT_OFFLINE_REHEARSAL=PASS")
    if original!=inventory():raise RuntimeError("LIVE_RUNNING_CONTAINER_SET_CHANGED")
    say("LIVE_CONTAINERS_UNCHANGED=PASS")
    say("LIVE_DATABASE_MODIFIED=NO")
    say("PRODUCTION_DEPLOYMENT=NOT_STARTED")
    say("PROVIDER_GENERATION=NO")

if __name__=="__main__":
    main()
