#!/usr/bin/env python3
"""Close remaining inactive configuration gaps from existing PROD values
or proven identical/default runtime behavior. No live database or traffic changes.
"""
import ast, json, os, re, socket, subprocess, sys, tempfile
from pathlib import Path
from urllib.parse import urlsplit

if socket.gethostname().split(".")[0]!="desifaces-clean-os-20261110":
    raise SystemExit("PRODUCTION_HOST_REQUIRED")
os.umask(0o077)
HOME=Path.home()
D=["sudo","-n","docker"]
STAGE=HOME/"desifaces-prod-app-staging-jih_z0hd"
IN=HOME/"desifaces-prod-pilot-prerequisites-ia9_7sj_"
SOURCE=STAGE/"source-parity-9a7p17ry"
OUT=Path(tempfile.mkdtemp(prefix="desifaces-final-release-config-",dir=HOME))
PLAN=json.loads((STAGE/"candidate-manifest.json").read_text())
MAN=json.loads((IN/"inactive-release-manifest.json").read_text())
ROUTES=PLAN["production_routes"]
if MAN["activation_authorized"] or not MAN["pilot_only"]:raise RuntimeError("INACTIVE_PILOT_REQUIRED")

def say(x):print(x,flush=True)
def proc(*a,timeout=60):return subprocess.run(a,capture_output=True,timeout=timeout)
def run(*a,timeout=60):
    p=proc(*a,timeout=timeout)
    if p.returncode:raise RuntimeError("COMMAND_FAILED:"+a[0]+":"+str(p.returncode))
    return p.stdout
def inspect(n):return json.loads(run(*D,"inspect",n))[0]
def env(c):return dict(x.split("=",1) for x in c["Config"].get("Env",[]) if "=" in x)
def write(p,v):p.write_text(json.dumps(v,indent=2));p.chmod(0o600)
def verify_originals():
    for n,cid in PLAN["production_container_ids"].items():
        c=inspect(n)
        if c["Id"]!=cid or not c["State"]["Running"]:raise RuntimeError("PRODUCTION_RUNTIME_DRIFT:"+n)
    c=inspect("df-pg-recovery-stage")
    if c["Id"]!=PLAN["production_db_container_id"] or not any(m.get("Name")=="desifaces-recovery-pg16-stage" for m in c.get("Mounts",[])):
        raise RuntimeError("PRODUCTION_DATABASE_DRIFT")

# Read only literal env defaults from actual source inside the immutable image or
# live runtime. A missing or ambiguous default is never guessed.
SCAN=r"""
import ast,json,sys
from pathlib import Path
keys=set(json.loads(sys.argv[1]));out={k:[] for k in keys};hits={k:0 for k in keys}
def val(n):
 try:
  v=ast.literal_eval(n)
  if isinstance(v,(str,int,float,bool)) or v is None:return True,v
 except Exception:pass
 return False,None
def getkey(n):
 if isinstance(n,ast.Call) and isinstance(n.func,ast.Attribute) and n.func.attr in ('getenv','get') and n.args:
  ok,a=val(n.args[0])
  if ok and isinstance(a,str) and a in keys:
   col=ast.unparse(n.func.value)
   if col in ('os','os.environ','environ'):return a
 return None
def add(k,n):
 ok,v=val(n)
 if ok and v not in out[k]:out[k].append(v)
root=Path('/app/app')
for p in root.rglob('*.py'):
 if '__pycache__' in p.parts:continue
 try:
  raw=p.read_text(); relevant=[k for k in keys if k in raw]
  if not relevant:continue
  t=ast.parse(raw)
 except Exception:continue
 for k in relevant:hits[k]+=1
 for n in ast.walk(t):
  k=getkey(n)
  if k and len(n.args)>1:add(k,n.args[1])
  if isinstance(n,ast.BoolOp) and isinstance(n.op,ast.Or):
   for a,b in zip(n.values,n.values[1:]):
    k=getkey(a)
    if k:add(k,b)
  if isinstance(n,ast.AnnAssign) and isinstance(n.target,ast.Name) and n.target.id in keys and n.value is not None:
   add(n.target.id,n.value)
   if isinstance(n.value,ast.Call) and isinstance(n.value.func,ast.Name) and n.value.func.id=='Field':
    if n.value.args:add(n.target.id,n.value.args[0])
    for kw in n.value.keywords:
     if kw.arg=='default':add(n.target.id,kw.value)
print(json.dumps({'defaults':out,'hits':hits}))
"""
def scan(n,keys,image=False):
    args=([*D,"run","--rm","--pull=never","--network","none","--read-only","--tmpfs","/tmp","--cpus","0.25","--memory","256m","--pids-limit","64","--entrypoint","python",n]
          if image else [*D,"exec",n,"python"])
    p=proc(*args,"-c",SCAN,json.dumps(sorted(keys)),timeout=90)
    if p.returncode:return {"defaults":{},"hits":{}}
    try:return json.loads(p.stdout.decode().strip().splitlines()[-1])
    except Exception:return {"defaults":{},"hits":{}}

