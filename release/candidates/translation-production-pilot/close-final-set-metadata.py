#!/usr/bin/env python3
"""Reconcile the already-frozen set in private files only. Never create or
start Docker containers, provision storage, mutate live env, or write to DB."""
import importlib.util
import json
import os
import re
import socket
import subprocess
import sys
import tempfile
from pathlib import Path

spec=importlib.util.spec_from_file_location("frozen",Path(__file__).with_name("finalize-production-container-set.py"))
f=importlib.util.module_from_spec(spec)
spec.loader.exec_module(f)
HOME=Path.home()
FROZEN=HOME/"desifaces-one-production-container-set-_w7xevb8"
SPECIAL={"COMMERCE_DEMO_HUMAN_IMAGE_URL","COMMERCE_DEMO_GARMENT_IMAGE_URL","DF_SAREE_QC_OVERLAY_ALPHA_MIN_MAX",f.COACH}
GARMENT="https://storage.googleapis.com/falserverless/catvton/tshirt.jpg"
CREDS=("AZURE_STORAGE_CONNECTION_STRING","DF_AZURE_STORAGE_CONNECTION_STRING","AZURE_STORAGE_CONN_STRING","AZURE_STORAGE_CONN_STR","AZURE_BLOB_CONNECTION_STRING")
VIDEO_KEYS=("AZURE_FINAL_VIDEO_CONTAINER","AZURE_VIDEO_OUTPUT_CONTAINER")
def say(x):print(x,flush=True)
def valid_demo_off(v):return isinstance(v,str) and v.strip().lower() in ("","0","false","off","no")
def safe_special(k,v,demo_mode=None):
    if not isinstance(v,str) or len(v)>8000 or "\x00" in v:return None
    if k==f.COACH:
        return json.dumps(json.loads(v),separators=(",",":")) if f.safe_coach(v) else None
    if k=="DF_SAREE_QC_OVERLAY_ALPHA_MIN_MAX":
        return v if (re.fullmatch(r"[0-9]{1,3}",v) and 0<=int(v)<=255) or f.safe(k,v) else None
    if k=="COMMERCE_DEMO_HUMAN_IMAGE_URL" and not v:
        return "" if valid_demo_off(demo_mode) else None
    if k=="COMMERCE_DEMO_GARMENT_IMAGE_URL" and v==GARMENT:return v
    return v if f.safe(k,v) else None

def revision(c):
    # Immutable image ID is always recorded. Accept only a full Git hash label.
    v=(c.get("Config",{}).get("Labels") or {}).get("org.opencontainers.image.revision","")
    return v if isinstance(v,str) and re.fullmatch(r"[0-9a-f]{40}",v) else None
def collect_dev():
    if socket.gethostname().split(".")[0]!="desifaces-dev":raise SystemExit("DEV_HOST_REQUIRED")
    out={"services":{}}
    for n in f.PENDING_ROLES:
        c=f.inspect(["docker"],n);e=f.env(c)
        vals={}
        for k in SPECIAL:
            if k not in e:continue
            v=safe_special(k,e[k],e.get("COMMERCE_DEMO_MODE"))
            if v is not None:vals[k]=v
        out["services"][n]={"image":c["Image"],"running":c["State"]["Running"],"safe_settings":vals,
            "demo_disabled":valid_demo_off(e.get("COMMERCE_DEMO_MODE"))}
    for n in ("df-web-dev","df-svc-assistant","df-svc-director","df-svc-audio"):
        try:
            c=f.inspect(["docker"],n)
            im=json.loads(f.run("docker","image","inspect",c["Image"]))[0]
            out["services"][n]={"image":c["Image"],"running":c["State"]["Running"],"revision":revision(im)}
        except Exception as x:out["services"][n]={"error":type(x).__name__}
    print(json.dumps(out))

