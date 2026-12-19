#!/usr/bin/env python3
"""Close the cleanup-only failure of the completed checkpoint rehearsal.
Preserve the failed receipt; issue a new receipt only after independently
checking production identities, schema, pinned artifacts and cleanup scope."""
import datetime as dt
import fcntl
import hashlib
import importlib.util
import json
import os
import re
import socket
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
HOME = Path.home()
PRIOR = HOME / "desifaces-checkpoint-worker-qualification-5iw649iw"
PRIOR_ACTIVATION = HOME / "desifaces-production-activation-fku4tsvh"
RUN = re.compile(r"df-workerq-[0-9a-f]{10}")
ROLES = {"df-svc-director", "df-svc-director-worker"}

def require(ok, code):
    if not ok:
        raise RuntimeError(code)

def load():
    spec = importlib.util.spec_from_file_location("activation", HERE / "activate-qualified-production.py")
    a = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(a)
    return a

def epoch(value):
    # Python 3.10 accepts microseconds, whereas Docker emits nanoseconds.
    value = re.sub(r"(\.\d{6})\d+", r"\1", value).replace("Z", "+00:00")
    d = dt.datetime.fromisoformat(value)
    require(d.tzinfo is not None, "REHEARSAL_TIMESTAMP_TIMEZONE")
    return d.timestamp()

def run_prefix(name, labels):
    label = (labels or {}).get("desifaces.run", "")
    if not (name.startswith("df-workerq-") or label.startswith("df-workerq-")):
        return None
    require(RUN.fullmatch(label) and name.startswith(label + "-"), "UNATTESTED_REHEARSAL_RESOURCE")
    return label

def check_result(w, worker_roles):
    require(w["qualification"] == "FAIL" and w["cleanup"] is False, "CLEANUP_ONLY_FAILURE_REQUIRED")
    fields = ("live_runtime_unchanged", "live_schema_unchanged", "candidate_unchanged",
              "director_runtime_ready", "dev_checkpoint_ready", "checkpoint_schema_and_rows_unchanged")
    require(all(w.get(k) is True for k in fields), "PREVIOUS_NONCLEANUP_GATE_FAILED")
    require(w["live_database_modified_by_rehearsal"] is False, "REHEARSAL_DATABASE_PROTECTION_REQUIRED")
    require(len(worker_roles) == 14 and w["workers"] == dict.fromkeys(worker_roles, "PASS"), "ALL_WORKERS_REQUIRED")
    for k in ("live_checkpoint_ready", "offline_checkpoint_ready"):
        require(w[k] == dict.fromkeys(ROLES, True), "CHECKPOINT_QUALIFICATION_REQUIRED")

def inventory(a):
    def scan(kind):
        ids = a.docker(kind, "ls", "-q", "--no-trunc", *(["-a"] if kind == "container" else [])).decode().splitlines()
        if not ids:
            return []
        return json.loads(a.docker(kind, "inspect", *ids, timeout=90))
    return scan("container"), scan("network")

