#!/usr/bin/env python3
"""Application-release staging only. No SQL, container start/stop, or live env edits.
DEV exports image IDs, key names, and explicitly allowed non-secret flags.
PROD generates private, inactive configuration candidates using PROD values only.
"""
import hashlib
import json
import os
from pathlib import Path
import re
import socket
import subprocess
import sys
import tempfile
from urllib.parse import urlsplit

DEV_HOST="desifaces-dev"
PROD_HOST="desifaces-clean-os-20261110"
DEV_RECEIPT=Path.home()/"desifaces-saved-workflow-release-20261216T205054Z-1985bd/receipt.json"
PROD_RECEIPT=Path.home()/"desifaces-prod-schema-rehearsal-qftwgemg/migration-rehearsal-receipt.json"
# Only scalar, explicitly named release settings can cross from DEV.
FLAGS=set("""
NEXT_PUBLIC_DF_UNIFIED_TRANSLATION_ENGINE_ENABLED DF_UNIFIED_TRANSLATION_ENGINE_ENABLED
DF_V3_CANONICAL_ADAPTER_SHADOW_ENABLED DF_V3_SCENE_COORDINATOR_ENABLED
DF_V3_FUSION_BACKGROUND_COORDINATOR_ENABLED DF_V3_SCENE_COORDINATOR_POLL_SECONDS
DF_V3_SCENE_COORDINATOR_BATCH_SIZE DF_V3_SCENE_COORDINATOR_STATUS_CONCURRENCY
DF_PRICING_ENABLED DF_PRICING_REQUIRED DF_DIRECTOR_REVIEW_REQUIRED
DF_ENABLE_PERFORMER_VIDEOS DF_REQUIRE_PERFORMER_VIDEOS DF_FUSION_STUDIO_ENABLED
WORKER_ENABLED STITCH_WORKER_ENABLED DASHBOARD_WORKER_ENABLED
DF_FUSION_WORKER_CONCURRENCY DEFAULT_RESERVATION_TTL_S MAX_RESERVATION_TTL_S
""".split())
FLAG_VALUE=re.compile(r"(?:true|false|yes|no|on|off|[0-9]{1,8})",re.I)
COMMON=set("""
DATABASE_URL DF_DATABASE_URL REDIS_URL JWT_SECRET JWT_HMAC_SECRET JWT_ALG
JWT_AUDIENCE JWT_ISSUER REFRESH_TOKEN_HMAC_SECRET REFRESH_TOKEN_SECRET
DF_CORE_URL DF_PRICING_INTERNAL_URL DF_PRICING_URL DF_PRICING_INTERNAL_BEARER
DF_PRICING_BEARER_TOKEN SVC_TO_SVC_BEARER DF_NOTIFICATIONS_URL
DF_NOTIFICATIONS_BEARER DF_RUNTIME_ENV PYTHONPATH PORT
""".split())
PREFIXES={
 "core":("DF_AUTH_","AUTH_","DF_EMAIL_","DF_SMTP_","DF_NOTIFICATION_","DF_SUPPORT_","DF_PLAN_"),
 "pricing":("DF_PRICING_","DF_SUBSCRIPTION_","DF_PLAN_","STRIPE_","DF_PAYMENT_","GOOGLE_PLAY_","DF_GOOGLE_PLAY_","DF_APPLE_IAP_"),
 "audio":("AUDIO_","TTS_","AZURE_SPEECH_","AZURE_AUDIO_","AZURE_TRANSLATOR_","SARVAM_","ELEVENLABS_","DF_UNIFIED_TRANSLATION_","GOOGLE_CLOUD_TRANSLATION_","OPENAI_"),
 "director":("DF_DIRECTOR_","DF_UNIFIED_TRANSLATION_","DF_V3_","LANGGRAPH_","OPENAI_","AZURE_OPENAI_","SARVAM_"),
 "face":("FACE_","DF_IMAGE_","DF_TRAIN_","OPENAI_IMAGE_","AZURE_CONTENT_MODERATOR_"),
 "fusion":("FUSION_","DF_FUSION_","DF_OMNIHUMAN_","FAL_","HEYGEN_","HEDRA_","KLING_","SYNC_","DF_VEED_"),
 "fusion-extension":("LONGFORM_","DF_FUSION_","DF_V3_","FUSION_","FAL_","KLING_","LUMA_","DF_OMNIHUMAN_","DF_VEED_"),
 "dashboard":("DASHBOARD_","DF_STUDIO_COACH_"),
 "commerce":("COMMERCE_","DF_SAREE_","FAL_","DF_IMAGE_"),
 "music":("MUSIC_","DF_FAL_SONAUTO_","FAL_SONAUTO_"),
 "marketing":("MARKETING_","SVC_","ENABLE_PUBLISH_","PEXELS_","DF_NOTIFICATION_"),
 "translation":("DF_UNIFIED_TRANSLATION_","AZURE_TRANSLATOR_","AZURE_OPENAI_","OPENAI_","SARVAM_","GOOGLE_CLOUD_TRANSLATION_"),
 "web":("NEXT_PUBLIC_","COOKIE_","NODE_OPTIONS","NEXT_TELEMETRY_DISABLED","NOTIFICATION_BASE_URL"),
}
MEDIA_SHARED=("AZURE_STORAGE_","AZURE_VIDEO_","AZURE_FINAL_VIDEO_","AZURE_AUDIO_","AZURE_FACE_")
def run(*a):
    p=subprocess.run(a,stdout=subprocess.PIPE,stderr=subprocess.PIPE)
    if p.returncode:
        raise RuntimeError(f"COMMAND_FAILED:{a[0]}:{p.returncode}")
    return p.stdout
