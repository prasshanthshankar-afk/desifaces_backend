#!/usr/bin/env python3
"""Freeze ONE inactive production runtime set, without new Docker containers.

Authorized storage addition: private music-input-v3 ONLY.
No database writes, no service start/stop/rename/removal, no image builds.
"""
import hashlib
import json
import os
import re
import socket
import subprocess
import sys
import tempfile
from pathlib import Path
from urllib.parse import urlsplit

HOME=Path.home()
STAGE=HOME/"desifaces-prod-app-staging-jih_z0hd"
SOURCE=STAGE/"source-parity-9a7p17ry"
IN=HOME/"desifaces-inactive-pricing-music-reconciled-iqrr5bun/inactive-release-manifest.json"
PRICE=HOME/"desifaces-targeted-pricing-music-gb7x9ajv/targeted-qualification-receipt.json"
MUSIC=HOME/"desifaces-music-storage-qualification-hd5sj9vv/music-storage-qualification-receipt.json"
QUAL=HOME/"desifaces-final-release-qualification-zpkif_da/qualification-receipt.json"
D=["sudo","-n","docker"]
ACCOUNT="user_apple_iap_test1@desifaces.ai"
COMMERCE_KEYS=set("""COMMERCE_DEMO_GARMENT_IMAGE_URL COMMERCE_DEMO_HUMAN_IMAGE_URL COMMERCE_FAL_CLOTH_TYPE
COMMERCE_FAL_ENDPOINT_ID COMMERCE_SAREE_BLENDER_ENGINE DF_SAREE_BLENDER_ENGINE DF_SAREE_CACHE_DIR
DF_SAREE_QC_OVERLAY_ALPHA_MIN_MAX DF_SAREE_RENDER_ENGINE_FALLBACK DF_SAREE_RUN_DIR_BASE DF_SAREE_TEMPLATE_CACHE_DIR
FAL_AUTH_MODE FAL_MODEL""".split())
PATHS={"DF_SAREE_CACHE_DIR","DF_SAREE_RUN_DIR_BASE","DF_SAREE_TEMPLATE_CACHE_DIR"}
COACH="DF_STUDIO_COACH_REFRESH_CONTEXTS_JSON"
PENDING_ROLES=("df-svc-commerce","df-svc-commerce-worker","df-svc-studio-coach-refresh-worker")

def say(x):print(x,flush=True)
def run(*a,timeout=45,check=True,data=None):
    p=subprocess.run(a,capture_output=True,input=data,timeout=timeout)
    if check and p.returncode:raise RuntimeError("COMMAND_FAILED:"+a[0]+":"+str(p.returncode))
    return p.stdout if check else p
def inspect(d,n):return json.loads(run(*d,"inspect",n))[0]
def env(c):return dict(s.split("=",1) for s in c["Config"].get("Env",[]) if "=" in s)
def load(p):return json.loads(p.read_text())
def write(p,x):p.write_text(json.dumps(x,indent=2));p.chmod(0o600)

def safe_coach(v):
    try:a=json.loads(v)
    except Exception:return False
    # Exact generic catalog context only, no users, jobs, IDs or prompts.
    if not isinstance(a,list) or not 1<=len(a)<=100:return False
    studios={"face","audio","fusion","director","music","commerce","marketing","general","dashboard"}
    modes={"text-to-image","image-to-image","text_to_image","image_to_image","tts","talking_video","cinematic_video_direction","default","conversation","creator","single","multi"}
    for item in a:
        if not isinstance(item,dict) or not item:return False
        for k,val in item.items():
            values=val if isinstance(val,list) else [val]
            if not values or not all(isinstance(x,str) for x in values):return False
            if k in ("studio","studio_type") and all(x in studios for x in values):continue
            if k in ("mode","modes","studio_mode") and all(x in modes for x in values):continue
            if k in ("locale","locales","locale_code") and all(re.fullmatch(r"[a-z]{2,3}(?:-[A-Z]{2})?",x) for x in values):continue
            return False
    return True