def family(n):
    for role in sorted(ROUTES,key=len,reverse=True):
        if n=="df-svc-"+role or n.startswith("df-svc-"+role+"-"):return role
    return None

def canonical_values(c):
    return {k:v for k,v in c.items() if k in ("AZURE_STORAGE_CONNECTION_STRING","DF_AZURE_STORAGE_CONNECTION_STRING","AZURE_STORAGE_CONN_STRING","AZURE_STORAGE_CONN_STR","AZURE_BLOB_CONNECTION_STRING") and v}
def account(v):
    m=re.search(r"(?:^|;)AccountName=([a-z0-9]+)(?:;|$)",v,re.I)
    return m.group(1).lower() if m else None
PROBE=r"""
import os,sys,json
from azure.storage.blob import BlobServiceClient
c=BlobServiceClient.from_connection_string(os.environ[sys.argv[1]],connection_timeout=5,read_timeout=8,retry_total=0)
assert c.account_name=='desifacesstore'
p=c.get_container_client('video-output').get_container_properties(timeout=8)
print('VIDEO_OUTPUT_PROPERTY=PASS')
"""
def verify_storage(v,live):
    if account(v)!="desifacesstore":return False
    for n,e in live.items():
        for k,val in canonical_values(e).items():
            if val!=v:continue
            try:
                p=proc(*D,"exec",n,"python","-c",PROBE,k,timeout=25)
                if not p.returncode and b"VIDEO_OUTPUT_PROPERTY=PASS" in p.stdout:return True
            except subprocess.TimeoutExpired:pass
    return False

def safe_value(k,v):
    if v is None:return False
    if isinstance(v,bool):return True
    if isinstance(v,(int,float)):return True
    if not isinstance(v,str) or not v or len(v)>250 or any(ch in v for ch in "\n\r\x00"):return False
    if re.search(r"token|secret|password|api[_-]?key",v,re.I):return False
    # Only preserve existing documented pricing scalar/path defaults.
    if k.startswith("COMMERCE_CREDIT"):return bool(re.fullmatch(r"[0-9]+(?:\.[0-9]+)?",v))
    if k=="HEYGEN_SUBMIT_PATH":return bool(re.fullmatch(r"/[A-Za-z0-9/_-]+",v))
    return False

def locate_google_play():
    # Only exact credential filenames under approved production directories.
    # Do not print values or inspect arbitrary keys.
    candidates=set()
    supplied=os.getenv("DF_EXISTING_GOOGLE_PLAY_CREDENTIAL_PATH","")
    if supplied:
        p=Path(supplied).expanduser()
        if p.is_absolute() and p.is_file():candidates.add(p)
    for root in (Path("/opt/desifaces"),HOME/"workspace/desifaces-runtime",HOME/".config/desifaces",HOME/"secrets"):
        if not root.is_dir():continue
        for base,dirs,files in os.walk(root,followlinks=False):
            depth=len(Path(base).relative_to(root).parts)
            dirs[:]=[d for d in dirs if d not in (".git","node_modules","__pycache__",".venv","venv","logs","backups") and depth<4]
            for f in files:
                if f in ("google_play_service_account.json","google-play-service-account.json","google_play_credentials.json"):
                    p=Path(base)/f
                    if not p.is_symlink():candidates.add(p)
    valid=[]
    for p in candidates:
        try:
            if p.stat().st_size>100000:continue
            a=json.loads(p.read_text())
            if a.get("type")=="service_account" and a.get("project_id") and a.get("client_email") and a.get("private_key") and a.get("token_uri")=="https://oauth2.googleapis.com/token":
                valid.append(p)
        except Exception:pass
    say("GOOGLE_PLAY_PRODUCTION_CREDENTIAL_CANDIDATES="+str(len(valid)))
    # An operator-specified existing production path is authoritative; never
    # promote a credential merely because its filename resembles Google Play.
    if supplied and len([p for p in valid if p==Path(supplied).expanduser()])==1:
        return str(Path(supplied).expanduser())
    return None

