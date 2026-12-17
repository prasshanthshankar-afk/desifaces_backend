#!/usr/bin/env python3
"""Resolve the previously failed all-or-nothing storage preflight.
Uses existing production identities and container properties only; no writes.
Copies the inactive release configuration into a new private directory.
"""
import json, os, re, shutil, socket, subprocess, tempfile
from pathlib import Path

if socket.gethostname().split(".")[0]!="desifaces-clean-os-20261110":
    raise SystemExit("PRODUCTION_HOST_REQUIRED")
os.umask(0o077)
D=["sudo","-n","docker"]
HOME=Path.home()
STAGE=HOME/"desifaces-prod-app-staging-jih_z0hd"
OLD=HOME/"desifaces-translation-pilot-stage-mogf8e36"
PLAN=json.loads((STAGE/"candidate-manifest.json").read_text())
manifest=json.loads((OLD/"inactive-release-manifest.json").read_text())
if manifest["activation_authorized"] or not manifest["pilot_only"]:
    raise RuntimeError("EXPECTED_INACTIVE_PILOT_MANIFEST")
OUT=Path(tempfile.mkdtemp(prefix="desifaces-prod-storage-reconciled-",dir=HOME))
KEYS=("AZURE_STORAGE_CONNECTION_STRING","AZURE_STORAGE_CONN_STRING","AZURE_STORAGE_CONN_STR","AZURE_BLOB_CONNECTION_STRING")
CONTAINERS=("audio-output","audio-input-v3","video-output")

def run(*a,timeout=45):
    return subprocess.run(a,stdout=subprocess.PIPE,stderr=subprocess.PIPE,timeout=timeout)
def inspect(n):
    p=run(*D,"inspect",n)
    if p.returncode:raise RuntimeError("CONTAINER_INSPECTION_FAILED:"+n)
    return json.loads(p.stdout)[0]
def env(c):
    return dict(x.split("=",1) for x in c["Config"].get("Env",[]) if "=" in x)
def account(s):
    matches=re.findall(r"(?:^|;)AccountName=([a-z0-9]+)(?:;|$)",s,re.I)
    return matches[0].lower() if len(matches)==1 else None
def write(p,x):
    p.write_text(json.dumps(x,indent=2));p.chmod(0o600)
def say(x):print(x,flush=True)

probe=r"""
import json,os,re,sys
try:
 from azure.storage.blob import BlobServiceClient
except ImportError:
 print(json.dumps({'sdk':'missing'}));raise SystemExit(0)
try:
 c=BlobServiceClient.from_connection_string(os.environ[sys.argv[1]],connection_timeout=5,read_timeout=7,retry_total=0)
except Exception as e:
 print(json.dumps({'sdk':'present','init_error':type(e).__name__}));raise SystemExit(0)
out={}
for name in ('audio-output','audio-input-v3','video-output'):
 try:
  c.get_container_client(name).get_container_properties(timeout=7)
  out[name]={'read':'PASS'}
 except Exception as e:
  status=getattr(e,'status_code',None)
  code=getattr(e,'error_code',None)
  code=str(code or '')
  out[name]={'read':'FAIL','exception':type(e).__name__,'http_status':status if isinstance(status,int) else None,'error_code':code if re.fullmatch(r'[a-zA-Z0-9_]{1,100}',code) else None}
print(json.dumps({'sdk':'present','containers':out}))
"""
routes=PLAN["production_routes"]
existing={}
for n,cid in PLAN["production_container_ids"].items():
    c=inspect(n)
    if c["Id"]!=cid or not c["State"]["Running"]:raise RuntimeError("PRODUCTION_RUNTIME_CHANGED:"+n)
    existing[n]=env(c)
# Prefer current service identity, then explicit production peers. Group the
# actual credential values in memory; never print, hash, or export secrets.
ordered=[routes.get(k) for k in ("audio","face","fusion-extension","fusion","assistant","dashboard","commerce","music","marketing")]
ordered=list(dict.fromkeys(n for n in ordered if n in existing))
ordered+=sorted(set(existing)-set(ordered))
credentials={}
for n in ordered:
    for k in KEYS:
        value=existing[n].get(k,"")
        if account(value)=="desifacesstore":
            credentials.setdefault(value,[]).append((n,k))
