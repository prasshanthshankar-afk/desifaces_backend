#!/usr/bin/env python3
"""Stage pinned source archives, exact shared source and runtime contract evidence.
Never deploy, modify a DB, or transfer development credentials/data.
"""
import hashlib
import io
import json
import os
from pathlib import Path, PurePosixPath
import re
import socket
import subprocess
import sys
import tarfile
import tempfile

BACKEND="f0e0cf937bf059be7121cd922993d063897227ce"
WEB="ecef480a40e56fd0975d901803ceefe20af14e30"
BACKEND_REPO=Path.home()/"desifaces-releases/git-consolidation-20261209"
WEB_REPO=Path.home()/"workspace/desifaces-web"
SHARED=Path.home()/"workspace/desifaces-runtime/services/shared"
INPUT=Path.home()/"desifaces-prod-migration-input-0ALGPh5f"
STAGE=Path.home()/"desifaces-prod-app-staging-jih_z0hd"
EXCLUDED_DIRS={".git",".venv","venv","node_modules","__pycache__",".pytest_cache",
                ".mypy_cache",".ruff_cache",".next",".turbo","coverage","dist","build",
                ".cache","logs","backups"}
SECRET_NAME=re.compile(r"(^\.env(?:\.|$)|credentials(?:\.json|\.ya?ml|\.txt|$)|service.account.*\.json$|private.key|^secrets?$|^id_(?:rsa|ed25519)|\.(?:pem|key|p12|pfx|jks|sqlite|sqlite3|dump|log)$)",re.I)
SECRET_CONTENT=re.compile(rb"-----BEGIN (?:RSA |EC |OPENSSH |DSA )?PRIVATE KEY-----|(?:gh[pousr]_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{40,}|sk-(?:proj-)?[A-Za-z0-9_-]{35,}|AKIA[A-Z0-9]{16})")
SOURCE_EXT={".py",".pyi",".js",".jsx",".ts",".tsx",".mjs",".cjs",".json",".sql",".yml",".yaml",
            ".toml",".ini",".cfg",".txt",".md",".sh",".css",".scss",".html",".svg",".xml",
            ".csv",".j2",".jinja",".jinja2",".lock",".png",".jpg",".jpeg",".webp",".ico",".woff",".woff2",".ttf",".otf"}
SPECIAL={"Dockerfile","Makefile","LICENSE","NOTICE","Procfile","Gemfile","Pipfile",".dockerignore",".gitignore"}
def run(*a,data=None):
    p=subprocess.run(a,input=data,stdout=subprocess.PIPE,stderr=subprocess.PIPE)
    if p.returncode:raise RuntimeError("COMMAND_FAILED:"+a[0]+":"+str(p.returncode))
    return p.stdout
def inspect(d,n):return json.loads(run(*d,"inspect",n))[0]
def sha(b):return hashlib.sha256(b).hexdigest()
def gitsha(b):return hashlib.sha1(b"blob "+str(len(b)).encode()+b"\0"+b).hexdigest()
def git(repo,*a):return run("git","-C",str(repo),*a)
def validate_path(path):
    p=PurePosixPath(path)
    return not p.is_absolute() and ".." not in p.parts and bool(p.parts) and "\x00" not in path
def allowed(path,size):
    p=PurePosixPath(path)
    if not validate_path(path):return False
    if any(x in EXCLUDED_DIRS or SECRET_NAME.search(x) for x in p.parts):return False
    if size>25*1024*1024:return False
    if p.suffix.lower() in SOURCE_EXT or p.name in SPECIAL or p.name.startswith("Dockerfile."):return True
    return False
def tree(repo,revision,prefix=None):
    a=["ls-tree","-r","-l","-z",revision]
    if prefix:a.extend(["--",prefix])
    out={}
    for row in git(repo,*a).split(b"\0"):
        if not row:continue
        meta,path=row.split(b"\t",1)
        mode,kind,oid,size=meta.decode().split()
        path=path.decode()
        if kind=="blob" and mode in ("100644","100755"):out[path]=(oid,int(size),mode)
    return out
def add(tf,path,data,mode=0o644):
    if not validate_path(path):raise RuntimeError("INVALID_ARCHIVE_PATH")
    i=tarfile.TarInfo(path);i.size=len(data);i.mode=mode;i.mtime=0
    tf.addfile(i,io.BytesIO(data))