def safe(k,v):
    if not isinstance(v,str) or not v or len(v)>8000 or any(c in v for c in "\r\n\x00"):return False
    if k==COACH:return safe_coach(v)
    if k in PATHS:return bool(re.fullmatch(r"/(?:tmp|var/tmp|var/cache|app)(?:/[A-Za-z0-9_.-]+)+",v)) and ".." not in Path(v).parts
    if k.startswith("COMMERCE_DEMO_"):
        try:
            u=urlsplit(v)
            # Only static public demo assets, no signed or private DEV URLs.
            return (u.scheme=="https" and u.hostname in ("images.unsplash.com","images.pexels.com","upload.wikimedia.org","desifacesstore.blob.core.windows.net")
                       and not u.username and not u.password and not u.query and not u.fragment and u.port in (None,443)
                       and bool(re.search(r"\.(jpg|jpeg|png|webp)$",u.path,re.I)))
        except Exception:return False
    if k=="DF_SAREE_QC_OVERLAY_ALPHA_MIN_MAX":
        return bool(re.fullmatch(r"\[?\s*0(?:\.\d+)?\s*[,;:]\s*(?:0(?:\.\d+)?|1(?:\.0+)?)\s*\]?",v))
    if k in COMMERCE_KEYS:return bool(re.fullmatch(r"[A-Za-z0-9_.:/-]{1,120}",v)) and "://" not in v and ".." not in v
    return False

DEV_LEDGER=r"""
import asyncio,asyncpg,json,os,sys
async def main():
 c=await asyncpg.connect(os.environ['DATABASE_URL'],server_settings={'default_transaction_read_only':'on','statement_timeout':'5000'})
 try:
  u=await c.fetchval('SELECT id FROM core.users WHERE lower(email)=lower($1)',sys.argv[1])
  if not u:print(json.dumps({'account_present':False}));return
  rows=await c.fetch('''SELECT r.status,count(*) AS reservations,
   COALESCE(sum(r.reserved_credits),0) AS reserved_credit_total,
   COALESCE(sum(l.spent),0) AS committed_debit_total
   FROM public.pricing_credit_reservations r
   LEFT JOIN LATERAL
   (SELECT COALESCE(sum(-credits_delta) FILTER(WHERE credits_delta<0),0) AS spent
    FROM public.pricing_credit_ledger_events WHERE reservation_id=r.id AND user_id=r.user_id) l ON true
   WHERE r.user_id=$1 AND r.created_at>now()-interval '14 days'
   GROUP BY r.status ORDER BY r.status''',u)
  j=await c.fetch('''SELECT lower(studio_type::text) AS studio,status,count(*) AS jobs
    FROM public.studio_jobs WHERE user_id=$1 AND created_at>now()-interval '14 days'
    GROUP BY studio,status ORDER BY studio,status''',u)
  print(json.dumps({'account_present':True,'reservations':[dict(r) for r in rows],'studio_jobs':[dict(r) for r in j]},default=str))
 finally:await c.close()
asyncio.run(main())
"""

def collect_dev():
    if socket.gethostname().split(".")[0]!="desifaces-dev":raise SystemExit("DEV_HOST_REQUIRED")
    out={"services":{}}
    for n in PENDING_ROLES:
        c=inspect(["docker"],n);e=env(c);wanted={COACH} if "coach" in n else COMMERCE_KEYS
        vals={k:e[k] for k in wanted if k in e and safe(k,e[k])}
        out["services"][n]={"image":c["Image"],"running":bool(c["State"]["Running"]),"safe_settings":vals,"withheld_or_missing":sorted(wanted-set(vals))}
    # Capture current Piku immutable image metadata without credentials or data.
    for name in ("df-svc-assistant","df-svc-assistant-dev"):
        p=run("docker","inspect",name,check=False)
        if p.returncode:continue
        c=json.loads(p.stdout)[0]
        out["piku"]={"name":name,"image":c["Image"],"running":c["State"]["Running"]}
        break
    try:
        raw=run("docker","exec","df-svc-pricing","python","-c",DEV_LEDGER,ACCOUNT,timeout=30)
        out["dev_ledger_evidence"]=json.loads(raw.decode().strip().splitlines()[-1])
    except Exception as e:out["dev_ledger_evidence"]={"status":"REVIEW_REQUIRED","exception":type(e).__name__}
    print(json.dumps(out))

