#!/usr/bin/env python3
"""Resolve inactive production configuration candidates and record image readiness.
No live SQL, env edits, container start/stop, or new database/role.
"""
import json
import os
from pathlib import Path
import re
import socket
import subprocess
import sys
import tempfile
from urllib.parse import urlsplit, urlunsplit

STAGE=Path.home()/"desifaces-prod-app-staging-jih_z0hd"
INPUT=Path.home()/"desifaces-prod-migration-input-0ALGPh5f"
# Numeric and boolean behavior settings only; commerce billing amounts,
# demo asset URLs and credentials are intentionally excluded.
SAFE=set("""
AUDIO_SAS_HOURS DASHBOARD_FORCE_REFRESH_ON_MISS DASHBOARD_STALE_SECONDS
DASHBOARD_WORKER_BATCH_SIZE DASHBOARD_WORKER_POLL_SECONDS DF_DIRECTOR_MAX_REVISIONS
DF_NOTIFICATION_BATCH_LIMIT DF_NOTIFICATION_HTTP_TIMEOUT_SEC DF_NOTIFICATION_STALE_PROCESSING_AFTER_MINUTES
DF_OMNIHUMAN_DEFAULT_TURBO_MODE DF_OMNIHUMAN_DIALOGUE_HEAD_PAD_MS DF_OMNIHUMAN_DIALOGUE_TAIL_PAD_MS
DF_OMNIHUMAN_FREE_RESOLUTION DF_OMNIHUMAN_MAX_AUDIO_SECONDS DF_OMNIHUMAN_PAID_RESOLUTION
DF_OMNIHUMAN_SHARED_AUDIO_NORMALIZATION DF_OMNIHUMAN_SHARED_AUDIO_NORMALIZATION_REQUIRED
DF_OMNIHUMAN_SPEAKER_MASK_STRATEGY HEYGEN_ENABLE_VIDEO_LIST_FALLBACK NEXT_TELEMETRY_DISABLED
COMMERCE_ENABLE_INDIAN_NON_SAREE_GENERIC_FALLBACK COMMERCE_ENABLE_SAREE_PLATFORM_MODEL_AUTO_PICK
COMMERCE_INDIAN_NON_SAREE_STRICT COMMERCE_QUOTE_TTL_SECONDS COMMERCE_SAREE_ANCHOR_WARP COMMERCE_VTON_QC_FAIL_OPEN
DF_SAREE_ANCHOR_WARP DF_SAREE_QC_BLACK_THRESH DF_SAREE_QC_ENABLED DF_SAREE_REQUIRE_RENDER_META_OK
DF_SAREE_TEXTURE_TILE DF_SAREE_TEXTURE_TILE_BG_THRESH DF_SAREE_TEXTURE_TILE_SIZE DF_SAREE_UPLOAD_DEBUG_OVERLAY
DF_SAREE_UPLOAD_DEBUG_OVERLAY_WARPED DF_SAREE_VALIDATE_TEMPLATE
""".split())
SCALAR=re.compile(r"(?:true|false|yes|no|on|off|[0-9]{1,8}(?:\.[0-9]{1,5})?|[0-9]{3,4}p)",re.I)
ENUM={"DF_OMNIHUMAN_SPEAKER_MASK_STRATEGY":{"speaker","active_speaker","speaker_only","mapped_speaker","none","auto"}}
DEFAULTS={"JWT_ALG":"HS256","JWT_ISSUER":"desifaces","JWT_AUDIENCE":"desifaces_clients"}
URL_KEYS=set("""
DF_PRICING_INTERNAL_URL DF_PRICING_URL DF_CORE_URL DF_NOTIFICATIONS_URL DF_UNIFIED_TRANSLATION_DIRECTOR_BASE
DF_UNIFIED_TRANSLATION_ENGINE_DIRECTOR_BASE SVC_COMMERCE_URL SVC_FUSION_URL SVC_MUSIC_URL
SVC_FUSION_BASE_URL NOTIFICATION_BASE_URL CORE_BASE_URL FACE_BASE_URL AUDIO_BASE_URL
FUSION_BASE_URL FUSION_EXTENSION_BASE_URL DIRECTOR_BASE_URL DASHBOARD_BASE_URL PRICING_BASE_URL
COMMERCE_BASE_URL MUSIC_BASE_URL MARKETING_BASE_URL
""".split())
def run(*a):
    p=subprocess.run(a,stdout=subprocess.PIPE,stderr=subprocess.PIPE)
    if p.returncode:raise RuntimeError(f"COMMAND_FAILED:{a[0]}:{p.returncode}")
    return p.stdout
