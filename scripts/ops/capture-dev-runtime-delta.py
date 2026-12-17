#!/usr/bin/env python3
"""Capture certified runtime code deltas, version them separately in Git,
and prepare effective face images on PROD without starting any application.
"""
import base64
import hashlib
import io
import json
import os
from pathlib import Path,PurePosixPath
import re
import secrets
import socket
import subprocess
import sys
import tarfile
import tempfile

DEV_BUNDLE=Path.home()/"desifaces-certified-source-nifmts77/certified-source.tar.gz"
PROD=Path.home()/"desifaces-prod-app-staging-jih_z0hd"
INPUT=Path.home()/"desifaces-prod-migration-input-0ALGPh5f"
REPO=Path.home()/"desifaces-releases/git-consolidation-20261209"
OPS_BASE="1341c35e24d27981530446567b8017a2f4abe419"
SOURCE_SHA="b6b54752c056f150961f5e705b24cafd3de413f3d1c2788a45784ec06d2e6bb2"
SECRET=re.compile(rb"-----BEGIN (?:RSA |EC |OPENSSH |DSA )?PRIVATE KEY-----|(?:gh[pousr]_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{40,}|sk-(?:proj-)?[A-Za-z0-9_-]{35,}|AKIA[A-Z0-9]{16})")
def run(*a,data=None,env=None):
    p=subprocess.run(a,input=data,env=env,stdout=subprocess.PIPE,stderr=subprocess.PIPE)
    if p.returncode:raise RuntimeError("COMMAND_FAILED:"+a[0]+":"+str(p.returncode))
    return p.stdout
def inspect(d,n):return json.loads(run(*d,"inspect",n))[0]
def sha(b):return hashlib.sha256(b).hexdigest()
def safe_path(p):
    x=PurePosixPath(p)
    return x.is_absolute() and len(x.parts)>2 and x.parts[1] in ("app","repo") and ".." not in x.parts and x.suffix in (".py",".json",".js",".ts",".tsx",".mjs",".cjs",".sql") and not any(re.search(r"secret|credential|^\.env|__pycache__|\.venv",v,re.I) for v in x.parts)
def taradd(tf,p,b,mode=0o644,uid=0,gid=0):
    i=tarfile.TarInfo(p);i.size=len(b);i.mode=mode;i.uid=uid;i.gid=gid;i.mtime=0;tf.addfile(i,io.BytesIO(b))