def ingress():
    result={}
    for cmd in (["sudo","-n","nginx","-T"],["nginx","-T"]):
        try:p=proc(*cmd,timeout=15)
        except (FileNotFoundError,subprocess.TimeoutExpired):continue
        if p.returncode:continue
        data=(p.stdout+p.stderr).decode(errors="replace")
        hosts=sorted(set(re.findall(r"\b(?:web|api)\.desifaces\.ai\b",data)))
        targets=[]
        for m in re.finditer(r"proxy_pass\s+(https?://[A-Za-z0-9_.:-]+)",data):
            u=urlsplit(m.group(1))
            targets.append({"host":u.hostname,"port":u.port})
        result={"nginx_effective_config_read":True,"public_hostnames":hosts,"upstream_authorities":targets}
        break
    if not result:result={"nginx_effective_config_read":False}
    result["atomic_ingress_switch_validated"]=False
    # A readable nginx configuration is not proof of cutover/reload authority.
    say("INGRESS_FINAL_EVIDENCE="+json.dumps(result))
    return result

def main():
    verify_originals()
    say("FINAL_CONFIG_DIRECTORY="+str(OUT))
    live={n:env(inspect(n)) for n in PLAN["production_container_ids"]}
    google=locate_google_play()
    for n,r in sorted(MAN["services"].items()):
        e=json.loads((IN/r["env_file"]).read_text());pending=set(r["remaining"])
        role=family(n)
        prod=ROUTES.get(role)
        if prod and pending:
            old=live[prod]
            for k in list(pending):
                if k in old and old[k].strip() and not re.search(r"SECRET|CREDENTIAL|BEARER|TOKEN|KEY",k,re.I):
                    if not e.get(k):e[k]=old[k]
                    if e[k]==old[k]:pending.discard(k)
            if "AZURE_VIDEO_OUTPUT_CONTAINER" in pending and role=="fusion-extension":
                # This service consumes the canonical key only; its exact
                # settings default final/video output to video-output.
                value=e.get("AZURE_STORAGE_CONNECTION_STRING")
                if not value and not canonical_values(e):
                    value=live[ROUTES["face"]].get("AZURE_STORAGE_CONNECTION_STRING")
                if value and verify_storage(value,live) and e.get("AZURE_FINAL_VIDEO_CONTAINER","video-output")=="video-output" and e.get("AZURE_VIDEO_OUTPUT_CONTAINER","video-output")=="video-output":
                    e["AZURE_STORAGE_CONNECTION_STRING"]=value
                    e["AZURE_VIDEO_OUTPUT_CONTAINER"]="video-output";pending.discard("AZURE_VIDEO_OUTPUT_CONTAINER")
            keys={k for k in pending if k not in ("GOOGLE_PLAY_PRODUCTION_CREDENTIAL_REVIEW","DF_STUDIO_COACH_REFRESH_CONTEXTS_JSON","AZURE_VIDEO_OUTPUT_CONTAINER")}
            if keys and n.startswith(("df-svc-commerce","df-svc-fusion")):
                a=scan(prod,keys);b=scan(r["image"],keys,True)
                for k in keys:
                    old_default=a["defaults"].get(k,[]);new_default=b["defaults"].get(k,[])
                    # Explicit, unambiguous, equal defaults do not need env.
                    if len(old_default)==len(new_default)==1 and old_default[0] is not None and old_default==new_default:
                        pending.discard(k)
                        say("RUNTIME_DEFAULT_PARITY="+json.dumps({"service":n,"key":k,"status":"MATCH"}))
                    # Preserve an existing pricing scalar/path default exactly
                    # rather than adopt a changed DEV default.
                    elif len(old_default)==len(new_default)==1 and safe_value(k,old_default[0]) and (k.startswith("COMMERCE_CREDIT") or k=="HEYGEN_SUBMIT_PATH") and not e.get(k):
                        e[k]=str(old_default[0]);pending.discard(k)
                        say("EXISTING_PRODUCTION_DEFAULT_PINNED="+json.dumps({"service":n,"key":k}))
        if n=="df-svc-pricing" and google:
            # Record only the verified path for later mounting. Do not
            # assume account authorization or change payment settings.
            r["production_google_play_credential_path"]=google
            pending.discard("GOOGLE_PLAY_PRODUCTION_CREDENTIAL_REVIEW")
            pending.add("GOOGLE_PLAY_PROVIDER_AUTHORIZATION_TEST")
        r["remaining"]=sorted(pending)
        write(OUT/r["env_file"],e)
        say("FINAL_INACTIVE_CONFIGURATION="+json.dumps({"service":n,"remaining":r["remaining"]}))
    MAN["ingress_evidence"]=ingress()
    MAN["activation_authorized"]=False
    write(OUT/"inactive-release-manifest.json",MAN)
    verify_originals()
    say("FINAL_CONFIG_MANIFEST="+str(OUT/"inactive-release-manifest.json"))
    say("LIVE_ENVIRONMENT_MODIFIED=NO")
    say("LIVE_DATABASE_MODIFIED=NO")
    say("PRODUCTION_DEPLOYMENT=NOT_STARTED")
if __name__=="__main__":main()