MUSIC_PROVISION=r"""
import json,os,re
from azure.storage.blob import BlobServiceClient
from azure.core.exceptions import ResourceNotFoundError,ResourceExistsError
v=os.environ['AZURE_STORAGE_CONNECTION_STRING']
c=BlobServiceClient.from_connection_string(v,connection_timeout=5,read_timeout=10,retry_total=0)
assert re.fullmatch('[a-z0-9]{3,24}',c.account_name)
# Existing output must stay intact. Never alter access policy on either container.
c.get_container_client('music-output-v3').get_container_properties(timeout=10)
p=c.get_container_client('music-input-v3')
created=False
try:props=p.get_container_properties(timeout=10)
except ResourceNotFoundError as e:
 assert e.status_code==404 and str(e.error_code) in ('ContainerNotFound','StorageErrorCode.CONTAINER_NOT_FOUND')
 try:p.create_container(public_access=None,timeout=10);created=True
 except ResourceExistsError:pass
 props=p.get_container_properties(timeout=10)
assert hasattr(props,'public_access') and props.public_access in (None,'')
print(json.dumps({'container':'music-input-v3','private':True,'created':created,'existing_music_output_read':'PASS'}))
"""
EXT_CONFIG=r"""
import json,re
from app.config import settings
result={}
for k in ('AZURE_FINAL_VIDEO_CONTAINER','AZURE_VIDEO_OUTPUT_CONTAINER'):
 v=getattr(settings,k,None)
 if v is not None and re.fullmatch(r'[a-z0-9][a-z0-9-]{1,61}[a-z0-9]',str(v)):
  result[k]=v
print(json.dumps(result))
"""
EXT_READ=r"""
import os,sys
from azure.storage.blob import BlobServiceClient
c=BlobServiceClient.from_connection_string(os.environ['AZURE_STORAGE_CONNECTION_STRING'],connection_timeout=5,read_timeout=8,retry_total=0)
c.get_container_client(sys.argv[1]).get_container_properties(timeout=8)
print('VERIFIED_EXISTING_VIDEO_CONTAINER=PASS')
"""

def verify_live(plan):
    for n,cid in plan["production_container_ids"].items():
        c=inspect(D,n)
        if c["Id"]!=cid or not c["State"]["Running"]:raise RuntimeError("LIVE_RUNTIME_DRIFT:"+n)
    c=inspect(D,"df-pg-recovery-stage")
    if c["Id"]!=plan["production_db_container_id"] or not any(m.get("Name")=="desifaces-recovery-pg16-stage" for m in c["Mounts"]):raise RuntimeError("LIVE_DB_DRIFT")

def music(plan,cfg):
    n=plan["production_routes"]["music"];old=env(inspect(D,n))
    if not old.get("AZURE_STORAGE_CONNECTION_STRING") or old["AZURE_STORAGE_CONNECTION_STRING"]!=cfg.get("AZURE_STORAGE_CONNECTION_STRING"):raise RuntimeError("MUSIC_STORAGE_AUTHORITY_MISMATCH")
    for k,v in (("MUSIC_INPUT_CONTAINER","music-input-v3"),("MUSIC_OUTPUT_CONTAINER","music-output-v3")):
        if old.get(k)!=v or cfg.get(k)!=v:raise RuntimeError("MUSIC_CONTAINER_CONFIG_DRIFT")
    result=json.loads(run(*D,"exec",n,"python","-c",MUSIC_PROVISION,timeout=70).decode().strip().splitlines()[-1])
    if result.get("private") is not True or result.get("existing_music_output_read")!="PASS":raise RuntimeError("MUSIC_STORAGE_NOT_CERTIFIED")
    say("APPROVED_MUSIC_STORAGE="+json.dumps(result))
    return result