# Resolve actual output authority via the existing production service only.
# Never print credentials, exception text, connection strings or URLs.
EXT_READ=r"""
import json,os,re,sys
from azure.storage.blob import BlobServiceClient
def name(v):
 return v if isinstance(v,str) and re.fullmatch(r'[a-z0-9][a-z0-9-]{1,61}[a-z0-9]',v) else None
keys=('AZURE_FINAL_VIDEO_CONTAINER','AZURE_VIDEO_OUTPUT_CONTAINER')
values={k:name(os.environ.get(k)) for k in keys}
try:
 from app.config import settings
 vals={k:name(getattr(settings,k,None)) for k in keys}
except Exception as e:
 vals={};error=type(e).__name__
 # Inspect only literal defaults from this live container's source if
 # settings validation failed. Never execute an application startup.
 try:
  import ast
  from pathlib import Path
  source=Path('/app/app/config.py')
  tree=ast.parse(source.read_text())
  for node in ast.walk(tree):
   if not isinstance(node,ast.AnnAssign) or not isinstance(node.target,ast.Name) or node.target.id not in keys:continue
   value=node.value
   if isinstance(value,ast.Call):
    field_default=next((kw.value for kw in value.keywords if kw.arg=='default'),None)
    value=field_default if field_default is not None else (value.args[0] if value.args else None)
   try:default=name(ast.literal_eval(value))
   except Exception:continue
   if default:
    k=node.target.id
    if k in vals and vals[k]!=default:raise ValueError('ambiguous_default')
    vals[k]=default
  vals={k:values[k] or vals.get(k) for k in keys}
 except Exception:vals={}
else:error=None
print(json.dumps({'explicit':values,'effective':vals,'settings_error':error}))
"""
PROBE=r"""
import json,os,sys
try:
 from azure.storage.blob import BlobServiceClient
 c=BlobServiceClient.from_connection_string(os.environ[sys.argv[1]],connection_timeout=5,read_timeout=8,retry_total=0)
 c.get_container_client(sys.argv[2]).get_container_properties(timeout=8)
 print(json.dumps({'read':'PASS','account':c.account_name if c.account_name=='desifacesstore' else 'UNEXPECTED_ACCOUNT'}))
except Exception as e:
 print(json.dumps({'read':'FAIL','exception':type(e).__name__,'http_status':getattr(e,'status_code',None)}))
"""
def json_exec(n,code,*args):
    p=f.run(*f.D,"exec",n,"python","-c",code,*args,timeout=30,check=False)
    if p.returncode:return {"error":"EXEC_FAILED","exit_code":p.returncode}
    try:return json.loads(p.stdout.decode().strip().splitlines()[-1])
    except Exception:return {"error":"INVALID_RESULT"}
def extension(plan,cfgs):
    n=plan["production_routes"]["fusion-extension"]
    old=f.env(f.inspect(f.D,n))
    actual=json_exec(n,EXT_READ)
    say("FUSION_EXTENSION_STORAGE_AUTHORITY="+json.dumps(actual))
    eff=actual.get("effective") or {};explicit=actual.get("explicit") or {}
    # For old deployments the two aliases may differ intentionally. Do not
    # normalize in that case, or substitute a guess for an absent authority.
    names={v for v in (*eff.values(),*explicit.values()) if v}
    if len(names)!=1:return {}
    final=next(iter(names))
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{1,61}[a-z0-9]",final):return {}
    keys=[k for k in CREDS if old.get(k)]
    if not keys or len({old[k] for k in keys})!=1:return {}
    cred=old[keys[0]]
    # Canonical key takes precedence, otherwise use the verified alias.
    key=keys[0]
    probe=json_exec(n,PROBE,key,final)
    say("FUSION_EXTENSION_EXISTING_OUTPUT_PROBE="+json.dumps(probe))
    if probe.get("read")!="PASS" or probe.get("account")!="desifacesstore":return {}
    results={}
    for name,e in cfgs.items():
        if not name.startswith("df-svc-fusion-extension"):continue
        if any(e.get(k) and e[k]!=cred for k in CREDS):continue
        if any(e.get(k) and e[k]!=final for k in VIDEO_KEYS):continue
        e["AZURE_STORAGE_CONNECTION_STRING"]=cred
        for k in VIDEO_KEYS:e[k]=final
        results[name]=final
    return results