def scope(containers, networks, expected, targets, lo, hi):
    # Verify every original container before any removal. Inspect stopped
    # containers too, to prevent removal of a volume referenced elsewhere.
    original = {c["Name"].lstrip("/"): c for c in containers if c["Name"].lstrip("/") in expected}
    require(set(original) == set(expected), "ORIGINAL_CONTAINER_MISSING")
    require(all(c["Id"] == expected[n] and c["State"]["Running"] for n,c in original.items()), "ORIGINAL_CONTAINER_DRIFT")
    live_vols = {m["Name"] for c in original.values() for m in c.get("Mounts", []) if m["Type"] == "volume"}
    owned, nets, prefixes, volume_names = [], [], set(), set()
    suffixes = {n.removeprefix("df-") for n in targets if n.startswith("df-svc-") or n == "df-web-prod"}
    suffixes |= {"db", "redis", "dbprobe-director", "dbprobe-director-worker"}
    for c in containers:
        name = c["Name"].lstrip("/")
        labels = c["Config"].get("Labels") or {}
        prefix = run_prefix(name, labels)
        if prefix is None:
            require(not c["State"]["Running"] or name in expected, "UNEXPECTED_RUNNING_CONTAINER")
            continue
        require(name not in expected and c["Id"] not in expected.values(), "ORIGINAL_CONTAINER_PROTECTED")
        suffix = name[len(prefix)+1:]
        require(suffix in suffixes and lo <= epoch(c["Created"]) <= hi, "REHEARSAL_CONTAINER_IDENTITY_REVIEW")
        host = c["HostConfig"]
        require(not host.get("Privileged") and not host.get("Devices") and not host.get("PortBindings"), "REHEARSAL_CONTAINER_ISOLATION_REVIEW")
        probe = suffix.startswith("dbprobe-")
        if probe:
            require(host["NetworkMode"] == "df-net" and host.get("ReadonlyRootfs") and host.get("AutoRemove"), "REHEARSAL_PROBE_REVIEW")
        else:
            require(host["NetworkMode"] == prefix+"-net" and labels.get("desifaces.purpose") in
                ("offline-worker-qualification", "final-release-qualification"), "REHEARSAL_CLONE_REVIEW")
        connections = set(c["NetworkSettings"].get("Networks") or {})
        require(connections <= {host["NetworkMode"]}, "REHEARSAL_NETWORK_CONNECTION_REVIEW")
        for m in c.get("Mounts", []):
            if m["Type"] == "volume":
                v = m["Name"]
                require(not probe and re.fullmatch(r"[a-f0-9]{64}", v) and v not in live_vols and v not in volume_names,
                        "REHEARSAL_VOLUME_REVIEW")
                require(not any(other["Id"] != c["Id"] and any(x.get("Name")==v for x in other.get("Mounts",[])) for other in containers),
                        "SHARED_VOLUME_PROTECTED")
                volume_names.add(v)
            else:
                require((m["Type"] == "bind" and not m["RW"] and not probe) or
                        (probe and m["Type"] == "tmpfs" and m["Destination"] == "/tmp"), "REHEARSAL_MOUNT_REVIEW")
        owned.append(c)
        prefixes.add(prefix)
    ids = {c["Id"] for c in owned}
    for n in networks:
        prefix = run_prefix(n["Name"], n.get("Labels"))
        if prefix is None:
            continue
        require(n["Name"] == prefix+"-net" and n["Internal"] and lo <= epoch(n["Created"]) <= hi, "REHEARSAL_NETWORK_IDENTITY_REVIEW")
        require(set(n.get("Containers") or {}) <= ids, "REHEARSAL_NETWORK_FOREIGN_ENDPOINT")
        nets.append(n)
        prefixes.add(prefix)
    require(len(prefixes) <= 1, "MULTIPLE_REHEARSAL_RUNS_REVIEW")
    return owned, nets, volume_names

def self_test():
    from types import SimpleNamespace
    import copy
    assert epoch("2026-12-19T03:19:49.123456789Z") == epoch("2026-12-19T03:19:49.123456Z")
    assert run_prefix("df-pg-recovery-stage", {}) is None
    p="df-workerq-123456789a"
    assert run_prefix(p+"-db", {"desifaces.run":p})==p
    original={"Name":"/prod","Id":"prod-id","State":{"Running":True},"Config":{"Labels":{}},"Mounts":[]}
    t=epoch("2026-12-19T03:19:49Z")
    assert scope([original],[],{"prod":"prod-id"},set(),t-1,t+1)==([],[],set())
    clone={"Name":"/"+p+"-db","Id":"clone-id","State":{"Running":True},"Created":"2026-12-19T03:19:49Z",
           "Config":{"Labels":{"desifaces.run":p,"desifaces.purpose":"final-release-qualification"}},
           "HostConfig":{"NetworkMode":p+"-net"},"NetworkSettings":{"Networks":{p+"-net":{}}},"Mounts":[]}
    net={"Name":p+"-net","Id":"net-id","Internal":True,"Created":clone["Created"],"Labels":{"desifaces.run":p},"Containers":{"clone-id":{}}}
    assert scope([original,clone],[net],{"prod":"prod-id"},set(),t-1,t+1)[0]==[clone]
    for bad in (dict(net, Internal=False),dict(net, Containers={"prod-id":{}}),dict(net, Created="2026-12-18T00:00:00Z")):
        try:scope([original,clone],[bad],{"prod":"prod-id"},set(),t-1,t+1)
        except RuntimeError:pass
        else:raise AssertionError("UNSAFE_NETWORK_ACCEPTED")
    for field,val in (("Name","/"+p+"-unknown"),("Mounts",[{"Type":"bind","RW":True}]),("HostConfig",{"NetworkMode":"host"})):
        bad=copy.deepcopy(clone);bad[field]=val
        try:scope([original,bad],[net],{"prod":"prod-id"},set(),t-1,t+1)
        except RuntimeError:pass
        else:raise AssertionError("UNSAFE_CONTAINER_ACCEPTED")
    roles={str(i) for i in range(14)}
    w={"qualification":"FAIL","cleanup":False,"live_database_modified_by_rehearsal":False,
       "workers":dict.fromkeys(roles,"PASS"),"live_checkpoint_ready":dict.fromkeys(ROLES,True),
       "offline_checkpoint_ready":dict.fromkeys(ROLES,True)}
    w.update(dict.fromkeys(("live_runtime_unchanged","live_schema_unchanged","candidate_unchanged",
                           "director_runtime_ready","dev_checkpoint_ready","checkpoint_schema_and_rows_unchanged"),True))
    check_result(w,roles)
    w["workers"]["0"]="FAIL"
    try:check_result(w,roles)
    except RuntimeError:pass
    else:raise AssertionError("FAILED_WORKER_ACCEPTED")
    print("CLEANUP_RECOVERY_SELF_TEST=PASS",flush=True)