def extension(plan,cfgs):
    n=plan["production_routes"]["fusion-extension"];old=env(inspect(D,n))
    try:
        actual=json.loads(run(*D,"exec",n,"python","-c",EXT_CONFIG).decode().strip().splitlines()[-1])
        # Use the current production final-output setting; never assume
        # video-output rather than an existing prod-specific container.
        final=actual.get("AZURE_FINAL_VIDEO_CONTAINER") or actual.get("AZURE_VIDEO_OUTPUT_CONTAINER")
        if not final or (old.get("AZURE_VIDEO_OUTPUT_CONTAINER") and old["AZURE_VIDEO_OUTPUT_CONTAINER"]!=final):raise RuntimeError("LIVE_VIDEO_CONTAINER_ALIAS_CONFLICT")
        cred=old.get("AZURE_STORAGE_CONNECTION_STRING")
        if not cred:raise RuntimeError("LIVE_VIDEO_STORAGE_AUTHORITY_UNSET")
        if b"VERIFIED_EXISTING_VIDEO_CONTAINER=PASS" not in run(*D,"exec",n,"python","-c",EXT_READ,final,timeout=25):
            raise RuntimeError("VIDEO_STORAGE_READ_FAILED")
        for name,e in cfgs.items():
            if not name.startswith("df-svc-fusion-extension"):continue
            if e.get("AZURE_STORAGE_CONNECTION_STRING")!=cred or e.get("AZURE_FINAL_VIDEO_CONTAINER",final)!=final or e.get("AZURE_VIDEO_OUTPUT_CONTAINER",final)!=final:
                continue
            e["AZURE_STORAGE_CONNECTION_STRING"]=cred
            e["AZURE_FINAL_VIDEO_CONTAINER"]=final
            e["AZURE_VIDEO_OUTPUT_CONTAINER"]=final
            yield name,final
    except Exception as exc:say("FUSION_EXTENSION_STORAGE_REVIEW="+type(exc).__name__)

def ingress(plan):
    action={}
    for name in ("nginx","cloudflared","caddy","traefik","haproxy"):
        p=run("systemctl","is-active",name,check=False,timeout=8)
        action[name]=p.stdout.decode().strip()=="active"
    web=inspect(D,"df-web-prod")
    ports=web["NetworkSettings"].get("Ports") or {}
    published={k:[{"host_ip":x.get("HostIp"),"host_port":x.get("HostPort")} for x in (v or [])] for k,v in ports.items()}
    result={"gateway_services_active":action,"current_web_published_ports":published,"current_web_container":"df-web-prod",
            "existing_web_upstream_authorities":plan["production_routes"],"atomic_ingress_switch_validated":False}
    try:
        p=run("sudo","-n","nginx","-T",check=False,timeout=15)
        if p.returncode==0:
            raw=(p.stdout+p.stderr).decode(errors="replace")
            result["nginx_proxy_authorities"]=sorted(set(re.findall(r"proxy_pass\s+https?://([A-Za-z0-9_.:-]+)",raw)))
            result["nginx_config_exposes_desifaces_hostname"]=bool(re.search(r"\b(?:web|api)\.desifaces\.ai\b",raw))
    except Exception:pass
    say("INGRESS_READONLY_TOPOLOGY="+json.dumps(result))
    return result