def proc(*a,timeout=15):
    try:return subprocess.run(a,capture_output=True,timeout=timeout)
    except (OSError,subprocess.TimeoutExpired):return None

def ingress():
    # Inspect live socket owners and actual nginx master process. Do not print
    # raw process arguments, headers, full config, or any certificate keys.
    result={"atomic_ingress_switch_validated":False}
    p=proc("systemctl","show","nginx","-p","MainPID","--value")
    pid=p.stdout.decode().strip() if p and not p.returncode else ""
    result["nginx_pid_present"]=pid.isdigit() and int(pid)>0
    cmd=["sudo","-n","nginx","-T"]
    if result["nginx_pid_present"]:
        a=proc("sudo","-n","cat","/proc/"+pid+"/cmdline")
        if a and not a.returncode:
            text=a.stdout.decode(errors="replace").replace("\0"," ")
            for opt in ("-c","-p"):
                m=re.search(r"(?:^|\s)"+opt+r"\s+(/[A-Za-z0-9_./-]+)(?:\s|$)",text)
                if m and ".." not in Path(m.group(1)).parts:cmd.extend([opt,m.group(1)])
    p=proc(*cmd,timeout=25)
    result["nginx_config_read"]=bool(p and not p.returncode)
    if p and not p.returncode:
        raw=(p.stdout+p.stderr).decode(errors="replace")
        result["configured_desifaces_hosts"]=sorted(set(re.findall(r"\b(?:web|api|www)\.desifaces\.ai\b",raw)))
        result["mentions_web_port_13006"]=bool(re.search(r"\b13006\b",raw))
        result["proxy_directives_present"]=bool(re.search(r"\bproxy_pass\s+",raw))
        result["proxy_authorities"]=sorted(set(re.findall(r"proxy_pass\s+https?://([A-Za-z0-9_.:-]+)",raw)))
    p=proc("sudo","-n","ss","-ltnp")
    if p and not p.returncode:
        rows=[]
        for line in p.stdout.decode(errors="replace").splitlines():
            m=re.search(r"\s(?:\[.*?\]|[^\s]+):(80|443|13006)\s",line)
            if m:rows.append({"port":int(m.group(1)),"processes":sorted(set(re.findall(r'\("([A-Za-z0-9_-]+)"',line)))})
        result["listener_processes"]=rows
    p=proc("ps","-eo","comm=")
    if p and not p.returncode:
        names=p.stdout.decode(errors="replace").split()
        result["gateway_processes"]={n:names.count(n) for n in ("nginx","cloudflared","caddy","traefik","haproxy","socat","frpc","tailscaled","ssh") if n in names}
    probes={}
    for label,url,extra in [
        ("published_web","http://127.0.0.1:13006/auth/login",[]),
        ("nginx_http","http://127.0.0.1/auth/login",["-H","Host: web.desifaces.ai"]),
        ("nginx_https","https://web.desifaces.ai/auth/login",["--resolve","web.desifaces.ai:443:127.0.0.1"])]:
        p=proc("curl","--noproxy","*","-sS","-o","/dev/null","-w","%{http_code} %{content_type}","--max-time","7",*extra,url,timeout=10)
        if p:
            msg=p.stdout.decode().strip().split()
            probes[label]={"exit_code":p.returncode,"http_status":msg[0] if msg and re.fullmatch("[0-9]{3}",msg[0]) else "unknown",
                "html":len(msg)>1 and msg[1].startswith("text/html")}
    result["local_probes"]=probes
    say("INGRESS_AUTHORITY_EVIDENCE="+json.dumps(result))
    return result