READ=r"""
import base64,json,sys,stat
from pathlib import Path
out={}
for name in json.load(sys.stdin):
 p=Path(name)
 if not p.exists():out[name]={"present":False};continue
 if p.is_symlink() or not p.is_file() or p.stat().st_size>4*1024*1024:
  out[name]={"unsafe":True};continue
 s=p.stat()
 out[name]={"present":True,"b64":base64.b64encode(p.read_bytes()).decode(),"mode":stat.S_IMODE(s.st_mode),"uid":s.st_uid,"gid":s.st_gid}
print(json.dumps(out))
"""
def capture():
    if socket.gethostname().split(".")[0]!="desifaces-dev":raise RuntimeError("DEV_REQUIRED")
    if sha(DEV_BUNDLE.read_bytes())!=SOURCE_SHA:raise RuntimeError("SOURCE_BUNDLE_DRIFT")
    out=Path(tempfile.mkdtemp(prefix="desifaces-runtime-delta-",dir=Path.home()))
    files={};manifest={"source_bundle_sha256":SOURCE_SHA,"services":{},"shared":{}}
    with tarfile.open(DEV_BUNDLE,"r:gz") as tf:
        e=json.load(tf.extractfile("source-evidence.json"))
        for n,r in sorted(e["runtime"].items()):
            c=inspect(["docker"],n)
            if c["Image"]!=r["image"] or c["Id"]!=r["container_id"]:raise RuntimeError("DEV_RUNTIME_DRIFT:"+n)
            paths={}
            for rel,reason in r["source_parity"].get("mismatches",[]):
                p="/app/app/"+rel
                if not safe_path(p):raise RuntimeError("UNSAFE_SOURCE_DELTA_PATH:"+p)
                paths[p]={"git_difference":reason}
            # Recapture the exact writable-layer code paths, not all mutable
            # container data. A changed list means the runtime has drifted.
            diff=run("docker","diff",n).decode(errors="replace").splitlines()
            changes=[line for line in diff if re.search(r"\s/(app|repo)/",line) and re.search(r"\.(py|js|ts|tsx|mjs|cjs|sql|json)$",line) and not any(x in line for x in ("/__pycache__/","/node_modules/","/.next/cache/","/.venv/"))]
            if sorted(changes)!=sorted(r["writable_code_diffs"]):raise RuntimeError("WRITABLE_CODE_DRIFT:"+n)
            for line in changes:
                action,p=line.split(" ",1)
                if not safe_path(p):raise RuntimeError("UNSAFE_WRITABLE_CODE_PATH:"+p)
                paths.setdefault(p,{})["writable_action"]=action
            dependency_drift=[line for line in diff if re.search(r"\s/(usr/local/lib/python|usr/lib/python|opt/venv|usr/local/bin/)",line) and re.search(r"\.(py|so|pth|whl)$",line) and "/__pycache__/" not in line]
            if dependency_drift:print("DEPENDENCY_WRITABLE_DRIFT="+json.dumps({"service":n,"files":dependency_drift}),flush=True)
            record={"image":r["image"],"files":{},"dependency_writable_drift":dependency_drift}
            if paths:
                observed=json.loads(run("docker","exec","-i",n,"python","-c",READ,data=json.dumps(list(paths)).encode()))
                for p,meta in paths.items():
                    v=observed[p]
                    if v.get("unsafe"):raise RuntimeError("UNSAFE_RUNTIME_FILE:"+n+":"+p)
                    if not v.get("present"):
                        if meta.get("git_difference")=="different" or meta.get("writable_action") in ("A","C"):
                            raise RuntimeError("RUNTIME_FILE_VANISHED:"+n+":"+p)
                        record["files"][p]={**meta,"present":False}
                        continue
                    b=base64.b64decode(v["b64"],validate=True)
                    if SECRET.search(b):raise RuntimeError("POTENTIAL_SECRET_IN_RUNTIME_CODE:"+n+":"+p)
                    if meta.get("git_difference")=="missing" or meta.get("writable_action")=="D":
                        raise RuntimeError("RUNTIME_FILE_REAPPEARED:"+n+":"+p)
                    rel="services/"+n+p;files[rel]=b
                    record["files"][p]={**meta,"present":True,"archive":rel,"sha256":sha(b),
                        "mode":v["mode"],"uid":v["uid"],"gid":v["gid"]}
                print("RUNTIME_DELTA="+json.dumps({"service":n,"files":[{"path":p,**{k:v[k] for k in ("git_difference","writable_action","present") if k in v}} for p,v in record["files"].items()]}),flush=True)
            if n in ("df-svc-audio","df-svc-director","df-svc-translation-worker"):
                guard_scan = 'import json\nfrom pathlib import Path\nhits=[]\nkeys=("DF_RUNTIME_ENV","DF_DEV_PROVIDER_TRANSLATION_ENABLED","DF_DEV_TRANSLATION_USER_IDS","DF_UNIFIED_TRANSLATION_ENGINE_ENABLED")\nfor p in Path("/app/app").rglob("*.py"):\n if "__pycache__" in p.parts:continue\n try:lines=p.read_text(errors="replace").splitlines()\n except OSError:continue\n for i,line in enumerate(lines,1):\n  if any(k in line for k in keys):\n   hits.append({"file":str(p),"line":i,"keys":[k for k in keys if k in line]})\nprint(json.dumps(hits[:100]))\n'
                try:record["translation_guard_locations"]=json.loads(run("docker","exec",n,"python","-c",guard_scan))
                except (RuntimeError,ValueError):record["translation_guard_locations"]=[]
                print("TRANSLATION_GUARD_LOCATIONS="+json.dumps({"service":n,"locations":record["translation_guard_locations"]}),flush=True)
            manifest["services"][n]=record
        shared=e["shared"]
        for rel in shared["changed_from_pinned_git"]+shared["runtime_only"]:
            name="effective-shared/"+rel
            b=tf.extractfile(name).read()
            live=Path.home()/"workspace/desifaces-runtime/services/shared"/rel
            if not live.is_file() or sha(live.read_bytes())!=sha(b):raise RuntimeError("SHARED_RUNTIME_DRIFT:"+rel)
            if SECRET.search(b):raise RuntimeError("POTENTIAL_SECRET_IN_SHARED_CODE:"+rel)
            dest="shared/"+rel;files[dest]=b
            manifest["shared"][rel]={"present":True,"archive":dest,"sha256":sha(b)}
        for rel in shared["missing_from_runtime"]:manifest["shared"][rel]={"present":False}
    raw=json.dumps(manifest,indent=2,sort_keys=True).encode();files["runtime-delta-manifest.json"]=raw
    bundle=out/"runtime-delta.tar.gz"
    with tarfile.open(bundle,"w:gz",compresslevel=1) as tf:
        for p,b in sorted(files.items()):taradd(tf,p,b)
    print("DELTA_ARCHIVE="+str(bundle),flush=True)
    print("DELTA_ARCHIVE_SHA256="+sha(bundle.read_bytes()),flush=True)
    # Preserve the runtime-specific source overlay in a separate branch. It
    # is evidence, not a merge or a modification of canonical application code.
    index=out/"git-index";en=dict(os.environ,GIT_INDEX_FILE=str(index))
    branch="ops/dev-runtime-source-overlay-20261217-"+sha(raw)[:12]
    try:
        assert run("git","-C",str(REPO),"rev-parse",OPS_BASE+"^{commit}").decode().strip()==OPS_BASE
        run("git","-C",str(REPO),"read-tree",OPS_BASE,env=en)
        prefix="release/runtime-parity/20261217/"
        for p,b in sorted(files.items()):
            oid=run("git","-C",str(REPO),"hash-object","-w","--stdin",data=b).decode().strip()
            run("git","-C",str(REPO),"update-index","--add","--cacheinfo","100644,"+oid+","+prefix+p,env=en)
        tree=run("git","-C",str(REPO),"write-tree",env=en).decode().strip()
        commit=run("git","-C",str(REPO),"commit-tree",tree,"-p",OPS_BASE,"-m",
                   "Record exact DEV runtime source overlay for certified December 17 application release",env=en).decode().strip()
        print("RUNTIME_SOURCE_OVERLAY_COMMIT="+commit,flush=True)
        run("git","-C",str(REPO),"push","origin",commit+":refs/heads/"+branch)
        print("RUNTIME_SOURCE_OVERLAY_BRANCH="+branch,flush=True)
        print("RUNTIME_SOURCE_OVERLAY_GIT_PUSH=PASS",flush=True)
    except (RuntimeError,AssertionError):
        print("RUNTIME_SOURCE_OVERLAY_GIT_PUSH=REVIEW_REQUIRED",flush=True)