def active_jobs():
    sql="""BEGIN READ ONLY; SET LOCAL statement_timeout='5s';
    SELECT lower(studio_type::text), status,count(*)
    FROM public.studio_jobs WHERE status NOT IN ('succeeded','failed','cancelled','canceled')
    GROUP BY 1,2 ORDER BY 1,2;
    ROLLBACK;"""
    p=run(*D,"exec","-i","df-pg-recovery-stage","sh","-c",
          'psql -X -qAt -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$POSTGRES_DB"',data=sql.encode(),check=False)
    if p.returncode:return {"status":"REVIEW_REQUIRED"}
    rows=[]
    for line in p.stdout.decode().strip().splitlines():
        a=line.split("|")
        if len(a)==3 and a[-1].isdigit() and all(re.fullmatch(r"[A-Za-z0-9_-]+",v) for v in a[:-1]):rows.append({"studio":a[0],"status":a[1],"count":int(a[2])})
    return {"studio_jobs_only":rows,"all_worker_queues_drained":False}

def main():
    if socket.gethostname().split(".")[0]!="desifaces-clean-os-20261110":raise SystemExit("PRODUCTION_HOST_REQUIRED")
    if len(sys.argv)!=3 or sys.argv[2]!="--create-private-music-input-approved":raise SystemExit("APPROVAL_AND_DEV_EVIDENCE_REQUIRED")
    os.umask(0o077)
    plan=load(STAGE/"candidate-manifest.json");verify_live(plan)
    man=load(IN);runtime=load(SOURCE/"source-evidence.json")["runtime"];dev=load(Path(sys.argv[1]))
    if man["activation_authorized"] or man["production_database_container"]!=plan["production_db_container_id"]:raise RuntimeError("INACTIVE_MANIFEST_REQUIRED")
    price=load(PRICE)["results"]["df-svc-pricing"];music_before=load(MUSIC)["music"]
    qr=load(QUAL)["results"]
    for role in ("audio","commerce","core","dashboard","director","face","fusion","fusion-extension","marketing","web","assistant"):
        if qr.get(role+"_health")!="PASS":raise RuntimeError("PREVIOUS_HEALTH_RECEIPT_MISSING:"+role)
    if price["candidate_image"]!=man["services"]["df-svc-pricing"]["image"]:raise RuntimeError("VERIFIED_PRICING_IMAGE_DRIFT")
    if price["health"]!="PASS" or price["openapi"]!="PASS" or any(music_before.get(x)!="PASS" for x in ("health","catalog","openapi")):raise RuntimeError("TARGETED_HEALTH_RECEIPT_REQUIRED")
    cfgs={n:load(IN.parent/r["env_file"]) for n,r in man["services"].items()}
    out=Path(tempfile.mkdtemp(prefix="desifaces-one-production-container-set-",dir=HOME))
    say("FINAL_CONTAINER_SET_DIRECTORY="+str(out))
    blockers=[]
    try:music_receipt=music(plan,cfgs["df-svc-music"])
    except Exception as exc:
        music_receipt={"status":"REVIEW_REQUIRED","exception":type(exc).__name__};blockers.append("MUSIC_STORAGE")
        say("MUSIC_STORAGE_REVIEW="+type(exc).__name__)
    for n,container in extension(plan,cfgs):
        r=man["services"][n];r["remaining"]=[k for k in r["remaining"] if k!="AZURE_VIDEO_OUTPUT_CONTAINER"]
        say("FUSION_EXTENSION_EXISTING_OUTPUT_ALIAS="+json.dumps({"service":n,"container":container}))
    for n,d in dev["services"].items():
        if n not in man["services"] or d["image"]!=runtime[n]["image"] or not d["running"]:blockers.append("DEV_RUNTIME_DRIFT:"+n);continue
        e=cfgs[n];r=man["services"][n];pending=set(r["remaining"])
        for k,v in d["safe_settings"].items():
            if k not in pending or not safe(k,v):continue
            if e.get(k) and e[k]!=v:continue
            e[k]=v;pending.discard(k)
            say("INACTIVE_NONSECRET_DEV_OPERATIONAL_SETTING_PORTED="+json.dumps({"service":n,"key":k}))
        r["remaining"]=sorted(pending)
    target={}
    for n,r in man["services"].items():
        final="df-web-prod" if n=="df-web-dev" else n
        target[final]={"image":r["image"],"env_file":r["env_file"],"command":r["command"],"mounts":r["mounts"],
                       "remaining":r["remaining"],"role":"worker" if "worker" in n or n.endswith(("-scheduler","-expirer")) else "api_or_web"}
        for k in r["remaining"]:blockers.append("CONFIG:"+n+":"+k)
        write(out/r["env_file"],cfgs[n])
    # Existing Piku remains active until the newly updated DEV Piku image and
    # authenticated historical-cost behavior have been separately certified.
    piku=dev.get("piku")
    current_piku=plan["production_routes"].get("assistant")
    target["df-svc-assistant"]={"role":"api_or_web","current_production_container":current_piku,
        "existing_production_image":inspect(D,current_piku)["Image"] if current_piku else None,
        "desired_dev_image":piku.get("image") if piku else None,"status":"AUTHENTICATED_ACCEPTANCE_AND_IMAGE_STAGE_REQUIRED"}
    blockers.append("PIKU_AUTHENTICATED_ACCEPTANCE_AND_IMMUTABLE_IMAGE")
    target["df-pg-recovery-stage"]={"role":"existing_database","action":"RETAIN_EXISTING_CONTAINER_AND_VOLUME","id":plan["production_db_container_id"]}
    target["df-redis-recovery-stage"]={"role":"existing_redis","action":"RETAIN_EXISTING_CONTAINER"}
    # Record existing names as rollback-retention candidates, NOT deletion targets.
    old_names=sorted(set(plan["production_container_ids"])-{"df-pg-recovery-stage","df-redis-recovery-stage"})
    topology=ingress(plan);jobs=active_jobs();say("CURRENT_ACTIVE_STUDIO_JOBS="+json.dumps(jobs))
    ledger=dev.get("dev_ledger_evidence",{});say("DEV_CONTROLLED_ACCOUNT_READONLY_LEDGER_EVIDENCE="+json.dumps(ledger))
    blockers+=["AUTHENTICATED_PROVIDER_AND_PRICING_UI_ACCEPTANCE","PUBLIC_WEB_TRANSLATION_COHORT_COMPATIBILITY",
               "FRESH_BACKUP_AND_MIGRATION_LOCK_REVIEW","ATOMIC_INGRESS_SWITCH_AND_ROLLBACK","ALL_WORKER_QUEUES_AND_OWNERSHIP_REVIEW"]
    man["activation_authorized"]=False;man["music_storage_receipt"]=music_receipt
    write(out/"inactive-release-manifest.json",man)
    write(out/"final-container-set.json",{"targets":target,"existing_containers_retain_until_cutover":old_names,
      "ingress":topology,"active_jobs":jobs,"dev_ledger_evidence":ledger,"blockers":sorted(set(blockers)),
      "activation_authorized":False,"new_docker_containers_created":0,"live_database_modified":False})
    verify_live(plan)
    say("FINAL_CANONICAL_CONTAINER_NAMES="+json.dumps(sorted(target)))
    say("FINAL_CANONICAL_CONTAINER_COUNT="+str(len(target)))
    say("FINAL_CONTAINER_SET_MANIFEST="+str(out/"final-container-set.json"))
    say("FINAL_INACTIVE_ENV_MANIFEST="+str(out/"inactive-release-manifest.json"))
    say("REMAINING_RELEASE_BLOCKERS="+json.dumps(sorted(set(blockers))))
    say("NEW_DOCKER_CONTAINERS_CREATED=0")
    say("LIVE_PRODUCTION_CONTAINERS_UNCHANGED=PASS")
    say("LIVE_DATABASE_MODIFIED=NO")
    say("PRODUCTION_DEPLOYMENT=NOT_STARTED")

if __name__=="__main__":
    if sys.argv[1:]==["--collect-dev"]:collect_dev()
    else:main()
