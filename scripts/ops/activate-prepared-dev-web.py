#!/usr/bin/env python3
"""Activate only a verified, prepared DEV web image; retain original for rollback.

This is a scoped web release. It does not certify authenticated user journeys,
modify databases, restart backend services or change production.
"""
import copy
import datetime
import importlib.util
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import time

ROOT=Path(__file__).resolve().parents[2]
WEB="35b641e4935f394f06bbd8a26174f8be3ee74eed"
WEB_BASE="07b509857527965edd057ad28d87c9e860e38a3e"
OLD_IMAGE="sha256:ed7497a5a0b1ec25c62b6a18d57bcd76441e2792f7c5b6fb5b6d6c3358a2f290"
NAME="df-web-dev"

def run(*args):
    # Keep Docker errors local, without displaying command config or secrets.
    p=subprocess.run(args,stdout=subprocess.PIPE,stderr=subprocess.PIPE)
    if p.returncode:
        raise RuntimeError("COMMAND_FAILED:"+args[0]+":"+str(p.returncode))
    return p.stdout

def inspect(name):
    return json.loads(run("docker","inspect",name))[0]

def image_inspect(image):
    return json.loads(run("docker","image","inspect",image))[0]

def label(c):
    return (c["Config"].get("Labels") or {}).get("org.opencontainers.image.revision")

def revision_matches(rev, expected):
    return isinstance(rev,str) and len(rev)>=7 and expected.startswith(rev.lower())

def prove_baseline(orig, evidence):
    # Docker container labels can be overridden at create time, and are
    # not source provenance. The image ID and its own immutable label are
    # authoritative; confirm they match the preparation receipt exactly.
    if orig["Image"]!=OLD_IMAGE:
        return None
    image=image_inspect(orig["Image"])
    if image["Id"]!=OLD_IMAGE:
        return None
    image_rev=label(image)
    container_rev=label(orig)
    if evidence.get("web_previous_revision_image")!=image_rev or evidence.get("web_previous_revision_container")!=container_rev:
        raise RuntimeError("WEB_BASELINE_METADATA_CHANGED_SINCE_PREPARATION")
    if image_rev is not None:
        if image_rev!=WEB_BASE:
            return None
        if container_rev and not revision_matches(container_rev,WEB_BASE):
            print("STALE_CONTAINER_REVISION_METADATA=RECONCILED_FROM_IMMUTABLE_IMAGE",flush=True)
        return "immutable-image-revision"
    # If an image's revision is absent, a container label is not enough.
    # Require a contemporaneous local deployment receipt tying the image
    # ID to the approved source revision.
    for f in (Path.home()/"desifaces-releases").glob("**/receipt.json"):
        try:
            if f.stat().st_size>1024*1024:
                continue
            r=json.loads(f.read_text())
        except (OSError,ValueError):
            continue
        if not isinstance(r,dict):
            continue
        # Never accept an unrelated commit and image merely occurring
        # together in a text log. Only explicit web provenance fields.
        for node in [r,r.get("web"),r.get("df-web-dev")]:
            if not isinstance(node,dict):
                continue
            sha=node.get("web_sha") or node.get("web_commit") or node.get("web_revision")
            img=node.get("web_image") or node.get("web_image_id")
            if node is not r:
                sha=sha or node.get("sha") or node.get("commit") or node.get("revision")
                img=img or node.get("image") or node.get("image_id")
            if revision_matches(sha,WEB_BASE) and img==OLD_IMAGE:
                return str(f)
        sha=r.get("web_sha") or r.get("web_commit")
        images=r.get("images")
        if revision_matches(sha,WEB_BASE) and isinstance(images,dict) and images.get(NAME)==OLD_IMAGE:
            return str(f)
    return None

def helper():
    spec=importlib.util.spec_from_file_location("certified_deploy_helper",ROOT/"scripts/ops/deploy-dev-longform-git.py")
    mod=importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod

