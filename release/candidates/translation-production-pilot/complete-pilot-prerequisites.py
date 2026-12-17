#!/usr/bin/env python3
"""Repair pilot prerequisites without touching live database or live containers.
One explicitly approved private Blob container may be created.
The additive locale patch is rehearsed only against the prior verified restore.
"""
import hashlib, importlib.util, json, os, re, socket, subprocess, sys, tempfile
from pathlib import Path

if socket.gethostname().split(".")[0]!="desifaces-clean-os-20261110":
    raise SystemExit("PRODUCTION_HOST_REQUIRED")
if len(sys.argv)!=3 or sys.argv[2]!="--create-private-audio-input-approved":
    raise SystemExit("REQUIRE_EXPORTED_ROUTE_AND_PRIVATE_STORAGE_APPROVAL")
os.umask(0o077)
ROOT=Path(__file__).resolve().parent; HOME=Path.home()
STAGE=HOME/"desifaces-prod-app-staging-jih_z0hd"
PREVIOUS=HOME/"desifaces-prod-storage-reconciled-181oe0rb"
PILOT=HOME/"desifaces-translation-pilot-stage-mogf8e36"
SHARED=STAGE/"source-parity-9a7p17ry/effective-shared"
ORIGINAL_DDL=HOME/"desifaces-prod-schema-rehearsal-qftwgemg/additive-offline-candidate.sql"
PLAN=json.loads((STAGE/"candidate-manifest.json").read_text())
manifest=json.loads((PREVIOUS/"inactive-release-manifest.json").read_text())
if manifest["activation_authorized"] or not manifest["pilot_only"]:
    raise RuntimeError("EXPECTED_INACTIVE_PILOT_MANIFEST")
D=["sudo","-n","docker"]
OUT=Path(tempfile.mkdtemp(prefix="desifaces-prod-pilot-prerequisites-",dir=HOME))
KEYS=("AZURE_STORAGE_CONNECTION_STRING","DF_AZURE_STORAGE_CONNECTION_STRING","AZURE_STORAGE_CONN_STRING","AZURE_STORAGE_CONN_STR","AZURE_BLOB_CONNECTION_STRING")

def say(s):print(s,flush=True)
def run(*a,data=None,timeout=90):
    p=subprocess.run(a,input=data,stdout=subprocess.PIPE,stderr=subprocess.PIPE,timeout=timeout)
    if p.returncode:
        log=OUT/("private-error-"+str(len(list(OUT.glob("private-error-*")))+1)+".log")
        log.write_bytes(p.stdout+b"\n"+p.stderr);log.chmod(0o600)
        raise RuntimeError("COMMAND_FAILED:"+a[0]+":"+str(p.returncode)+":private_log="+str(log))
    return p.stdout
def inspect(n):return json.loads(run(*D,"inspect",n))[0]
def env(c):return dict(x.split("=",1) for x in c["Config"].get("Env",[]) if "=" in x)
def write(p,v):p.write_text(json.dumps(v,indent=2));p.chmod(0o600)
def account(v):
    m=re.findall(r"(?:^|;)AccountName=([a-z0-9]+)(?:;|$)",v,re.I)
    return m[0].lower() if len(m)==1 else None
def check_live():
    for n,cid in PLAN["production_container_ids"].items():
        c=inspect(n)
        if c["Id"]!=cid or not c["State"]["Running"]:raise RuntimeError("LIVE_RUNTIME_DRIFT:"+n)
    c=inspect("df-pg-recovery-stage")
    if c["Id"]!=PLAN["production_db_container_id"] or not any(m.get("Name")=="desifaces-recovery-pg16-stage" for m in c.get("Mounts",[])):
        raise RuntimeError("LIVE_DB_IDENTITY_MISMATCH")
    return c

def load_route():
    e=json.loads(Path(sys.argv[1]).read_text())
    if e.get("contract_sha256")!="86fc461d93c45d288199f9738f1ebc897fd40e8a07e11c0837d1b6a07819cb8e":
        raise RuntimeError("ROUTE_CONTRACT_HASH_MISMATCH")
    route=e["route"]
    fixed={"source_locale":"en-US","target_locale":"hi-IN","provider":"sarvam","model":"mayura:v1","approved":True,"enabled":True}
    if set(route)!=set(fixed)|{"provider_source_code","provider_target_code"} or any(route[k]!=v for k,v in fixed.items()):
        raise RuntimeError("DEV_ROUTE_NOT_CERTIFIED_PILOT_DIRECTION")
    for k in ("provider_source_code","provider_target_code"):
        if not isinstance(route[k],str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,24}",route[k]):raise RuntimeError("BAD_PROVIDER_LOCALE")
    return e

