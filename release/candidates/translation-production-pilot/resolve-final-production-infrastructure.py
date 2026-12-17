#!/usr/bin/env python3
"""Close inactive Fusion Extension settings and identify live ingress.
Read-only live containers, DB and storage. No Docker lifecycle commands.
The only writes are private candidate configuration and evidence files."""
import importlib.util
import json
import os
import re
import socket
import subprocess
import sys
import tempfile
from pathlib import Path
from urllib.parse import urlsplit

spec=importlib.util.spec_from_file_location("metadata",Path(__file__).with_name("close-final-set-metadata.py"))
m=importlib.util.module_from_spec(spec);spec.loader.exec_module(m)
f=m.f
HOME=Path.home()
CURRENT=HOME/"desifaces-final-set-reconciled-5lnyufat"
ACCOUNT="desifacesstore"
CONTAINER="video-output"
# Never expose a connection string or storage URL, even when invalid.
def declared_accounts(v):
    out=set()
    if not isinstance(v,str) or not v:return out
    out.update(x.lower() for x in re.findall(r"(?i)(?:^|;)\s*AccountName\s*=\s*([a-z0-9]{3,24})(?:;|$)",v))
    out.update(x.lower() for x in re.findall(r"(?i)https?://([a-z0-9]{3,24})\.blob\.core\.windows\.net(?:[:/;]|$)",v))
    return out
def eligible_replacement(old,candidate,authority,evidence):
    if not evidence or declared_accounts(authority)!={ACCOUNT}:return False
    # Only the confirmed invalid value or a missing value can be replaced.
    # A distinct configured credential, even if same account, needs its own proof.
    if candidate and candidate not in {old,authority}:return False
    return declared_accounts(old)<={ACCOUNT} and declared_accounts(candidate)<={ACCOUNT}

def say(s):print(s,flush=True)

def existing_video_namespace():
    q="""BEGIN READ ONLY; SET LOCAL statement_timeout='5s';
    SELECT table_name,column_name FROM information_schema.columns
    WHERE table_schema='public' AND table_name IN ('media_assets','artifacts','longform_jobs','studio_jobs','v3_generation_jobs')
    AND data_type IN ('text','character varying','json','jsonb')
    AND column_name ~* '(url|uri|path|metadata|meta_json|output|result|artifact|asset|payload)'
    ORDER BY 1,2;
    ROLLBACK;"""
    rows=m.sql_query(q);counts={};errors=[]
    for line in rows:
        a=line.split("|")
        if len(a)!=2 or not all(re.fullmatch(r"[a-z_][a-z0-9_]*",x) for x in a):continue
        t,c=a
        # Aggregate only the storage account in existing video-output URLs.
        # No URLs, user IDs, prompts, or metadata are returned.
        sql=f"""BEGIN READ ONLY; SET LOCAL statement_timeout='4s';
        SELECT lower(parts[1]),count(*) FROM public."{t}"
        CROSS JOIN LATERAL regexp_matches("{c}"::text,
          'https?://([a-z0-9]{{3,24}})\\.blob\\.core\\.windows\\.net/video-output(?:/|")','gi') AS hits(parts)
        GROUP BY 1; ROLLBACK;"""
        try:
            for rec in m.sql_query(sql):
                v=rec.split("|")
                if len(v)==2 and re.fullmatch(r"[a-z0-9]{3,24}",v[0]) and v[1].isdigit():
                    counts[v[0]]=counts.get(v[0],0)+int(v[1])
        except Exception as e:errors.append(t+"."+c)
    result={"expected_account_references":counts.get(ACCOUNT,0),
        "other_account_count":len(set(counts)-{ACCOUNT}),"scanned_columns":len(rows),"errors":errors}
    say("PRODUCTION_VIDEO_NAMESPACE="+json.dumps(result))
    return result