def main():
    os.umask(0o077)
    if sys.argv[1:]==["--self-test"]:
        self_test();return
    require(sys.argv[1:]==[], "UNEXPECTED_ARGUMENTS")
    a=load();q=a.q;h=a.h
    require(socket.gethostname().split(".")[0]==q.LOCK["production"]["host"],"PRODUCTION_HOST_REQUIRED")
    lock=(HOME/".desifaces-production-cutover.lock").open("a")
    fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
    q.OUT=Path(tempfile.mkdtemp(prefix="desifaces-checkpoint-worker-qualification-",dir=HOME))
    source=PRIOR/"worker-qualification-receipt.json"
    overlay=PRIOR/"director-config-overlay.json"
    for p in (source,overlay):
        require(p.is_file() and not p.is_symlink() and p.stat().st_mode&0o077==0,"PRIVATE_QUALIFICATION_REQUIRED")
    require(not (PRIOR/"private-qualification-error.log").exists(),"PREVIOUS_QUALIFICATION_EXCEPTION_REVIEW")
    require(not list(PRIOR.glob("*.env")),"PREVIOUS_REHEARSAL_ENVFILES_REMAIN")
    source_hash=q.digest(source)
    w=q.jsonread(source)
    prior=q.jsonread(PRIOR_ACTIVATION/"journal.json")
    require(prior["phase"]=="ROLLED_BACK" and prior["migration_committed"] is True and not prior["rollback_errors"],"VERIFIED_ROLLBACK_REQUIRED")
    expected={**prior["old_apps"],**prior["data_ids"]}
    require(w["prior_journal_sha256"]==q.digest(PRIOR_ACTIVATION/"journal.json") and w["backup_sha256"]==prior["fresh_backup"]["sha256"],"PRIOR_JOURNAL_OR_BACKUP_DRIFT")
    require(q.digest(Path(prior["fresh_backup"]["path"]))==w["backup_sha256"],"BACKUP_DRIFT")
    require(a.ng_hash()==prior["original_ingress_sha256"],"PRODUCTION_INGRESS_DRIFT")
    q.CANDIDATE=h.CANDIDATE
    q.PLAN=q.jsonread(q.STAGE/"candidate-manifest.json")
    q.LIVE_SNAPSHOT=expected
    db=q.verify_live()
    final=q.jsonread(h.CANDIDATE/"final-container-set.json")
    man=q.jsonread(h.CANDIDATE/"inactive-release-manifest.json")
    auth=q.jsonread(h.QUAL/"production-auth-qualification-receipt.json")
    check_result(w,{n for n,t in final["targets"].items() if t["role"]=="worker"})
    require(auth["isolated_acceptance"]=="PASS" and all(v=="PASS" for v in auth["results"].values()),"AUTH_PRICING_QUALIFICATION_REQUIRED")
    require(w["candidate_manifest_sha256"]==auth["candidate_manifest_sha256"] and all(q.digest(h.CANDIDATE/k)==v for k,v in w["candidate_manifest_sha256"].items()),"CANDIDATE_MANIFEST_DRIFT")
    q.validate_candidate(man,final,q.jsonread(h.CANDIDATE/"candidate-image-receipt.json"),db)
    require(q.digest(overlay)==w["overlay_sha256"] and w["previous_worker_receipt_sha256"]==q.digest(a.PREVIOUS_WORKER/"worker-qualification-receipt.json"),"DIRECTOR_OVERLAY_OR_BASELINE_DRIFT")
    require(a.schema_digest()==w["postmigration_schema_sha256"],"PRODUCTION_SCHEMA_DRIFT")
    # Restrict ownership to labelled names created during this exact rehearsal.
    lo=overlay.stat().st_mtime-5
    hi=source.stat().st_mtime+5
    require(lo<hi and hi<=time.time()+5,"REHEARSAL_TIME_WINDOW")
    initial=inventory(a)
    owned,nets,volumes=scope(*initial,expected,final["targets"],lo,hi)
    initial_ids={c["Id"] for c in owned};initial_nets={n["Id"] for n in nets}
    print("REHEARSAL_RESIDUE="+json.dumps({"containers":len(owned),"networks":len(nets),"anonymous_volumes_attached":len(volumes)}),flush=True)
    # Transient errors are tolerated only when an independent inventory proves
    # the exact resource is gone. No prune, no name-based removal.
    for attempt in range(5):
        cs,ns=inventory(a)
        owned,nets,_=scope(cs,ns,expected,final["targets"],lo,hi)
        require({c["Id"] for c in owned}<=initial_ids and {n["Id"] for n in nets}<=initial_nets,"NEW_REHEARSAL_RESOURCE_REVIEW")
        if not owned and not nets:
            break
        for c in owned:
            a.docker("container","rm","-f","-v",c["Id"],timeout=60,check=False)
        for n in nets:
            a.docker("network","rm",n["Id"],timeout=30,check=False)
        time.sleep(2)
    cs,ns=inventory(a)
    owned,nets,_=scope(cs,ns,expected,final["targets"],lo,hi)
    require(not owned and not nets,"REHEARSAL_CLEANUP_STILL_INCOMPLETE")
    # No general volume pruning. Validate that volumes attached to any residue
    # were actually removed by Docker with that exact container.
    if volumes:
        remaining=set(a.docker("volume","ls","-q").decode().splitlines())
        require(not remaining & volumes,"REHEARSAL_ANONYMOUS_VOLUME_REMAINS")
    require(q.digest(source)==source_hash and q.digest(overlay)==w["overlay_sha256"],"ORIGINAL_RECEIPT_CHANGED")
    require(a.ng_hash()==prior["original_ingress_sha256"] and a.schema_digest()==w["postmigration_schema_sha256"],"PRODUCTION_BOUNDARY_DRIFT")
    require(all(q.digest(h.CANDIDATE/k)==v for k,v in w["candidate_manifest_sha256"].items()),"CANDIDATE_CHANGED_DURING_CLEANUP")
    q.verify_live()
    (q.OUT/"director-config-overlay.json").write_bytes(overlay.read_bytes())
    require(q.digest(q.OUT/"director-config-overlay.json")==w["overlay_sha256"],"OVERLAY_COPY_DIGEST")
    # Record an independent, later cleanup attestation, never edit the failed receipt.
    w.update(qualification="PASS",cleanup=True,cleanup_recovery={
        "source_receipt":str(source),"source_receipt_sha256":source_hash,
        "verified_absent_containers":sorted(initial_ids),"verified_absent_networks":sorted(initial_nets),
        "verified_absent_attached_anonymous_volumes":sorted(volumes),
        "remaining_rehearsal_containers":0,"remaining_rehearsal_networks":0})
    p=q.OUT/"worker-qualification-receipt.json"
    p.write_text(json.dumps(w,indent=2,sort_keys=True))
    print("ORIGINAL_FAILED_RECEIPT_PRESERVED=PASS",flush=True)
    print("OFFLINE_REHEARSAL_CLEANUP=PASS",flush=True)
    print("LIVE_PRODUCTION_CONTAINERS_UNCHANGED=PASS",flush=True)
    print("LIVE_DATABASE_MODIFIED=NO",flush=True)
    print("WORKER_QUALIFICATION_DIRECTORY="+str(q.OUT),flush=True)
    print("WORKER_QUALIFICATION_RECEIPT="+str(p),flush=True)
    print("ALL_WORKER_ISOLATED_QUALIFICATION=PASS",flush=True)

if __name__=="__main__":
    main()