def extract_file(d,cid,p):
    payload=run(*d,"cp",cid+":"+p,"-")
    with tarfile.open(fileobj=io.BytesIO(payload),mode="r:*") as tf:
        regular=[m for m in tf.getmembers() if m.isfile()]
        if len(regular)!=1:raise RuntimeError("CONTAINER_FILE_COPY_MISMATCH")
        m=regular[0]
        return tf.extractfile(m).read()
def prod(archive,digest):
    if socket.gethostname().split(".")[0]!="desifaces-clean-os-20261110":raise RuntimeError("PRODUCTION_REQUIRED")
    d=["sudo","-n","docker"];archive=Path(archive)
    if sha(archive.read_bytes())!=digest:raise RuntimeError("DELTA_ARCHIVE_HASH_MISMATCH")
    plan=json.loads((PROD/"candidate-manifest.json").read_text())
    expected=json.loads((INPUT/"dev-release-manifest.json").read_text())["services"]
    for n,cid in plan["production_container_ids"].items():
        if inspect(d,n)["Id"]!=cid:raise RuntimeError("PRODUCTION_CONTAINER_DRIFT:"+n)
    out=Path(tempfile.mkdtemp(prefix="effective-runtime-",dir=PROD))
    with tarfile.open(archive,"r:gz") as tf:
        members=tf.getmembers()
        if len({m.name for m in members})!=len(members) or any(not m.isfile() or PurePosixPath(m.name).is_absolute() or ".." in PurePosixPath(m.name).parts for m in members):
            raise RuntimeError("UNSAFE_DELTA_ARCHIVE")
        manifest=json.load(tf.extractfile("runtime-delta-manifest.json"))
        if manifest["source_bundle_sha256"]!=SOURCE_SHA or set(manifest["services"])!=set(expected):
            raise RuntimeError("RUNTIME_DELTA_MANIFEST_MISMATCH")
        dependency_drift=[n for n,r in manifest["services"].items() if r.get("dependency_writable_drift")]
        if dependency_drift:raise RuntimeError("DEPENDENCY_WRITABLE_DRIFT_REQUIRES_REVIEW:"+repr(dependency_drift))
        mapped={n:r["image"] for n,r in manifest["services"].items()}
        for n,r in manifest["services"].items():
            if r["image"]!=expected[n]["image"]:raise RuntimeError("IMAGE_PLAN_MISMATCH:"+n)
            for p,v in r["files"].items():
                if not safe_path(p):raise RuntimeError("UNSAFE_FILE:"+p)
                if v["present"] and sha(tf.extractfile(v["archive"]).read())!=v["sha256"]:raise RuntimeError("RUNTIME_FILE_HASH_MISMATCH")
        for v in manifest["shared"].values():
            if v["present"] and sha(tf.extractfile(v["archive"]).read())!=v["sha256"]:raise RuntimeError("SHARED_FILE_HASH_MISMATCH")
        for n,r in manifest["services"].items():
            changes={p:v for p,v in r["files"].items() if "writable_action" in v}
            if not changes:continue
            if any(not v["present"] for v in changes.values()):
                raise RuntimeError("WRITABLE_DELETION_REQUIRES_EXPLICIT_REVIEW:"+n)
            if n not in ("df-svc-face","df-svc-face-worker"):
                raise RuntimeError("UNEXPECTED_WRITABLE_SERVICE:"+n)
            base=r["image"];name="df-offline-runtime-patch-"+secrets.token_hex(6)
            cid=None;check=None
            try:
                cid=run(*d,"create","--network","none","--name",name,
                        "--label","desifaces.purpose=offline-runtime-source-patch",base).decode().strip()
                c=inspect(d,cid)
                if c["HostConfig"]["NetworkMode"]!="none" or c["State"]["Running"] or c["HostConfig"].get("PortBindings"):
                    raise RuntimeError("OFFLINE_PATCH_ISOLATION_FAILED")
                for p in changes:
                    if any(p==m["Destination"] or p.startswith(m["Destination"].rstrip("/")+"/") for m in c.get("Mounts",[])):
                        raise RuntimeError("IMAGE_VOLUME_SHADOWS_CODE:"+p)
                payload=io.BytesIO()
                with tarfile.open(fileobj=payload,mode="w") as patch:
                    for p,v in changes.items():taradd(patch,p.lstrip("/"),tf.extractfile(v["archive"]).read(),v["mode"],v["uid"],v["gid"])
                run(*d,"cp","-a","-",cid+":/",data=payload.getvalue())
                for p,v in changes.items():
                    if sha(extract_file(d,cid,p))!=v["sha256"]:raise RuntimeError("PATCH_FILE_PARITY_FAILED:"+p)
                tag="desifaces-prod-effective:"+n.removeprefix("df-")+"-"+digest[:12]
                im=run(*d,"commit",cid,tag).decode().strip()
                original=json.loads(run(*d,"image","inspect",base))[0]["Config"]
                patched=json.loads(run(*d,"image","inspect",im))[0]["Config"]
                for k in ("Env","Entrypoint","Cmd","Healthcheck","WorkingDir","User","ExposedPorts","Volumes"):
                    if original.get(k)!=patched.get(k):raise RuntimeError("PATCH_IMAGE_CONFIG_CHANGED:"+k)
                check=run(*d,"create","--network","none","--name",name+"-check",im).decode().strip()
                for p,v in changes.items():
                    if sha(extract_file(d,check,p))!=v["sha256"]:raise RuntimeError("COMMITTED_PATCH_PARITY_FAILED:"+p)
                mapped[n]=im
                print("EFFECTIVE_IMAGE_PATCH=PASS "+json.dumps({"service":n,"base":base,"effective_image":im,"files":sorted(changes)}),flush=True)
            finally:
                for x in (check,cid):
                    if x:run(*d,"rm","-v",x)
        (out/"effective-image-manifest.json").write_text(json.dumps({"images":mapped,"original_images":{n:r["image"] for n,r in manifest["services"].items()},"runtime_delta_sha256":digest,"live_database_modified":False},indent=2))
        (out/"runtime-delta-manifest.json").write_text(json.dumps(manifest,indent=2))
    for n,cid in plan["production_container_ids"].items():
        if inspect(d,n)["Id"]!=cid:raise RuntimeError("PRODUCTION_CONTAINER_DRIFT:"+n)
    # Existing Piku is not part of the certified DEV image list.
    try:
        probe=run(*d,"exec","df-assistant-rebuild-test","python","-c",
                  "import urllib.request; r=urllib.request.urlopen('http://127.0.0.1:8012/api/health', timeout=5); print(r.status)").decode().strip()
        print("EXISTING_PIKU_API_HTTP_HEALTH="+probe)
    except RuntimeError:
        print("EXISTING_PIKU_API_HTTP_HEALTH=REVIEW_REQUIRED")
    print("EFFECTIVE_RUNTIME_DIRECTORY="+str(out))
    print("EFFECTIVE_APPLICATION_SERVICES="+str(len(mapped)))
    print("LIVE_PRODUCTION_CONTAINERS_UNCHANGED=PASS")
    print("LIVE_DATABASE_MODIFIED=NO")
    print("PRODUCTION_DEPLOYMENT=NOT_STARTED")
if __name__=="__main__":
    os.umask(0o077)
    if sys.argv[1:]==["dev"]:capture()
    elif len(sys.argv)==4 and sys.argv[1]=="prod":prod(sys.argv[2],sys.argv[3])
    else:raise SystemExit("required: dev | prod ARCHIVE SHA256")