def route_sql(route):
    literal=json.dumps(route,separators=(",",":")).replace("'","''")
    return """BEGIN;
SET LOCAL lock_timeout='5s';
SET LOCAL statement_timeout='30s';
DO $pilot$
DECLARE
    old_meta jsonb;
    new_meta jsonb;
    routing jsonb;
    caps jsonb;
    approved_route constant jsonb := '"""+literal+"""'::jsonb;
    existing jsonb;
    exact integer;
    updated integer;
BEGIN
    IF current_database() <> 'desifaces'
       OR current_setting('application_name',true) <> 'desifaces_prod_route_pilot_migration'
    THEN RAISE EXCEPTION 'PILOT_ROUTE_MIGRATION_GUARD'; END IF;
    IF (SELECT count(*) FROM public.tts_locales WHERE locale IN ('en-US','hi-IN') AND is_enabled) <> 2
    THEN RAISE EXCEPTION 'PILOT_ENABLED_LOCALES_MISSING'; END IF;

    SELECT COALESCE(meta_json::jsonb,'{}'::jsonb) INTO STRICT old_meta
    FROM public.tts_locales WHERE locale='hi-IN' AND is_enabled FOR UPDATE;
    IF jsonb_typeof(old_meta) <> 'object' THEN RAISE EXCEPTION 'PILOT_LOCALE_METADATA_INVALID'; END IF;

    IF old_meta ? 'translation_routing_v1' THEN
        routing := old_meta->'translation_routing_v1';
        IF jsonb_typeof(routing) <> 'object' THEN RAISE EXCEPTION 'PILOT_EXISTING_ROUTING_INVALID'; END IF;
        caps := COALESCE(routing->'capabilities','[]'::jsonb);
        IF jsonb_typeof(caps) <> 'array' THEN RAISE EXCEPTION 'PILOT_EXISTING_CAPABILITIES_INVALID'; END IF;
        IF routing->'enabled' IS DISTINCT FROM 'true'::jsonb AND jsonb_array_length(caps)>0
        THEN RAISE EXCEPTION 'PILOT_REFUSES_TO_ENABLE_OTHER_EXISTING_ROUTES'; END IF;
    ELSE
        routing := '{}'::jsonb;
        caps := '[]'::jsonb;
    END IF;

    SELECT count(*) INTO exact FROM jsonb_array_elements(caps) AS cap(v)
    WHERE v->>'source_locale'='en-US' AND v->>'target_locale'='hi-IN';
    IF exact>1 THEN RAISE EXCEPTION 'PILOT_EXISTING_ROUTE_AMBIGUOUS'; END IF;
    IF exact=1 THEN
        SELECT v INTO existing FROM jsonb_array_elements(caps) AS cap(v)
        WHERE v->>'source_locale'='en-US' AND v->>'target_locale'='hi-IN';
        IF NOT (existing @> approved_route) THEN RAISE EXCEPTION 'PILOT_REFUSES_TO_OVERWRITE_EXISTING_ROUTE'; END IF;
    ELSE
        caps := caps || jsonb_build_array(approved_route);
    END IF;
    routing := routing || jsonb_build_object('enabled',true,'capabilities',caps);
    new_meta := jsonb_set(old_meta,'{translation_routing_v1}',routing,true);
    IF (new_meta-'translation_routing_v1') IS DISTINCT FROM (old_meta-'translation_routing_v1')
    THEN RAISE EXCEPTION 'PILOT_UNRELATED_METADATA_DRIFT'; END IF;
    IF new_meta IS DISTINCT FROM old_meta THEN
        UPDATE public.tts_locales SET meta_json=new_meta WHERE locale='hi-IN' AND is_enabled;
        GET DIAGNOSTICS updated=ROW_COUNT;
        IF updated<>1 THEN RAISE EXCEPTION 'PILOT_ROUTE_ROW_COUNT_MISMATCH'; END IF;
    END IF;
END
$pilot$;
COMMIT;
"""