def pack_repo(tf,repo,revision,root,all_files):
    if git(repo,"rev-parse",revision+"^{commit}").decode().strip()!=revision:raise RuntimeError("GIT_REVISION_MISMATCH")
    entries=tree(repo,revision); excluded=[];count=0
    p=subprocess.Popen(["git","-C",str(repo),"cat-file","--batch"],stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.DEVNULL)
    try:
        for path,(oid,size,mode) in entries.items():
            if not allowed(path,size):
                excluded.append(path);continue
            p.stdin.write((oid+"\n").encode());p.stdin.flush()
            h=p.stdout.readline().decode().strip().split()
            if len(h)!=3 or h[0]!=oid or h[1]!="blob" or int(h[2])!=size:raise RuntimeError("GIT_BLOB_READ_FAILED")
            b=p.stdout.read(size)
            if p.stdout.read(1)!=b"\n" or gitsha(b)!=oid:raise RuntimeError("GIT_BLOB_HASH_MISMATCH")
            if SECRET_CONTENT.search(b):
                excluded.append(path);continue
            dest=root+"/"+path;add(tf,dest,b,0o755 if mode=="100755" else 0o644)
            all_files[dest]=sha(b);count+=1
    finally:
        p.stdin.close()
        p.stdout.close()
        if p.wait()!=0:raise RuntimeError("GIT_CAT_FILE_FAILED")
    return entries,{"revision":revision,"source_files":count,"excluded_count":len(excluded),
                   "excluded_paths":excluded}
def pack_shared(tf,backend,files):
    if not SHARED.is_dir():raise RuntimeError("DEV_SHARED_SOURCE_MISSING")
    actual={};omitted=[];guard_hits=[]
    paths=[]
    for root,dirs,names in os.walk(SHARED):
        dirs[:]=sorted(x for x in dirs if x not in EXCLUDED_DIRS and not SECRET_NAME.search(x) and not (Path(root)/x).is_symlink())
        paths.extend(Path(root)/n for n in sorted(names))
    for path in sorted(paths):
        rel=path.relative_to(SHARED).as_posix()
        if path.is_symlink() or not path.is_file() or not allowed(rel,path.stat().st_size):
            omitted.append(rel);continue
        b=path.read_bytes()
        if SECRET_CONTENT.search(b):omitted.append(rel);continue
        dest="effective-shared/"+rel;add(tf,dest,b,0o755 if path.stat().st_mode & 0o111 else 0o644)
        files[dest]=sha(b);actual[rel]=gitsha(b)
        if path.suffix==".py":
            for i,line in enumerate(b.decode(errors="ignore").splitlines(),1):
                if any(k in line for k in ("DF_RUNTIME_ENV","DF_DEV_PROVIDER_TRANSLATION_ENABLED","DF_UNIFIED_TRANSLATION_ENGINE_ENABLED")):
                    guard_hits.append({"file":rel,"line":i})
    expected={p.removeprefix("services/shared/"):oid for p,(oid,size,_) in backend.items()
              if p.startswith("services/shared/") and allowed(p,size)}
    changed=sorted(k for k in set(actual)&set(expected) if actual[k]!=expected[k])
    extra=sorted(set(actual)-set(expected));missing=sorted(set(expected)-set(actual))
    return {"files":len(actual),"changed_from_pinned_git":changed,"runtime_only":extra,
            "missing_from_runtime":missing,"excluded_count":len(omitted),"excluded_paths":omitted,
            "feature_guard_locations":guard_hits}
SCAN=r"""
import hashlib,json,sys
from pathlib import Path
expected=json.load(sys.stdin)
bad=[];ok=0
for path,oid in expected.items():
    p=Path('/app/app')/path
    if not p.is_file():bad.append([path,'missing']);continue
    b=p.read_bytes()
    h=hashlib.sha1(b'blob '+str(len(b)).encode()+b'\0'+b).hexdigest()
    if h==oid:ok+=1
    else:bad.append([path,'different'])
print(json.dumps({'matched':ok,'mismatches':bad,'expected':len(expected)}))
"""
def env(c):return dict(x.split("=",1) for x in c["Config"].get("Env") or [] if "=" in x)
def safe_command(c,im):
    cfg=c["Config"];base=im["Config"]
    result={}
    # Never export literal secrets embedded in custom commands or probes.
    e=env(c)
    sensitive=[v for k,v in e.items() if re.search(r"SECRET|PASS|TOKEN|CREDENTIAL|KEY|DSN|CONNECTION_STRING",k,re.I) and len(v)>=8]
    for k in ("Cmd","Entrypoint","Healthcheck"):
        x=cfg.get(k);b=base.get(k)
        if x==b:result[k]={"image_default":True};continue
        raw=json.dumps(x)
        if any(v in raw for v in sensitive) or SECRET_CONTENT.search(raw.encode()) or re.search(r"--(?:password|token|secret|api-key)(?:=|\s)",raw,re.I):
            result[k]={"review":True,"sha256":sha(raw.encode())}
        else:result[k]={"override":x}
    return result