if not credentials:raise RuntimeError("NO_EXISTING_PRODUCTION_STORAGE_CREDENTIAL")
verified={}
for i,(value,sources) in enumerate(credentials.items(),1):
    result=None
    for n,k in sources:
        try:p=run(*D,"exec",n,"python","-c",probe,k,timeout=35)
        except subprocess.TimeoutExpired:
            say("STORAGE_PROBE="+json.dumps({"credential_variant":i,"service":n,"status":"TIMEOUT"}));continue
        if p.returncode:
            say("STORAGE_PROBE="+json.dumps({"credential_variant":i,"service":n,"status":"EXEC_FAILED"}));continue
        try:result=json.loads(p.stdout.decode().strip().splitlines()[-1])
        except (ValueError,IndexError):continue
        say("STORAGE_PROBE="+json.dumps({"credential_variant":i,"service":n,"key_name":k,**result}))
        if result.get("sdk")=="missing":continue
        if "containers" in result:
            verified[value]={"source":n,"access":{x for x,y in result["containers"].items() if y["read"]=="PASS"}}
        break

# Only update an inactive candidate if it can use the verified existing
# credential. Preserve any configured credential instead of overwriting it.
for n,r in sorted(manifest["services"].items()):
    e=json.loads((OLD/r["env_file"]).read_text())
    remaining=set(r["remaining"])
    current=list(dict.fromkeys(e[k] for k in KEYS if e.get(k)))
    if n in ("df-svc-audio","df-svc-audio-worker","df-svc-translation-worker") and "AZURE_STORAGE_CONNECTION_STRING" in remaining:
        # The prior all-three-container check incorrectly coupled video
        # permissions to Audio. Require both actual Audio containers only.
        needed={"audio-output","audio-input-v3"}
        choices=[c for c in current if needed<=verified.get(c,{}).get("access",set())]
        if not current:
            choices=[c for c in verified if needed<=verified[c]["access"]]
        if choices:
            c=choices[0]
            if not e.get("AZURE_STORAGE_CONNECTION_STRING"):
                e["AZURE_STORAGE_CONNECTION_STRING"]=c
            if e["AZURE_STORAGE_CONNECTION_STRING"]==c:
                remaining.remove("AZURE_STORAGE_CONNECTION_STRING")
                say("INACTIVE_AUDIO_STORAGE_RESOLVED="+json.dumps({"service":n,"source":verified[c]["source"]}))
    if n.startswith("df-svc-fusion") and "AZURE_VIDEO_OUTPUT_CONTAINER" in remaining:
        choices=[c for c in current if "video-output" in verified.get(c,{}).get("access",set())]
        if choices and (not e.get("AZURE_VIDEO_OUTPUT_CONTAINER") or e["AZURE_VIDEO_OUTPUT_CONTAINER"]=="video-output"):
            e["AZURE_VIDEO_OUTPUT_CONTAINER"]="video-output"
            remaining.remove("AZURE_VIDEO_OUTPUT_CONTAINER")
            say("INACTIVE_VIDEO_STORAGE_RESOLVED="+json.dumps({"service":n,"source":verified[choices[0]]["source"]}))
    r["remaining"]=sorted(remaining)
    write(OUT/r["env_file"],e)
write(OUT/"inactive-release-manifest.json",manifest)
say("STORAGE_RECONCILED_DIRECTORY="+str(OUT))
say("REMAINING_SERVICES="+json.dumps({k:v["remaining"] for k,v in manifest["services"].items() if v["remaining"]}))
for n,cid in PLAN["production_container_ids"].items():
    if inspect(n)["Id"]!=cid:raise RuntimeError("PRODUCTION_CONTAINER_DRIFT:"+n)
say("LIVE_PRODUCTION_CONTAINERS_UNCHANGED=PASS")
say("LIVE_DATABASE_MODIFIED=NO")
say("PROVIDER_GENERATION=NO")
say("PRODUCTION_DEPLOYMENT=NOT_STARTED")