def inspect(d,n):return json.loads(run(*d,"inspect",n))[0]
def env(c):return dict(x.split("=",1) for x in c["Config"].get("Env") or [] if "=" in x)
def write(p,v):p.write_text(json.dumps(v,indent=2));p.chmod(0o600)
def safe_db(v):
    try:
        x=urlsplit(v)
        return x.scheme in ("postgres","postgresql","postgresql+asyncpg") and x.hostname=="desifaces-db" and x.username=="desifaces_admin" and x.path=="/desifaces"
    except (TypeError,ValueError):return False
def storage_account(v):
    for piece in v.split(";"):
        k,_,a=piece.partition("=")
        if k.casefold()=="accountname" and re.fullmatch(r"[a-z0-9]{3,24}",a):return a
    return None
def dev():
    if socket.gethostname().split(".")[0]!="desifaces-dev":raise RuntimeError("DEV_REQUIRED")
    r={}
    for n in run("docker","ps","--format","{{.Names}}").decode().splitlines():
        if n!="df-web-dev" and not n.startswith("df-svc-"):continue
        c=inspect(["docker"],n);e=env(c)
        vals={k:v for k,v in e.items() if k in SAFE and (SCALAR.fullmatch(v) or v in ENUM.get(k,set()))}
        for k,v in DEFAULTS.items():
            if e.get(k)==v:vals[k]=v
        # Worker command module is metadata; never print full shell command or raw env.
        mod=re.search(r"\bpython(?:3)?\s+-m\s+([A-Za-z_][A-Za-z0-9_.]*)"," ".join(c["Config"].get("Cmd") or []))
        urls={}
        for k in URL_KEYS:
            if k not in e:continue
            try:
                u=urlsplit(e[k])
                if u.scheme=="http" and u.hostname and not u.username and not u.password and not u.query and not u.fragment and re.fullmatch(r"(?:svc-|df-svc-)[a-z0-9-]+",u.hostname) and re.fullmatch(r"[A-Za-z0-9_./-]*",u.path):
                    urls[k]={"host":u.hostname,"port":u.port,"path":u.path}
            except ValueError:pass
        r[n]={"image":c["Image"],"safe_settings":vals,"internal_urls":urls,
              "module":mod.group(1) if mod else None}
    print(json.dumps(r))