def probe(name):
    js="fetch('http://127.0.0.1:3000/auth/login',{signal:AbortSignal.timeout(4000)}).then(r=>{if(r.status!==200||!r.headers.get('content-type')?.includes('text/html'))process.exit(1)}).catch(()=>process.exit(1))"
    for _ in range(45):
        if subprocess.run(["docker","exec",name,"node","-e",js],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL).returncode==0:
            return
        time.sleep(2)
    raise RuntimeError("WEB_LOGIN_READINESS_FAILED")

def normalized_env(c):
    return sorted(c["Config"].get("Env") or [])

def endpoints(c):
    return {n:{"Aliases":list(dict.fromkeys([NAME]+[a for a in v.get("Aliases") or [] if a!=c["Id"][:12] and not a.startswith(NAME+"-rollback-")]))}
            for n,v in c["NetworkSettings"]["Networks"].items()}

def candidate_config(orig,image,mod):
    hc=mod.reconcile_host_config(NAME,orig)
    if hc.get("AutoRemove") or any(v.get("IPAMConfig") for v in orig["NetworkSettings"]["Networks"].values()):
        raise RuntimeError("UNSUPPORTED_WEB_RUNTIME_CONFIG")
    # Any mount shadowing new app code can invalidate the certified build.
    for m in orig.get("Mounts") or []:
        target=m["Destination"].rstrip("/")
        if target in ("","/app") or target.startswith("/app/"):
            raise RuntimeError("WEB_SOURCE_MOUNT_REQUIRES_REVIEW")
    config=copy.deepcopy(orig["Config"])
    config["Image"]=image
    if config.get("Hostname")==orig["Id"][:12]:
        config["Hostname"]=""
    config["Labels"]=dict(config.get("Labels") or {})
    config["Labels"]["org.opencontainers.image.revision"]=WEB
    config["HostConfig"]=hc
    config["NetworkingConfig"]={"EndpointsConfig":endpoints(orig)}
    return config

def validate_staged(orig,staged,image):
    if staged["Image"]!=image or staged["State"]["Running"]:
        raise RuntimeError("STAGED_IMAGE_OR_STATE_MISMATCH")
    if normalized_env(orig)!=normalized_env(staged):
        raise RuntimeError("STAGED_RUNTIME_ENV_CHANGED")
    if orig["HostConfig"].get("PortBindings")!=staged["HostConfig"].get("PortBindings"):
        raise RuntimeError("STAGED_PORT_BINDINGS_CHANGED")
    def mount_keys(c):
        return sorted((m["Type"],m.get("Name") or m["Source"],m["Destination"],m["RW"]) for m in c.get("Mounts") or [])
    if mount_keys(orig)!=mount_keys(staged):
        raise RuntimeError("STAGED_MOUNTS_CHANGED")
    # Docker may show no network endpoints on a created, not-started
    # container. Verify configured aliases after start instead.