QUEUE_SQL=r"""
BEGIN READ ONLY;
SET LOCAL statement_timeout='5s';
SELECT table_schema,table_name,column_name
FROM information_schema.columns
WHERE table_schema IN ('public','core')
 AND column_name IN ('status','state','job_status','run_status','queue_status')
 AND table_name ~* '(job|queue|workflow|stage|run|reservation|attempt|batch|schedule|outbox)'
ORDER BY table_schema,table_name,column_name;
ROLLBACK;
"""
def sql_query(sql):
    p=f.run(*f.D,"exec","-i","df-pg-recovery-stage","sh","-c",
        'psql -X -qAt -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$POSTGRES_DB"',data=sql.encode(),check=False,timeout=25)
    if p.returncode:raise RuntimeError("READONLY_QUERY_FAILED")
    return p.stdout.decode().splitlines()
def inventory_queues():
    rows=[];errors=[]
    for line in sql_query(QUEUE_SQL):
        names=line.split("|")
        if len(names)!=3 or not all(re.fullmatch("[a-z_][a-z0-9_]*",n) for n in names):continue
        schema,table,col=names
        q=f'BEGIN READ ONLY; SET LOCAL statement_timeout=\'4s\'; SELECT "{col}"::text,count(*) FROM "{schema}"."{table}" GROUP BY 1 ORDER BY 1; ROLLBACK;'
        try:
            counts={}
            for rec in sql_query(q):
                parts=rec.split("|")
                if len(parts)==2 and parts[1].isdigit() and re.fullmatch(r"[a-zA-Z0-9_-]{0,80}",parts[0]):
                    counts[parts[0] or "(null)"]=int(parts[1])
                else:counts["(unclassified)"]=counts.get("(unclassified)",0)+1
            rows.append({"table":schema+"."+table,"column":col,"counts":counts})
        except Exception as exc:errors.append({"table":schema+"."+table,"column":col,"error":type(exc).__name__})
    result={"status_inventory":rows,"errors":errors,"all_worker_queues_drained":False}
    # Each job family has different terminal state semantics. Inventory is
    # evidence only; it must not assert lease/queue ownership or drain.
    say("QUEUE_STATUS_INVENTORY="+json.dumps(result))
    return result

def live_provenance(plan):
    rows={}
    for role in ("web","director","audio","assistant"):
        n=plan["production_routes"].get(role)
        if not n:continue
        try:
            c=f.inspect(f.D,n);im=json.loads(f.run(*f.D,"image","inspect",c["Image"]))[0]
            rows[role]={"container":n,"image":c["Image"],"revision":revision(im)}
        except Exception as e:rows[role]={"exception":type(e).__name__}
    say("EXISTING_PRODUCTION_SOURCE_PROVENANCE="+json.dumps(rows))
    return rows