def service_name(n):
    if not n.startswith("df-svc-"):return None
    x=n.removeprefix("df-svc-")
    for service in ("fusion-extension","pricing","dashboard","director","commerce","marketing","music","audio","face","fusion","core"):
        if x==service or x.startswith(service+"-"):return service
    return None
def runtime(backend):
    result={}
    for n in sorted(run("docker","ps","--format","{{.Names}}").decode().splitlines()):
        if n!="df-web-dev" and not n.startswith("df-svc-"):continue
        c=inspect(["docker"],n);im=json.loads(run("docker","image","inspect",c["Image"]))[0]
        cfg=c["Config"];hc=c["HostConfig"];e=env(c)
        svc=service_name(n);prefix="services/svc-"+svc+"/app/app/" if svc else ""
        expected={p.removeprefix(prefix):oid for p,(oid,_,_) in backend.items()
                  if prefix and p.startswith(prefix) and p.endswith(".py") and "__pycache__" not in p}
        parity={"status":"NOT_APPLICABLE","expected":0}
        if expected:
            try:
                parity=json.loads(run("docker","exec","-i",n,"python","-c",SCAN,data=json.dumps(expected).encode()))
                parity["status"]="PASS" if not parity["mismatches"] else "REVIEW"
            except (RuntimeError,ValueError):parity={"status":"UNVERIFIED","expected":len(expected)}
        diff=run("docker","diff",n).decode(errors="replace").splitlines()
        changed=[line for line in diff if re.search(r"\s/(app|repo)/",line) and re.search(r"\.(py|js|ts|tsx|mjs|cjs|sql|json)$",line)
                 and not any(x in line for x in ("/__pycache__/","/node_modules/","/.next/cache/","/.venv/"))]
        result[n]={"image":c["Image"],"container_id":c["Id"],"image_revision":(im["Config"].get("Labels") or {}).get("org.opencontainers.image.revision"),
                   "source_parity":parity,"writable_code_diffs":changed,"command":safe_command(c,im),
                   "working_dir":cfg.get("WorkingDir"),"user":cfg.get("User"),
                   "ports":sorted((cfg.get("ExposedPorts") or {}).keys()),"port_bindings":hc.get("PortBindings"),
                   "device_requests":hc.get("DeviceRequests"),"devices":hc.get("Devices"),
                   "init":hc.get("Init"),"shm_size":hc.get("ShmSize"),"read_only_rootfs":hc.get("ReadonlyRootfs"),
                   "cap_add":hc.get("CapAdd"),"cap_drop":hc.get("CapDrop"),"security_opt":hc.get("SecurityOpt"),
                   "restart_policy":hc.get("RestartPolicy"),"stop_signal":cfg.get("StopSignal"),
                   "mounts":[{"type":m["Type"],"target":m["Destination"],"source":m.get("Source"),"rw":m.get("RW")} for m in c.get("Mounts",[])],
                   "runtime_mode":e.get("DF_RUNTIME_ENV") if e.get("DF_RUNTIME_ENV") in ("dev","development","prod","production","staging","test") else None}
        print("RUNTIME_SOURCE="+json.dumps({"service":n,"status":parity["status"],"expected":parity.get("expected",0),
              "matched":parity.get("matched",0),"mismatch_count":len(parity.get("mismatches",[])),
              "writable_code_diff_count":len(changed),"image_revision":result[n]["image_revision"]}),flush=True)
    return result