PROVISION=r"""
import json,os,re
from azure.storage.blob import BlobServiceClient
from azure.core.exceptions import ResourceNotFoundError,ResourceExistsError
raw=os.environ['AZURE_STORAGE_CONNECTION_STRING']
assert re.search(r'(?:^|;)AccountName=desifacesstore(?:;|$)',raw,re.I)
service=BlobServiceClient.from_connection_string(raw,connection_timeout=5,read_timeout=10,retry_total=0)
assert service.account_name=='desifacesstore'
for name in ('audio-output','video-output'):
    service.get_container_client(name).get_container_properties(timeout=10)
c=service.get_container_client('audio-input-v3')
created=False
try:
    p=c.get_container_properties(timeout=10)
except ResourceNotFoundError as e:
    code=getattr(e,'error_code',None)
    if getattr(e,'status_code',None)!=404 or str(code) not in ('ContainerNotFound','StorageErrorCode.CONTAINER_NOT_FOUND'):
        raise
    try:
        c.create_container(public_access=None,timeout=10)
        created=True
    except ResourceExistsError:
        pass
    p=c.get_container_properties(timeout=10)
if not hasattr(p,'public_access') or p.public_access not in (None,''):
    raise RuntimeError('AUDIO_INPUT_CONTAINER_NOT_PRIVATE')
print(json.dumps({'account':'desifacesstore','container':'audio-input-v3','created':created,'public_access':'none','audio_output_read':'PASS','video_output_read':'PASS'}))
"""
VERIFY=r"""
import json,os,sys
from azure.storage.blob import BlobServiceClient
c=BlobServiceClient.from_connection_string(os.environ[sys.argv[1]],connection_timeout=5,read_timeout=8,retry_total=0)
result={}
for name in ('audio-output','audio-input-v3','video-output'):
    try:
        p=c.get_container_client(name).get_container_properties(timeout=8)
        result[name]=True if name!='audio-input-v3' else hasattr(p,'public_access') and p.public_access in (None,'')
    except Exception:
        result[name]=False
print(json.dumps(result))
"""

def provision_and_stage(e):
    routes=PLAN["production_routes"];face=routes["face"]
    live_envs={n:env(inspect(n)) for n in PLAN["production_container_ids"]}
    authority=live_envs[face].get("AZURE_STORAGE_CONNECTION_STRING","")
    if account(authority)!="desifacesstore":raise RuntimeError("UNEXPECTED_STORAGE_AUTHORITY")
    provision=json.loads(run(*D,"exec",face,"python","-c",PROVISION,timeout=70).decode().splitlines()[-1])
    say("PRODUCTION_PRIVATE_STORAGE="+json.dumps(provision))
    verified={authority:{"audio-output":True,"audio-input-v3":True,"video-output":True}}
    source={authority:face}
    # Verify any remaining existing value used by these candidate services,
    # including the Fusion-specific DF_AZURE_STORAGE_CONNECTION_STRING alias.
    groups={}
    for n,le in live_envs.items():
        for k in KEYS:
            v=le.get(k,"")
            if account(v)=="desifacesstore":groups.setdefault(v,[]).append((n,k))
    cfgs={n:json.loads((PREVIOUS/r["env_file"]).read_text()) for n,r in manifest["services"].items()}
    for n,ce in cfgs.items():
        if not (n.startswith("df-svc-fusion") or n in ("df-svc-audio","df-svc-audio-worker","df-svc-translation-worker")):continue
        for k in KEYS:
            v=ce.get(k,"")
            if not v or v in verified or v not in groups:continue
            for candidate,key in groups[v]:
                try:
                    result=json.loads(run(*D,"exec",candidate,"python","-c",VERIFY,key,timeout=45).decode().splitlines()[-1])
                    if set(result)=={"audio-output","audio-input-v3","video-output"}:
                        verified[v]=result;source[v]=candidate
                        say("EXISTING_STORAGE_PERMISSIONS="+json.dumps({"service":candidate,"key_name":key,"access":result}))
                        break
                except (RuntimeError,ValueError,subprocess.TimeoutExpired):continue
    for n,r in sorted(manifest["services"].items()):
        ce=cfgs[n];pending=set(r["remaining"])
        # Exported operational settings are validated again and never
        # override a configured production value.
        for k,v in e.get("operational_settings",{}).get(n,{}).items():
            ok=False
            if k=="AUDIO_STUDIO_TYPE":ok=bool(re.fullmatch(r"[A-Za-z0-9_-]{1,24}",v))
            elif k=="DF_OMNIHUMAN_SPEAKER_MASK_STRATEGY":ok=bool(re.fullmatch(r"[A-Za-z0-9_-]{1,40}",v))
            elif k=="HEYGEN_SUBMIT_PATH":ok=bool(re.fullmatch(r"/[A-Za-z0-9/_-]{1,80}",v))
            elif k=="SYNC_API_BASE_URL":
                from urllib.parse import urlsplit
                u=urlsplit(v);ok=u.scheme=="https" and u.hostname in ("api.sync.so","api.sync.software","sync.so") and not u.username and not u.password and not u.query and not u.fragment and u.port in (None,443)
            elif k=="NODE_OPTIONS":ok=bool(re.fullmatch(r"--max-old-space-size(?:=| )\d{3,5}",v))
            if ok and k in pending and not ce.get(k):ce[k]=v;pending.remove(k)
        if n in ("df-svc-audio","df-svc-audio-worker","df-svc-translation-worker") or n.startswith("df-svc-fusion"):
            existing=list(dict.fromkeys(ce[k] for k in KEYS if ce.get(k)))
            if len(existing)>1:
                say("STORAGE_CONFIG_CONFLICT="+n)
            else:
                # Existing PROD credential remains authoritative. Only assign
                # verified face authority to an absent field with no conflicting alias.
                v=existing[0] if existing else authority
                access=verified.get(v,{})
                if n in ("df-svc-audio","df-svc-audio-worker","df-svc-translation-worker"):
                    if ce.get("AUDIO_OUTPUT_CONTAINER","audio-output")=="audio-output" and access.get("audio-output") and access.get("audio-input-v3"):
                        if not ce.get("AZURE_STORAGE_CONNECTION_STRING"):ce["AZURE_STORAGE_CONNECTION_STRING"]=v
                        if ce["AZURE_STORAGE_CONNECTION_STRING"]==v:pending.discard("AZURE_STORAGE_CONNECTION_STRING")
                else:
                    if ce.get("AZURE_FINAL_VIDEO_CONTAINER","video-output")=="video-output" and ce.get("AZURE_VIDEO_OUTPUT_CONTAINER","video-output")=="video-output" and access.get("video-output") and access.get("audio-input-v3"):
                        if not ce.get("AZURE_STORAGE_CONNECTION_STRING"):ce["AZURE_STORAGE_CONNECTION_STRING"]=v
                        ce["AZURE_VIDEO_OUTPUT_CONTAINER"]="video-output"
                        pending.discard("AZURE_VIDEO_OUTPUT_CONTAINER")
                        pending.discard("AZURE_STORAGE_CONNECTION_STRING")
                if access:say("INACTIVE_STORAGE_AUTHORITY="+json.dumps({"service":n,"source":source.get(v),"remaining_storage":[k for k in sorted(pending) if "STORAGE" in k or k=="AZURE_VIDEO_OUTPUT_CONTAINER"]}))
        r["remaining"]=sorted(pending);write(OUT/r["env_file"],ce)
    write(OUT/"inactive-release-manifest.json",manifest)
    say("REMAINING_SERVICES="+json.dumps({n:r["remaining"] for n,r in manifest["services"].items() if r["remaining"]}))