def main():
    if socket.gethostname().split(".")[0]!="desifaces-clean-os-20261110":raise SystemExit("PRODUCTION_HOST_REQUIRED")
    if len(sys.argv)!=2:raise SystemExit("DEV_EVIDENCE_REQUIRED")
    os.umask(0o077)
    plan=f.load(f.STAGE/"candidate-manifest.json");f.verify_live(plan)
    man=f.load(FROZEN/"inactive-release-manifest.json");target=f.load(FROZEN/"final-container-set.json")
    if man["activation_authorized"] or target["activation_authorized"]:raise RuntimeError("INACTIVE_ONLY")
    if man["production_database_container"]!=plan["production_db_container_id"]:raise RuntimeError("DATABASE_IDENTITY_MISMATCH")
    if len(target["targets"])!=29:raise RuntimeError("FROZEN_SET_COUNT_CHANGED")
    dev=f.load(Path(sys.argv[1]));cfgs={n:f.load(FROZEN/r["env_file"]) for n,r in man["services"].items()}
    runtime=f.load(f.SOURCE/"source-evidence.json")["runtime"]
    old_commerce=f.env(f.inspect(f.D,plan["production_routes"]["commerce"]))
    for n,d in dev["services"].items():
        if n not in f.PENDING_ROLES or not d.get("running") or d.get("image")!=runtime[n]["image"]:continue
        record=man["services"][n];e=cfgs[n];pending=set(record["remaining"])
        for k,raw in d["safe_settings"].items():
            if k not in pending or k not in SPECIAL:continue
            v=safe_special(k,raw,"false" if d.get("demo_disabled") is True else None)
            if v is None:continue
            if k=="COMMERCE_DEMO_HUMAN_IMAGE_URL" and not v:
                if not (d.get("demo_disabled") is True and valid_demo_off(old_commerce.get("COMMERCE_DEMO_MODE","")) and valid_demo_off(e.get("COMMERCE_DEMO_MODE",""))):continue
            if k in old_commerce and n.startswith("df-svc-commerce") and old_commerce[k] and old_commerce[k]!=v:continue
            if e.get(k) and e[k]!=v:continue
            e[k]=v;pending.discard(k)
            say("INACTIVE_CONFIG_RECONCILED="+json.dumps({"service":n,"key":k}))
        record["remaining"]=sorted(pending)
    for n,container in extension(plan,cfgs).items():
        r=man["services"][n];r["remaining"]=[k for k in r["remaining"] if k!="AZURE_VIDEO_OUTPUT_CONTAINER"]
        say("EXISTING_FUSION_OUTPUT_PRESERVED="+json.dumps({"service":n,"container":container}))
    route=ingress();queues=inventory_queues();provenance=live_provenance(plan)
    # Save the approved policy, not an assertion that frontend compatibility
    # is already implemented or that production has been enabled.
    policy={"default":"existing_production_translation",
        "unified_translation":"authenticated_approved_pilot_only",
        "frontend_capability_and_legacy_compatibility":"NOT_CERTIFIED"}
    target["translation_policy"]=policy;target["ingress"]=route;target["queue_inventory"]=queues
    target["existing_production_source_provenance"]=provenance
    target["current_dev_source_provenance"]={n:d for n,d in dev["services"].items() if n not in f.PENDING_ROLES}
    blockers=[x for x in target["blockers"] if not x.startswith("CONFIG:")]
    out=Path(tempfile.mkdtemp(prefix="desifaces-final-set-reconciled-",dir=HOME))
    for name,r in man["services"].items():
        final="df-web-prod" if name=="df-web-dev" else name
        target["targets"][final]["remaining"]=r["remaining"]
        blockers+=["CONFIG:"+name+":"+k for k in r["remaining"]]
        # Env filename originates from the frozen manifest; reject traversal.
        filename=r["env_file"]
        if Path(filename).name!=filename:raise RuntimeError("INVALID_ENV_FILENAME")
        f.write(out/filename,cfgs[name])
    target["blockers"]=sorted(set(blockers))
    man["translation_policy"]=policy
    f.write(out/"inactive-release-manifest.json",man)
    f.write(out/"final-container-set.json",target)
    f.verify_live(plan)
    say("FINAL_CONTAINER_SET_COUNT="+str(len(target["targets"])))
    say("FINAL_RECONCILED_MANIFEST="+str(out/"final-container-set.json"))
    say("REMAINING_RELEASE_BLOCKERS="+json.dumps(target["blockers"]))
    say("NEW_DOCKER_CONTAINERS_CREATED=0")
    say("LIVE_PRODUCTION_CONTAINERS_UNCHANGED=PASS")
    say("LIVE_DATABASE_MODIFIED=NO")
    say("STORAGE_MODIFIED=NO")
    say("PRODUCTION_DEPLOYMENT=NOT_STARTED")
if __name__=="__main__":
    if sys.argv[1:]==["--collect-dev"]:collect_dev()
    else:main()