def dev():
    if socket.gethostname().split(".")[0]!="desifaces-dev":raise RuntimeError("DEV_REQUIRED")
    out=Path(tempfile.mkdtemp(prefix="desifaces-certified-source-",dir=Path.home()))
    bundle=out/"certified-source.tar.gz";files={}
    with tarfile.open(bundle,"w:gz",compresslevel=1) as tf:
        backend,binfo=pack_repo(tf,BACKEND_REPO,BACKEND,"backend",files)
        _,winfo=pack_repo(tf,WEB_REPO,WEB,"web",files)
        shared=pack_shared(tf,backend,files)
        rt=runtime(backend)
        evidence={"backend":binfo,"web":winfo,"shared":shared,"runtime":rt,"file_hashes":files}
        add(tf,"source-evidence.json",json.dumps(evidence,indent=2).encode(),0o600)
    print("BACKEND_SOURCE_FILES="+str(binfo["source_files"]))
    print("WEB_SOURCE_FILES="+str(winfo["source_files"]))
    print("SHARED_SOURCE="+json.dumps({k:v for k,v in shared.items() if k!="excluded_paths"}))
    print("SOURCE_BUNDLE_SHA256="+sha(bundle.read_bytes()))
    print("SOURCE_BUNDLE="+str(bundle))