def prod(path):
    if socket.gethostname().split(".")[0]!="desifaces-clean-os-20261110":raise RuntimeError("PRODUCTION_REQUIRED")
    d=["sudo","-n","docker"]
    source=json.loads((INPUT/"dev-release-manifest.json").read_text())["services"]
    public=json.loads(Path(path).read_text())
    plan=json.loads((STAGE/"candidate-manifest.json").read_text())
    if set(public)!=set(source) or any(public[n]["image"]!=source[n]["image"] for n in source):
        raise RuntimeError("DEV_IMAGE_MANIFEST_DRIFT")
    if inspect(d,"df-pg-recovery-stage")["Id"]!=plan["production_db_container_id"]:
        raise RuntimeError("PRODUCTION_DB_CONTAINER_DRIFT")
    for n,cid in plan["production_container_ids"].items():
        if inspect(d,n)["Id"]!=cid:raise RuntimeError("PRODUCTION_CONTAINER_CHANGED:"+n)
    routes=plan["production_routes"]
    # Stable new internal app names.  Nothing is connected to these names yet.
    aliases={}
    for role,target in routes.items():
        n="df-svc-"+role
        if n in source:
            for alias in (target,"svc-"+role,n):aliases[alias]=n
    out=Path(tempfile.mkdtemp(prefix="reconciled-inactive-",dir=STAGE))
    result={}
    for n,s in sorted(source.items()):
        p=plan["services"][n]
        base_name=p.get("prod_config_base")
        if not base_name:
            print("WORKER_CONTRACT_REVIEW="+json.dumps({"dev":n,"module":public[n]["module"],
                "shared_image_services":[x for x in source if x!=n and source[x]["image"]==s["image"]],
                "mounts":s["mounts"]}))
            result[n]={"status":"REVIEW_WORKER_BASE","image":s["image"]}
            continue
        old=env(inspect(d,base_name))
        e=json.loads((STAGE/p["env_candidate"]).read_text())
        resolved=[]
        for k,v in public[n]["safe_settings"].items():
            if k in p["missing_relevant_keys"] and k not in old:
                e[k]=v;resolved.append(k)
        # Production web traffic uses HTTPS. Never carry DEV's cookie flag.
        if n=="df-web-dev" and "COOKIE_SECURE" in p["missing_relevant_keys"]:
            e["COOKIE_SECURE"]="true";resolved.append("COOKIE_SECURE")
        # Never create or use the obsolete v3 role. Both DSN names may be
        # used by the app; point only the inactive candidate at the verified
        # existing DB and role using its original production DSN.
        if "DF_DATABASE_URL" in s["env_keys"] and safe_db(old.get("DATABASE_URL")):
            e["DF_DATABASE_URL"]=old["DATABASE_URL"];resolved.append("DF_DATABASE_URL")
        # Bind internal route keys to the future canonical service names.
        # Reject userinfo, fragments and query strings; preserve path/port.
        for k,v in list(e.items()):
            if k not in URL_KEYS and not re.fullmatch(r"(?:SVC_[A-Z0-9_]+_URL(?:_MARKETING)?|[A-Z0-9_]+_BASE_URL)",k):continue
            try:
                u=urlsplit(v)
                if u.scheme=="http" and u.hostname in aliases and not u.username and not u.password and not u.query and not u.fragment:
                    e[k]=urlunsplit((u.scheme,aliases[u.hostname]+(":"+str(u.port) if u.port else ""),u.path,"",""));resolved.append(k)
            except ValueError:pass
        for k,url in public[n]["internal_urls"].items():
            if k not in e and url["host"] in aliases:
                e[k]=urlunsplit(("http",aliases[url["host"]]+(":"+str(url["port"]) if url["port"] else ""),url["path"],"",""));resolved.append(k)
        # Preserve actual storage account; only copy an alternative existing
        # variable from the SAME production service, never choose between peers.
        if "AZURE_STORAGE_CONNECTION_STRING" in p["conflicting_relevant_keys"] and "AZURE_STORAGE_CONNECTION_STRING" not in e:
            vals={old[k] for k in ("AZURE_STORAGE_CONN_STRING","AZURE_STORAGE_CONN_STR","AZURE_BLOB_CONNECTION_STRING") if k in old and storage_account(old[k])}
            if len(vals)==1:e["AZURE_STORAGE_CONNECTION_STRING"]=next(iter(vals));resolved.append("AZURE_STORAGE_CONNECTION_STRING")
        unresolved=sorted(set(p["missing_relevant_keys"]+p["conflicting_relevant_keys"])-set(resolved))
        # Do not mark a stale/existing DSN as ready.
        if "DATABASE_URL" in e and not safe_db(e["DATABASE_URL"]):unresolved.append("DATABASE_URL_IDENTITY")
        write(out/(n+".env.json"),e)
        result[n]={"status":"INACTIVE_REVIEW_REQUIRED","image":s["image"],"prod_base":base_name,
            "environment_file":n+".env.json","resolved_keys":sorted(set(resolved)),"remaining_keys":sorted(set(unresolved)),
            "mount_contract":s["mounts"],"module":public[n]["module"]}
        print("CONFIG_RECONCILED="+json.dumps({"dev":n,"resolved":sorted(set(resolved)),
            "remaining":sorted(set(unresolved)),"mount_targets":[m["target"] for m in s["mounts"]]}))
    # Metadata only: account names, never connection strings or access keys.
    for role,target in sorted(routes.items()):
        e=env(inspect(d,target))
        a={k:storage_account(v) for k,v in e.items() if "CONNECTION_STRING" in k or "CONN_STR" in k}
        a={k:v for k,v in a.items() if v}
        safe_containers={k:v for k,v in e.items() if k in ("AZURE_VIDEO_OUTPUT_CONTAINER","AZURE_FINAL_VIDEO_CONTAINER","AZURE_AUDIO_CONTAINER","AZURE_FACE_CONTAINER","AUDIO_OUTPUT_CONTAINER","FACE_OUTPUT_CONTAINER") and re.fullmatch(r"[a-z0-9-]{3,63}",v)}
        if a or safe_containers:print("PRODUCTION_STORAGE_METADATA="+json.dumps({"service":target,"accounts":a,"containers":safe_containers}))
    ingress=[]
    for directory in (Path("/etc/nginx/sites-enabled"),Path("/etc/nginx/conf.d")):
        for f in sorted(directory.glob("*")):
            try:
                if not f.is_file() or f.stat().st_size>262144:continue
                data=f.read_text(errors="replace")
            except OSError:continue
            if not re.search(r"\b(?:web|api)\.desifaces\.ai\b",data):continue
            authorities=[]
            for match in re.finditer(r"proxy_pass\s+(https?://[A-Za-z0-9_.:-]+)",data):
                u=urlsplit(match.group(1))
                try:authorities.append({"host":u.hostname,"port":u.port,"scheme":u.scheme})
                except ValueError:pass
            ingress.append({"file":str(f),"proxy_authorities":authorities})
    print("PRODUCTION_INGRESS_METADATA="+json.dumps(ingress))
    write(out/"reconciled-manifest.json",{"services":result,"production_routes":routes,
        "ingress_metadata":ingress,"activation_authorized":False})
    for n,cid in plan["production_container_ids"].items():
        if inspect(d,n)["Id"]!=cid:raise RuntimeError("PRODUCTION_CONTAINER_CHANGED:"+n)
    print("RECONCILED_CANDIDATES="+str(out))
    print("LIVE_ENVIRONMENT_MODIFIED=NO")
    print("LIVE_DATABASE_MODIFIED=NO")
    print("PRODUCTION_DEPLOYMENT=NOT_STARTED")