def inspect(d,n):
    return json.loads(run(*d,"inspect",n))[0]
def env(c):
    return dict(x.split("=",1) for x in c["Config"].get("Env") or [] if "=" in x)
def ids(d):
    return run(*d,"ps","--format","{{.Names}}").decode().splitlines()
def role(n, services):
    if n=="df-web-dev": return "web"
    x=n.removeprefix("df-svc-")
    if x=="translation-worker":return "translation"
    for k in sorted(PREFIXES,key=len,reverse=True):
        if x==k or x.startswith(k+"-"):return k
    # Some worker names use non-API prefixes: resolve shared image lineage.
    parents=[p.removeprefix("df-svc-") for p,c in services.items()
             if p.startswith("df-svc-") and p.removeprefix("df-svc-") in PREFIXES
             and c["image"]==services[n]["image"]]
    return parents[0] if len(parents)==1 else None
def write_json(path,obj):
    path.write_text(json.dumps(obj,indent=2));path.chmod(0o600)
def dev():
    if socket.gethostname().split(".")[0]!=DEV_HOST:raise RuntimeError("DEV_REQUIRED")
    d=["docker"]; r=json.loads(DEV_RECEIPT.read_text())
    services={}
    for n in sorted(ids(d)):
        if not (n=="df-web-dev" or n.startswith("df-svc-")):continue
        c=inspect(d,n); e=env(c); im=json.loads(run(*d,"image","inspect",c["Image"]))[0]
        if c["State"].get("Health",{}).get("Status")=="unhealthy":
            raise RuntimeError("DEV_UNHEALTHY:"+n)
        flags={k:v for k,v in e.items() if k in FLAGS and FLAG_VALUE.fullmatch(v)}
        # Preserve only mount metadata and known non-secret worker module names.
        cmd=" ".join(c["Config"].get("Cmd") or [])
        module=re.search(r"\bpython(?:3)?\s+-m\s+([A-Za-z_][A-Za-z0-9_.]*)",cmd)
        services[n]={"container_id":c["Id"],"image":c["Image"],"image_size":im["Size"],
            "revision":(im["Config"].get("Labels") or {}).get("org.opencontainers.image.revision"),
            "env_keys":sorted(e),"flags":flags,
            "ports":sorted((c["Config"].get("ExposedPorts") or {}).keys()),
            "worker_module":module.group(1) if module else None,
            "mounts":[{"type":m["Type"],"target":m["Destination"],"source":m.get("Source"),
                       "rw":m.get("RW",False)} for m in c.get("Mounts",[])],
            "command_sha256":hashlib.sha256(json.dumps(
                [c["Config"].get("Entrypoint"),c["Config"].get("Cmd")],sort_keys=True).encode()).hexdigest()}
    if not services or any(services.get(n,{}).get("image")!=im for n,im in r["images"].items()):
        raise RuntimeError("DEV_CERTIFIED_IMAGE_DRIFT")
    if r["backend_commit"]!="f0e0cf937bf059be7121cd922993d063897227ce" or r["web_commit"]!="ecef480a40e56fd0975d901803ceefe20af14e30":
        raise RuntimeError("DEV_RELEASE_RECEIPT_MISMATCH")
    print(json.dumps({"backend_commit":r["backend_commit"],"web_commit":r["web_commit"],"services":services}))