def prod(bundle,expected_sha):
    if socket.gethostname().split(".")[0]!="desifaces-clean-os-20261110":raise RuntimeError("PRODUCTION_REQUIRED")
    d=["sudo","-n","docker"];bundle=Path(bundle)
    if sha(bundle.read_bytes())!=expected_sha:raise RuntimeError("SOURCE_BUNDLE_HASH_MISMATCH")
    base=json.loads((INPUT/"dev-release-manifest.json").read_text())["services"]
    plan=json.loads((STAGE/"candidate-manifest.json").read_text())
    for n,cid in plan["production_container_ids"].items():
        if inspect(d,n)["Id"]!=cid:raise RuntimeError("PROD_CONTAINER_ID_DRIFT:"+n)
    if inspect(d,"df-pg-recovery-stage")["Id"]!=plan["production_db_container_id"]:raise RuntimeError("PROD_DATABASE_ID_DRIFT")
    out=Path(tempfile.mkdtemp(prefix="source-parity-",dir=STAGE))
    with tarfile.open(bundle,"r:gz") as tf:
        members=tf.getmembers()
        if len({m.name for m in members})!=len(members) or any(not m.isfile() or not validate_path(m.name) for m in members):
            raise RuntimeError("UNSAFE_SOURCE_ARCHIVE")
        evidence=json.load(tf.extractfile("source-evidence.json"))
        if evidence["backend"]["revision"]!=BACKEND or evidence["web"]["revision"]!=WEB:
            raise RuntimeError("SOURCE_COMMIT_MISMATCH")
        if set(evidence["runtime"])!=set(base) or any(evidence["runtime"][n]["image"]!=base[n]["image"] for n in base):
            raise RuntimeError("DEV_RUNTIME_IMAGE_DRIFT")
        hashes=evidence["file_hashes"]
        if set(hashes)|{"source-evidence.json"}!={m.name for m in members}:raise RuntimeError("SOURCE_MANIFEST_MISMATCH")
        for m in members:
            b=tf.extractfile(m).read()
            if m.name!="source-evidence.json" and sha(b)!=hashes[m.name]:raise RuntimeError("SOURCE_FILE_HASH_MISMATCH:"+m.name)
            f=out/m.name;f.parent.mkdir(mode=0o700,parents=True,exist_ok=True)
            f.write_bytes(b);f.chmod(0o700 if m.mode & 0o111 else 0o600)
    for im in sorted({x["image"] for x in base.values()}):
        if run(*d,"image","inspect",im,"--format","{{.Id}}").decode().strip()!=im:
            raise RuntimeError("PROD_IMAGE_DRIFT")
    print("PINNED_SOURCE_FILE_HASHES_VERIFIED="+str(len(hashes)))
    print("CERTIFIED_APPLICATION_IMAGES_VERIFIED="+str(len({x["image"] for x in base.values()})))
    sh=evidence["shared"]
    print("SHARED_MOUNT_RUNTIME_COPY_VERIFIED="+str(sh["files"]))
    print("SHARED_SOURCE_GIT_DIFFERENCE_COUNTS="+json.dumps({k:len(sh[k]) for k in ("changed_from_pinned_git","runtime_only","missing_from_runtime")}))
    for n in ("df-svc-translation-worker","df-svc-studio-coach-refresh-worker"):
        print("WORKER_RUNTIME_CONTRACT="+json.dumps({"service":n,"command":evidence["runtime"][n]["command"],
              "working_dir":evidence["runtime"][n]["working_dir"],"mode":evidence["runtime"][n]["runtime_mode"]}))
    # Read-only production dependency evidence; never emit credential values.
    production_names=list(plan["production_container_ids"])
    configs={n:inspect(d,n) for n in production_names}
    secret_mounts=[]
    for n,c in configs.items():
        for m in c.get("Mounts",[]):
            if m.get("Destination")=="/run/secrets/google_play_service_account.json":
                secret_mounts.append({"container":n,"type":m["Type"],"source_exists":Path(m.get("Source","")).is_file(),"read_only":not m.get("RW")})
    inline_count=sum(bool(env(c).get("GOOGLE_PLAY_SERVICE_ACCOUNT_JSON")) for c in configs.values())
    print("PRODUCTION_GOOGLE_PLAY_CREDENTIAL_METADATA="+json.dumps({"mounts":secret_mounts,"containers_with_inline_production_value":inline_count}))
    for n in ("df-pricing-bootstrap-once","df-core-credit-live-test","df-director-rebuild-test","df-audio-rebuild-test","df-face-generation-test","df-fusion-rebuild-test","df-fusion-extension-rebuild-test","df-dashboard-rebuild-test"):
        if n not in configs:continue
        e=env(configs[n])
        keys=[k for k in ("DF_PRICING_INTERNAL_BEARER","DF_PRICING_BEARER_TOKEN","SVC_TO_SVC_BEARER","DF_NOTIFICATIONS_BEARER","AZURE_STORAGE_CONNECTION_STRING","OPENAI_API_KEY","AZURE_OPENAI_KEY","SARVAM_API_KEY","AZURE_TRANSLATOR_KEY") if e.get(k)]
        print("PRODUCTION_CREDENTIAL_KEY_PRESENCE="+json.dumps({"service":n,"nonempty_keys":keys}))
    ingress=[]
    for f in (Path("/etc/cloudflared/config.yml"),Path("/etc/cloudflared/config.yaml"),Path.home()/".cloudflared/config.yml",Path.home()/".cloudflared/config.yaml"):
        try:
            if not f.is_file() or f.stat().st_size>262144:continue
            content=f.read_text(errors="replace")
        except OSError:continue
        host=""
        for line in content.splitlines():
            h=re.search(r"hostname:\s*([a-z0-9.-]+)",line)
            if h:host=h.group(1)
            m=re.search(r"service:\s*(https?://[A-Za-z0-9_.:-]+)",line)
            if m and host in ("web.desifaces.ai","api.desifaces.ai"):
                ingress.append({"hostname":host,"upstream_authority":m.group(1)})
    print("CLOUDFLARE_INGRESS_METADATA="+json.dumps(ingress))
    names=run("ps","-eo","comm").decode().splitlines()
    print("PRODUCTION_PROXY_PROCESS_NAMES="+json.dumps(sorted(set(names)&{"nginx","cloudflared","caddy","traefik","haproxy","apache2"})))
    print("SOURCE_STAGING_DIRECTORY="+str(out))
    print("GIT_SOURCE_RUNTIME_REVIEW_SERVICES="+json.dumps([n for n,r in evidence["runtime"].items() if r["source_parity"]["status"] in ("REVIEW","UNVERIFIED") or r["writable_code_diffs"]]))
    for n,cid in plan["production_container_ids"].items():
        if inspect(d,n)["Id"]!=cid:raise RuntimeError("PROD_CONTAINER_ID_DRIFT:"+n)
    print("LIVE_PRODUCTION_CONTAINERS_UNCHANGED=PASS")
    print("LIVE_DATABASE_MODIFIED=NO")
    print("PRODUCTION_DEPLOYMENT=NOT_STARTED")
if __name__=="__main__":
    os.umask(0o077)
    if sys.argv[1:]==["dev"]:dev()
    elif len(sys.argv)==4 and sys.argv[1]=="prod":prod(sys.argv[2],sys.argv[3])
    else:raise SystemExit("required: dev | prod BUNDLE SHA256")