def rehearse_route(live,e):
    # Reuse the prior tested offline restore implementation (not a new live
    # database). No expensive image rebuild or transfer.
    spec=importlib.util.spec_from_file_location("previous_stage",ROOT/"stage-pilot.py")
    prior=importlib.util.module_from_spec(spec);spec.loader.exec_module(prior)
    patch=route_sql(e["route"])
    (OUT/"additive-pilot-route.sql").write_text(patch)
    original=prior.DDL
    combined=OUT/"offline-schema-plus-route.sql"
    combined.write_bytes(original.read_bytes()+b"\nSET application_name='desifaces_prod_route_pilot_migration';\n"+patch.encode())
    # Prior receipt still attests the exact original backup and additive DDL.
    prior.RECEIPT=original.with_name("migration-rehearsal-receipt.json")
    prior.DDL=combined
    prior.OUT=OUT
    prior.ROUTE_TEST=prior.ROUTE_TEST.replace("assert route.get('provider_code') and route.get('model_code')",
       "assert route=="+repr({"provider_code":e["route"]["provider"],"model_code":e["route"]["model"],"provider_source_code":e["route"]["provider_source_code"],"provider_target_code":e["route"]["provider_target_code"]}))
    images=json.loads((PILOT/"pilot-images.json").read_text())
    if manifest["services"]["df-svc-translation-worker"]["image"]!=images["df-svc-translation-worker"]:
        raise RuntimeError("STAGED_TRANSLATION_IMAGE_DRIFT")
    say("REHEARSING_EXACT_APPROVED_DIRECTION=en-US->hi-IN:sarvam:mayura:v1")
    prior.offline_db_test(live,images["df-svc-translation-worker"],SHARED)
    write(OUT/"route-rehearsal-receipt.json",{"route":e["route"],"route_sql_sha256":hashlib.sha256(patch.encode()).hexdigest(),
        "staged_worker_image":images["df-svc-translation-worker"],"offline_route_and_worker_sql":"PASS","live_database_modified":False})
    say("ADDITIVE_PRODUCTION_ROUTE_REHEARSAL=PASS")

def main():
    say("PREREQUISITE_DIRECTORY="+str(OUT))
    live=check_live();e=load_route()
    # Ensure the exact existing candidate manifest and backup are available.
    rehearse_route(live,e)
    provision_and_stage(e)
    check_live()
    say("LIVE_PRODUCTION_CONTAINERS_UNCHANGED=PASS")
    say("LIVE_DATABASE_MODIFIED=NO")
    say("PROVIDER_GENERATION=NO")
    say("PRODUCTION_DEPLOYMENT=NOT_STARTED")
    say("PRODUCTION_PILOT_PREREQUISITES_REHEARSED=PASS")

if __name__=="__main__":main()