PROBE=r"""
import json,os,sys
try:
 from azure.storage.blob import BlobServiceClient
 client=BlobServiceClient.from_connection_string(os.environ[sys.argv[1]],connection_timeout=5,read_timeout=8,retry_total=0)
except Exception as e:
 print(json.dumps({'phase':'connection_string','read':'FAIL','exception':type(e).__name__}));raise SystemExit
if client.account_name!='desifacesstore':
 print(json.dumps({'phase':'authority','read':'FAIL','account':'UNEXPECTED'}));raise SystemExit
try:
 client.get_container_client('video-output').get_container_properties(timeout=8)
 print(json.dumps({'phase':'container_properties','read':'PASS','account':'desifacesstore'}))
except Exception as e:
 print(json.dumps({'phase':'container_properties','read':'FAIL','exception':type(e).__name__,'http_status':getattr(e,'status_code',None)}))
"""
def storage(plan,cfgs):
    routes=plan["production_routes"]
    old_n=routes["fusion-extension"];old=f.env(f.inspect(f.D,old_n))
    effective=m.json_exec(old_n,m.EXT_READ)
    if {x for x in (effective.get("effective") or {}).values() if x}!={CONTAINER}:
        say("FUSION_STORAGE_BLOCKED=OUTPUT_NAMESPACE_NOT_EXACT");return {}
    vals={old[k] for k in m.CREDS if old.get(k)}
    if len(vals)!=1:
        say("FUSION_STORAGE_BLOCKED=AMBIGUOUS_OLD_STORAGE");return {}
    bad=next(iter(vals))
    key=next(k for k in m.CREDS if old.get(k)==bad)
    prior=m.json_exec(old_n,PROBE,key)
    say("EXISTING_FUSION_EXTENSION_CREDENTIAL_STATUS="+json.dumps(prior))
    authority_name=routes["face"];face=f.env(f.inspect(f.D,authority_name))
    authority=face.get("AZURE_STORAGE_CONNECTION_STRING","")
    # Prefer existing valid exact account; otherwise the existing Face
    # authority previously certified for the existing audio/video storage.
    if prior.get("read")=="PASS" and prior.get("account")==ACCOUNT:
        authority=bad;authority_name=old_n
        proof=True
    elif prior.get("phase")=="connection_string" and prior.get("exception")=="ValueError":
        if declared_accounts(authority)!={ACCOUNT} or declared_accounts(bad)-{ACCOUNT}:
            say("FUSION_STORAGE_BLOCKED=ACCOUNT_MISMATCH");return {}
        proof=m.json_exec(authority_name,PROBE,"AZURE_STORAGE_CONNECTION_STRING").get("read")=="PASS"
        namespace=existing_video_namespace()
        # No fallback based only on a guessed container. Require stored
        # video references or the old explicit matching account.
        proof=proof and not namespace["errors"] and namespace["other_account_count"]==0 and (
            namespace["expected_account_references"]>0 or declared_accounts(bad)=={ACCOUNT})
    else:
        say("FUSION_STORAGE_BLOCKED=NOT_A_CONFIRMED_MALFORMED_CREDENTIAL");return {}
    say("FUSION_VERIFIED_PRODUCTION_STORAGE_SOURCE="+json.dumps({"service":authority_name,"verified":bool(proof)}))
    done={}
    for n,e in cfgs.items():
        if not n.startswith("df-svc-fusion-extension"):continue
        if any(e.get(k) and e[k]!=CONTAINER for k in m.VIDEO_KEYS):continue
        if not all(eligible_replacement(bad,e.get(k,""),authority,proof) for k in m.CREDS):continue
        for k in m.CREDS:
            if k in e or k=="AZURE_STORAGE_CONNECTION_STRING":e[k]=authority
        for k in m.VIDEO_KEYS:e[k]=CONTAINER
        done[n]={"account":ACCOUNT,"container":CONTAINER,"source":authority_name}
        say("INACTIVE_FUSION_STORAGE_AUTHORITY_RECONCILED="+json.dumps({"service":n,**done[n]}))
    return done

def queue_ages():
    checks={"pricing_credit_reservations":("status","reserved"),
            "studio_coach_refresh_runs":("status","running"),
            "v3_studio_stage_attempts":("state","running")}
    result={}
    for table,(state,wanted) in checks.items():
        sql=f"""BEGIN READ ONLY; SET LOCAL statement_timeout='5s';
        SELECT column_name FROM information_schema.columns WHERE table_schema='public' AND table_name='{table}'
        AND data_type IN ('timestamp with time zone','timestamp without time zone')
        AND column_name IN ('created_at','updated_at','started_at','expires_at','lease_expires_at','heartbeat_at','last_heartbeat_at','locked_until','lease_until') ORDER BY column_name;
        ROLLBACK;"""
        cols=m.sql_query(sql)
        cols=[x for x in cols if re.fullmatch(r"[a-z_]+",x)]
        expressions=["count(*)"]
        for col in cols:
            if col in ("expires_at","lease_expires_at","locked_until","lease_until"):
                expressions += [f"count(*) FILTER(WHERE {col}<now()) AS {col}_past",f"count(*) FILTER(WHERE {col}>=now()) AS {col}_future",f"count(*) FILTER(WHERE {col} IS NULL) AS {col}_null"]
            else:
                expressions += [f"count(*) FILTER(WHERE {col}<now()-interval '2 hours') AS {col}_older_than_2h",
                    f"count(*) FILTER(WHERE {col}<now()-interval '24 hours') AS {col}_older_than_24h"]
        q=f"""BEGIN READ ONLY; SET LOCAL statement_timeout='5s';
        SELECT row_to_json(q)::text FROM (SELECT {','.join(expressions)} FROM public.{table} WHERE {state}='{wanted}') q; ROLLBACK;"""
        try:result[table]=json.loads(m.sql_query(q)[0])
        except Exception as e:result[table]={"error":type(e).__name__}
    say("QUEUE_LEASE_AGE_EVIDENCE="+json.dumps(result))
    return result