def main():
    if socket.gethostname().split(".")[0]!="desifaces-dev":
        raise SystemExit("DEV host required")
    if os.environ.get("DF_DEV_MAINTENANCE")!="confirmed":
        raise SystemExit("Quiesce DEV submissions and set DF_DEV_MAINTENANCE=confirmed")
    if len(sys.argv)!=2:
        raise SystemExit("Usage: activate-prepared-dev-web.py /path/to/preparation/receipt.json")
    os.umask(0o077)
    receipt=Path(sys.argv[1]).resolve()
    evidence=json.loads(receipt.read_text())
    if evidence.get("web_commit")!=WEB or evidence.get("web_base")!=WEB_BASE or evidence.get("web_activated") is not False:
        raise RuntimeError("UNEXPECTED_PREPARATION_RECEIPT")
    image=evidence["candidate_image"]
    if image_inspect(image)["Id"]!=image or label(image_inspect(image))!=WEB:
        raise RuntimeError("CANDIDATE_REVISION_MISMATCH")
    orig=inspect(NAME)
    if not orig["State"]["Running"] or orig["Image"]!=evidence["web_previous_image"]:
        raise RuntimeError("ORIGINAL_WEB_CHANGED")
    baseline=prove_baseline(orig,evidence)
    if baseline is None:
        raise RuntimeError("WEB_BASELINE_PROVENANCE_UNVERIFIED: no live change performed")
    print("WEB_BASELINE_PROVENANCE=PASS",flush=True)
    mod=helper()
    mod.idle()
    protected={n:inspect(n)["Id"] for n in run("docker","ps","--format","{{.Names}}").decode().splitlines() if n!=NAME}
    config=candidate_config(orig,image,mod)
    stamp=datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    staged_name=NAME+"-candidate-"+stamp
    backup=NAME+"-rollback-"+stamp
    staged_id=None
    try:
        # Exact replacement is accepted by daemon before live web stops.
        staged_id=mod.create_container(staged_name,config)
        validate_staged(orig,inspect(staged_id),image)
        print("WEB_CONTAINER_CREATE=PASS",flush=True)
        mod.idle()
        if inspect(NAME)["Id"]!=orig["Id"]:
            raise RuntimeError("ORIGINAL_WEB_CHANGED")
        run("docker","stop",orig["Id"])
        run("docker","rename",orig["Id"],backup)
        run("docker","rename",staged_id,NAME)
        run("docker","start",staged_id)
        probe(NAME)
        current=inspect(NAME)
        if current["Id"]!=staged_id or current["Image"]!=image or not current["State"]["Running"]:
            raise RuntimeError("WEB_RUNTIME_IMAGE_MISMATCH")
        if normalized_env(orig)!=normalized_env(current):
            raise RuntimeError("WEB_RUNTIME_ENV_CHANGED")
        for n,expected in endpoints(orig).items():
            actual=current["NetworkSettings"]["Networks"].get(n)
            if actual is None or not set(expected["Aliases"]).issubset(actual.get("Aliases") or []):
                raise RuntimeError("WEB_RUNTIME_NETWORK_CHANGED:"+n)
        for n,cid in protected.items():
            if inspect(n)["Id"]!=cid:
                raise RuntimeError("PROTECTED_SERVICE_CHANGED:"+n)
        subprocess.run([sys.executable,str(ROOT/"scripts/ops/certify-dev-platform-readonly.py")],check=True)
        final=inspect(NAME)
        if final["Id"]!=staged_id or not final["State"]["Running"]:
            raise RuntimeError("WEB_CHANGED_DURING_CERTIFICATION")
        output=receipt.parent/"activation-receipt.json"
        output.write_text(json.dumps({"web_commit":WEB,"activated_image":image,"original_image":orig["Image"],
            "original_container":orig["Id"],"rollback_container":backup,"baseline_provenance":baseline,
            "runtime_configuration_preserved":True,"full_authenticated_e2e_certified":False,
            "production_touched":False},indent=2))
    except BaseException:
        # Remove only the exact staged container (including a partial
        # daemon-create result); never remove containers by wildcard.
        if not staged_id:
            try:
                partial=inspect(staged_name)
            except RuntimeError:
                partial=None
            if partial and partial["Image"]==image and not partial["State"]["Running"]:
                staged_id=partial["Id"]
        if staged_id:
            run("docker","rm","-f",staged_id)
        old=inspect(orig["Id"])
        if old["Name"].lstrip("/")!=NAME:
            run("docker","rename",orig["Id"],NAME)
        if not inspect(orig["Id"])["State"]["Running"]:
            run("docker","start",orig["Id"])
        probe(NAME)
        assert inspect(NAME)["Id"]==orig["Id"]
        print("DEV_WEB_ROLLBACK=PASS",flush=True)
        raise
    print("DEV_WEB_ACTIVATION=PASS",flush=True)
    print("DEV_WEB_RECEIPT="+str(output),flush=True)
    print("AUTHENTICATED_E2E_CERTIFICATION=PENDING",flush=True)
    print("PRODUCTION_TOUCHED=NO",flush=True)

if __name__=="__main__":
    main()