def prod(manifest):
    if socket.gethostname().split(".")[0]!=PROD_HOST:raise RuntimeError("PRODUCTION_REQUIRED")
    d=["sudo","-n","docker"]
    receipt=json.loads(PROD_RECEIPT.read_text())
    if not (receipt["existing_rows_preserved"] and receipt["existing_schema_preserved"] and receipt["new_objects_equivalent"]
        and not receipt["live_database_modified"]):raise RuntimeError("MIGRATION_REHEARSAL_REQUIRED")
    live=inspect(d,"df-pg-recovery-stage")
    if not live["State"]["Running"] or not any(m.get("Name")=="desifaces-recovery-pg16-stage" and m["Destination"]=="/var/lib/postgresql/data" for m in live["Mounts"]):
        raise RuntimeError("PRODUCTION_DATABASE_IDENTITY_MISMATCH")
    services=json.loads(Path(manifest).read_text())["services"]
    existing={n:inspect(d,n) for n in ids(d)}
    web=existing["df-web-prod"]
    routes={}
    for k,v in env(web).items():
        if not k.endswith("_BASE_URL"):continue
        try:
            u=urlsplit(v)
            if u.hostname in existing:
                routes[k.removesuffix("_BASE_URL").lower().replace("_","-")]=u.hostname
        except ValueError:pass
    if not {"core","audio","face","fusion","fusion-extension","director","pricing","dashboard"}.issubset(routes):
        raise RuntimeError("CURRENT_PRODUCTION_WEB_UPSTREAM_DRIFT")
    # Non-routed services are explicit production candidates, never inferred
    # to be public-facing. Existing production-only assistant remains untouched.
    for k in ("music","marketing"):
        n=f"df-{k}-rebuild-test"
        if n in existing:routes[k]=n
    routes["web"]="df-web-prod"
    production_envs={n:env(existing[n]) for n in sorted(set(routes.values()))}
    out=Path(tempfile.mkdtemp(prefix="desifaces-prod-app-staging-",dir=Path.home()))
    plan={}
    for n,s in sorted(services.items()):
        fam=role(n,services)
        parent=fam
        if fam=="translation":
            parents=[p.removeprefix("df-svc-") for p,v in services.items()
                     if p.removeprefix("df-svc-") in routes and v["image"]==s["image"]]
            parent=parents[0] if len(parents)==1 else None
        target=routes.get(parent)
        if not target:
            plan[n]={"status":"REVIEW_NO_PRODUCTION_BASE","image":s["image"],"role":fam}
            print("CONFIG_CANDIDATE="+json.dumps({"dev":n,"status":"REVIEW_NO_PRODUCTION_BASE"}))
            continue
        base=env(existing[target]); merged=dict(base)
        relevant=lambda k:k in COMMON or k in FLAGS or k.startswith(PREFIXES.get(fam,())) or (fam in ("face","audio","fusion","fusion-extension","music","commerce","marketing") and k.startswith(MEDIA_SHARED))
        missing=[]; conflict=[]; added=[]
        # Existing PROD values always take priority, including credentials.
        # Only relevant absent keys can be sourced from consistent, existing
        # production runtime values; there is no DEV-secret fallback.
        for k in sorted(set(s["env_keys"])):
            if not relevant(k) or k in merged or k.startswith("DF_DEV_"):continue
            # Never source another service's port/PYTHONPATH or runtime flags.
            if k in ("PORT","PYTHONPATH") or k in FLAGS:continue
            vals={v[k] for v in production_envs.values() if k in v and v[k]}
            if len(vals)==1:
                merged[k]=next(iter(vals));added.append(k)
            elif len(vals)>1:conflict.append(k)
            else:missing.append(k)
        overrides=[]
        for k,v in sorted(s["flags"].items()):
            if k not in merged or merged[k]!=v:overrides.append(k)
            merged[k]=v
        if fam!="web":
            # Do not inject source DEV port from another service. Existing
            # production base service already defines authoritative PORT.
            if "PORT" in base:merged["PORT"]=base["PORT"]
        # JSON is authoritative and preserves multiline values; candidate
        # .env is usable only as a Docker env-file (not a shell/Compose file).
        dest=out/(n+".env.json");write_json(dest,merged)
        dotenv=False
        if all(re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*",k) and "\n" not in v and "\r" not in v for k,v in merged.items()):
            ep=out/(n+".env");ep.write_text("".join(k+"="+v+"\n" for k,v in sorted(merged.items())));ep.chmod(0o600);dotenv=True
        mounts=s["mounts"]
        record={"status":"INACTIVE_REVIEW_REQUIRED","role":fam,"prod_config_base":target,
            "image":s["image"],"env_candidate":dest.name,"dotenv_candidate":dotenv,
            "added_existing_production_keys":added,"missing_relevant_keys":missing,
            "conflicting_relevant_keys":conflict,"explicit_release_flag_overrides":overrides,
            "mount_contract":mounts,"worker_module":s["worker_module"],
            "prod_compose_working_dir":(existing[target]["Config"].get("Labels") or {}).get("com.docker.compose.project.working_dir")}
        plan[n]=record
        print("CONFIG_CANDIDATE="+json.dumps({"dev":n,"prod_base":target,
            "added_prod_keys":len(added),"missing_relevant_keys":missing,
            "conflicting_relevant_keys":conflict,"release_flags":overrides,
            "mount_targets":[m["target"] for m in mounts]}))
    write_json(out/"candidate-manifest.json",{"services":plan,"production_routes":routes,
        "production_db_container_id":live["Id"],"production_db_volume":"desifaces-recovery-pg16-stage",
        "production_container_ids":{n:c["Id"] for n,c in existing.items()},
        "live_environment_modified":False,"candidate_ready_for_activation":False})
    # Read-only privilege evidence for the two roles observed in production
    # DSNs. No passwords, role changes, or SQL data modifications.
    q="""SELECT coalesce(json_agg(t),'[]'::json) FROM
      (SELECT r.rolname AS role, r.rolsuper AS superuser,
              has_schema_privilege(r.oid,'public','USAGE') AS public_usage,
              has_schema_privilege(r.oid,'public','CREATE') AS public_create,
              pg_has_role(r.oid,'desifaces_admin','USAGE') AS inherits_migration_role,
              (has_table_privilege(r.oid,'public.v3_studio_workflows','SELECT') AND has_table_privilege(r.oid,'public.v3_studio_workflows','INSERT') AND has_table_privilege(r.oid,'public.v3_studio_workflows','UPDATE')) AS workflow_rw,
              (has_table_privilege(r.oid,'public.pricing_credit_accounts','SELECT') AND has_table_privilege(r.oid,'public.pricing_credit_accounts','INSERT') AND has_table_privilege(r.oid,'public.pricing_credit_accounts','UPDATE')) AS pricing_rw
       FROM pg_roles r WHERE r.rolname IN ('desifaces_admin','desifaces_v3_admin') ORDER BY r.rolname) t"""
    try:
        privilege=json.loads(run(*d,"exec","-e","PGOPTIONS=-c default_transaction_read_only=on -c statement_timeout=5000",
            "df-pg-recovery-stage","psql","-X","-qAt","-U","desifaces_admin","-d","desifaces","-v","ON_ERROR_STOP=1","-c",q))
    except (RuntimeError,ValueError):
        privilege={"status":"REVIEW_REQUIRED"}
    write_json(out/"role-privilege-inventory.json",privilege)
    print("PRODUCTION_DB_ROLE_PRIVILEGES="+json.dumps(privilege))
    for n,c in existing.items():
        if inspect(d,n)["Id"]!=c["Id"]:raise RuntimeError("RUNNING_CONTAINER_DRIFT:"+n)
    unique={s["image"]:s["image_size"] for s in services.values()}
    missing_images=[]
    for im in sorted(unique):
        p=subprocess.run([*d,"image","inspect",im],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
        if p.returncode:missing_images.append(im)
    write_json(out/"image-stage-manifest.json",{"images":sorted(unique),
        "missing_images":missing_images,"missing_image_bytes_upper_bound":sum(unique[x] for x in missing_images)})
    print("APP_RELEASE_STAGING_DIRECTORY="+str(out))
    print("DEV_APPLICATION_IMAGES="+str(len(unique)))
    print("MISSING_PRODUCTION_IMAGES="+str(len(missing_images)))
    print("MISSING_IMAGE_BYTES_UPPER_BOUND="+str(sum(unique[x] for x in missing_images)))
    print("PRIVATE_INACTIVE_ENV_CANDIDATES=PREPARED")
    print("LIVE_ENVIRONMENT_MODIFIED=NO")
    print("LIVE_DATABASE_MODIFIED=NO")
    print("PRODUCTION_SERVICE_REPLACED=NO")
    print("PRODUCTION_DEPLOYMENT=NOT_STARTED")
if __name__=="__main__":
    os.umask(0o077)
    if sys.argv[1:]==["dev"]:dev()
    elif len(sys.argv)==3 and sys.argv[1]=="prod":prod(sys.argv[2])
    else:raise SystemExit("Usage: stage-prod-app-release.py dev|prod MANIFEST")