def nginx_files():
    # Check standard installed/disabled vhosts and certificate presence only.
    # No certificate/key contents or raw configuration are returned.
    cmd=r"""
import json,os,re
from pathlib import Path
out={'candidate_configs':[],'existing_certificate_paths':[]}
for root in ('/etc/nginx/sites-available','/etc/nginx/sites-enabled','/etc/nginx/conf.d'):
 p=Path(root)
 if not p.is_dir():continue
 for f in p.iterdir():
  if not f.is_file() or f.stat().st_size>1000000:continue
  try:s=f.read_text(errors='ignore')
  except OSError:continue
  if not (re.search(r'\b(?:api|web|origin-web)\.desifaces\.ai\b',s) or re.search(r'\b13006\b',s)):continue
  certs=[]
  for val in re.findall(r'(?m)^\s*ssl_certificate\s+([^;\s]+)',s):
   if val.startswith('/') and '$' not in val:certs.append({'present':Path(val).is_file()})
  out['candidate_configs'].append({'location':root,'file':f.name if re.fullmatch(r'[a-zA-Z0-9_.-]+',f.name) else '(redacted)',
      'enabled':root.endswith('sites-enabled') or root.endswith('conf.d'),
      'public_hosts':sorted(set(re.findall(r'\b(?:api|web|origin-web)\.desifaces\.ai\b',s))),
      'mentions_web_port':bool(re.search(r'\b13006\b',s)),
      'proxy_present':bool(re.search(r'\bproxy_pass\s+',s)),'certificate_present':any(x['present'] for x in certs)})
for root in ('/etc/letsencrypt/live','/etc/nginx/ssl','/etc/ssl/certs'):
 p=Path(root)
 if p.is_dir():
  for f in p.iterdir():
   if 'desifaces' in f.name.lower():out['existing_certificate_paths'].append({'directory':root,'name':f.name})
print(json.dumps(out))
"""
    p=m.proc("sudo","-n","python3","-c",cmd,timeout=20)
    try:result=json.loads(p.stdout) if p and not p.returncode else {"status":"INSPECTION_FAILED"}
    except Exception:result={"status":"INSPECTION_FAILED"}
    # Inspect NAT rules for the exact public service ports; report counts,
    # not firewall/security configurations.
    for label,args in (("iptables_nat_rules",["sudo","-n","iptables","-t","nat","-S"]),
                       ("nft_rules",["sudo","-n","nft","list","ruleset"])):
        p=m.proc(*args,timeout=10)
        if p and not p.returncode:
            lines=p.stdout.decode(errors="replace").splitlines()
            result[label]={"443_references":sum(bool(re.search(r"(?<!\d)443(?!\d)",l)) for l in lines),
                           "13006_references":sum(bool(re.search(r"(?<!\d)13006(?!\d)",l)) for l in lines)}
    say("PRODUCTION_INGRESS_RECOVERY_EVIDENCE="+json.dumps(result))
    return result