def image_plan():
    if socket.gethostname().split(".")[0]!="desifaces-clean-os-20261110":raise RuntimeError("PRODUCTION_REQUIRED")
    d=["sudo","-n","docker"]
    source=json.loads((INPUT/"dev-release-manifest.json").read_text())["services"]
    ims={v["image"]:v["image_size"] for v in source.values()}
    expected=json.loads((STAGE/"image-stage-manifest.json").read_text())["images"]
    if set(ims)!=set(expected):raise RuntimeError("IMAGE_MANIFEST_MISMATCH")
    missing=[]
    for im in sorted(ims):
        if not re.fullmatch(r"sha256:[0-9a-f]{64}",im):raise RuntimeError("INVALID_IMAGE_ID")
        if subprocess.run([*d,"image","inspect",im],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL).returncode:
            missing.append(im)
    root=run(*d,"info","--format","{{.DockerRootDir}}").decode().strip()
    f=os.statvfs(root)
    free=f.f_bavail*f.f_frsize
    need=sum(ims[x] for x in missing)
    # A conservative reserve for layer unpacking and the existing service.
    if free<2*need+20*1024**3:raise RuntimeError("INSUFFICIENT_PRODUCTION_IMAGE_STAGING_SPACE")
    print(json.dumps({"missing":missing,"size_upper_bound_bytes":need,"production_free_bytes":free}))
def verify_images():
    if socket.gethostname().split(".")[0]!="desifaces-clean-os-20261110":raise RuntimeError("PRODUCTION_REQUIRED")
    d=["sudo","-n","docker"]
    p=json.loads((STAGE/"candidate-manifest.json").read_text())
    ims=json.loads((STAGE/"image-stage-manifest.json").read_text())["images"]
    for im in ims:
        if not re.fullmatch(r"sha256:[0-9a-f]{64}",im):raise RuntimeError("INVALID_IMAGE_ID")
        v=run(*d,"image","inspect",im,"--format","{{.Id}}").decode().strip()
        if v!=im:raise RuntimeError("IMAGE_ID_MISMATCH:"+im)
    for n,cid in p["production_container_ids"].items():
        if inspect(d,n)["Id"]!=cid:raise RuntimeError("RUNNING_CONTAINER_DRIFT:"+n)
    print("CERTIFIED_APPLICATION_IMAGES_STAGED="+str(len(ims)))
    print("LIVE_PRODUCTION_CONTAINERS_UNCHANGED=PASS")
    print("LIVE_DATABASE_MODIFIED=NO")
    print("PRODUCTION_DEPLOYMENT=NOT_STARTED")
if __name__=="__main__":
    os.umask(0o077)
    if sys.argv[1:]==["dev"]:dev()
    elif len(sys.argv)==3 and sys.argv[1]=="prod":prod(sys.argv[2])
    elif sys.argv[1:]==["verify-images"]:verify_images()
    elif sys.argv[1:]==["image-plan"]:image_plan()
    else:raise SystemExit("required: dev | prod FILE | verify-images")