SOURCE_FACTS=r"""
import ast,hashlib,json,re
from pathlib import Path
keys=('localization_approval_required_before_story_creation','approved_hitl_localization',
      'translation_direction_not_approved_before_story_creation','source_fingerprint',
      'localized_turns','target_locale','translate','translation')
paths=('/app/app/experience_compiler.py','/app/app/compiler.py','/app/app/studio_routes.py',
 '/app/app/studio_routes_runtime.py','/app/app/director_routes.py','/app/app/run_routes.py',
 '/app/app/services/tts_service.py','/app/app/api/routes/tts_jobs.py','/app/app/api/routes/v3_audio_output.py')
result=[]
for path in paths:
 p=Path(path)
 if not p.is_file():continue
 b=p.read_bytes()
 try:t=ast.parse(b)
 except Exception:continue
 row={'path':path,'sha256':hashlib.sha256(b).hexdigest(),'contracts':[]}
 for node in ast.walk(t):
  if not isinstance(node,(ast.FunctionDef,ast.AsyncFunctionDef)):continue
  src=ast.get_source_segment(b.decode(errors='replace'),node) or ''
  found=[key for key in keys if re.search(r'\b'+key+r'\b',src)]
  if found and re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*',node.name):
   row['contracts'].append({'function':node.name,'signals':found})
 result.append(row)
print(json.dumps(result))
"""
WEB_FACTS=r"""
const fs=require('fs'),path=require('path');
const roots=[path.join(process.cwd(),'.next/static/chunks'),'/app/.next/static/chunks','/app/web/.next/static/chunks'];
const signals=['/api/audio/dev101/director-translation-preview','/api/audio/dev101/translation-batches',
'localization_approval_required_before_story_creation','localized_turns','source_fingerprint','target_locale','translate_to_locale',
'/api/director/runs','needsCrossLanguageTranslation'];
const hits=Object.fromEntries(signals.map(s=>[s,0]));const found=new Set();let scanned=0;
for(const root of roots){if(!fs.existsSync(root))continue;
const visit=(p)=>{for(const item of fs.readdirSync(p,{withFileTypes:true})){
const q=path.join(p,item.name);if(item.isDirectory()){visit(q);continue;}
if(!item.isFile()||!q.endsWith('.js')||fs.statSync(q).size>20000000)continue;
const actual=fs.realpathSync(q);if(found.has(actual))continue;found.add(actual);
const s=fs.readFileSync(q,'utf8');scanned++;for(const k of signals)if(s.includes(k))hits[k]++;}};
visit(root);}
console.log(JSON.stringify({files_scanned:scanned,signals:hits}));
"""
def legacy(plan):
    result={}
    for role in ("director","audio"):
        n=plan["production_routes"][role]
        result[role]=m.json_exec(n,SOURCE_FACTS)
    n=plan["production_routes"]["web"]
    p=f.run(*f.D,"exec",n,"node","-e",WEB_FACTS,timeout=30,check=False)
    try:result["web"]=json.loads(p.stdout.decode().strip().splitlines()[-1]) if not p.returncode else {"status":"UNAVAILABLE"}
    except Exception:result["web"]={"status":"UNAVAILABLE"}
    say("LEGACY_TRANSLATION_CONTRACT_EVIDENCE="+json.dumps(result))
    return result

def main():
    if socket.gethostname().split(".")[0]!="desifaces-clean-os-20261110":raise SystemExit("PRODUCTION_HOST_REQUIRED")
    os.umask(0o077)
    plan=f.load(f.STAGE/"candidate-manifest.json");f.verify_live(plan)
    man=f.load(CURRENT/"inactive-release-manifest.json");final=f.load(CURRENT/"final-container-set.json")
    if man["activation_authorized"] or final["activation_authorized"] or man["production_database_container"]!=plan["production_db_container_id"] or len(final["targets"])!=29:
        raise RuntimeError("INACTIVE_FINAL_SET_IDENTITY_REQUIRED")
    cfgs={}
    for n,r in man["services"].items():
        filename=r["env_file"]
        if Path(filename).name!=filename:raise RuntimeError("INVALID_ENV_FILENAME")
        cfgs[n]=f.load(CURRENT/filename)
    done=storage(plan,cfgs)
    final["queue_age_evidence"]=queue_ages()
    final["ingress_recovery_evidence"]=nginx_files()
    final["legacy_translation_contract_evidence"]=legacy(plan)
    final["cloudflare_dns_observed"]={"web.desifaces.ai":{"type":"A","ip":"52.252.188.211","proxy":"DNS only"},
       "api.desifaces.ai":{"type":"A","ip":"52.252.188.211","proxy":"DNS only"}}
    blockers=[x for x in final["blockers"] if not x.startswith("CONFIG:")]
    out=Path(tempfile.mkdtemp(prefix="desifaces-final-infrastructure-closure-",dir=HOME))
    for n,r in man["services"].items():
        if n in done:r["remaining"]=[k for k in r["remaining"] if k!="AZURE_VIDEO_OUTPUT_CONTAINER"]
        name="df-web-prod" if n=="df-web-dev" else n
        final["targets"][name]["remaining"]=r["remaining"]
        blockers += ["CONFIG:"+n+":"+k for k in r["remaining"]]
        f.write(out/r["env_file"],cfgs[n])
    final["blockers"]=sorted(set(blockers));final["fusion_storage_proof"]=done
    f.write(out/"inactive-release-manifest.json",man);f.write(out/"final-container-set.json",final)
    f.verify_live(plan)
    say("FINAL_RECONCILED_MANIFEST="+str(out/"final-container-set.json"))
    say("REMAINING_RELEASE_BLOCKERS="+json.dumps(final["blockers"]))
    say("FINAL_CONTAINER_SET_COUNT=29")
    say("NEW_DOCKER_CONTAINERS_CREATED=0")
    say("LIVE_PRODUCTION_CONTAINERS_UNCHANGED=PASS")
    say("LIVE_DATABASE_MODIFIED=NO")
    say("STORAGE_MODIFIED=NO")
    say("PRODUCTION_DEPLOYMENT=NOT_STARTED")
if __name__=="__main__":main()
