#!/usr/bin/env python3
"""Rehearse actual worker startup on an internal-network restore of the verified
pre-cutover backup. Never write to the live database, start live workers, bind
public ports, mount production writable volumes, or call external providers."""
import copy
import hashlib
import importlib.util
import json
import os
import re
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import traceback
from pathlib import Path

HERE=Path(__file__).resolve().parent
HOME=Path.home()
spec=importlib.util.spec_from_file_location("activation",HERE/"activate-qualified-production.py")
a=importlib.util.module_from_spec(spec);spec.loader.exec_module(a)
h=a.h;q=a.q;b=a.b;f=a.f
cp=a.load("checkpoint_contract", "director-checkpoint-contract.py")
PREVIOUS_QUAL=HOME/"desifaces-postrollback-worker-qualification-q2ipgyz1"
FAILED=HOME/"desifaces-production-activation-fku4tsvh"
DIRECTORS=("df-svc-director","df-svc-director-worker")
MODEL="DF_DIRECTOR_LLM_MODEL"
KEY="OPENAI_API_KEY"
def require(ok,code):
    if not ok:raise RuntimeError(code)
def emit(k,v="PASS"):h.emit(k,v)
def save(p,data):p.write_text(json.dumps(data,indent=2,sort_keys=True));p.chmod(0o600)
def dev():
    require(socket.gethostname().split(".")[0]=="desifaces-dev","DEV_HOST_REQUIRED")
    out={}
    for n in DIRECTORS:
        c=json.loads(subprocess.check_output(["docker","inspect",n]))[0];e=q.env(c)
        require(c["State"]["Running"] and isinstance(e.get(MODEL),str) and re.fullmatch(r"[A-Za-z0-9_.:/-]{1,120}",e[MODEL]),"DEV_DIRECTOR_NOT_CONFIGURED:"+n)
        require(bool(e.get(KEY)),"DEV_DIRECTOR_CREDENTIAL_MISSING:"+n)
        result=json.loads(subprocess.check_output(["docker","exec",n,"python","-c",cp.PROBE],timeout=45).decode().splitlines()[-1])
        require(cp.is_ready(result),"DEV_DIRECTOR_CHECKPOINT_NOT_WRITABLE:"+n)
        out[n]={"image":c["Image"],"model":e[MODEL],"credential_present":True,"checkpoint_ready":True}
    require(len({x["model"] for x in out.values()})==1,"DEV_DIRECTOR_MODEL_DRIFT")
    print(json.dumps(out))
def snapshot():
    return {n:q.inspect(n)["Id"] for n in q.run(*q.D,"ps","--format","{{.Names}}").decode().splitlines() if not n.startswith(q.PREFIX+"-")}
def config(n,man):
    r=man["services"][n];e=q.env(q.image(r["image"]));e.update(q.jsonread(h.CANDIDATE/r["env_file"]));return e
def director_overlay(man,devinfo,live):
    source=q.jsonread(q.SOURCE/"source-evidence.json")["runtime"]
    for n in DIRECTORS:
        require(devinfo[n]["image"]==source[n]["image"] and devinfo[n]["credential_present"],"FROZEN_DEV_DIRECTOR_DRIFT:"+n)
    devmodel=devinfo[DIRECTORS[0]]["model"]
    require(re.fullmatch(r"[A-Za-z0-9_.:/-]{1,120}",devmodel) and devmodel==devinfo[DIRECTORS[1]]["model"],"DEV_MODEL_IDENTITY")
    current={n:config(n,man) for n in DIRECTORS}
    old=q.PLAN["production_routes"]["director"]
    oldenv=q.env(q.inspect(old))
    models={e[MODEL].strip() for e in current.values() if e.get(MODEL,"").strip()}
    require(len(models)<=1,"CANDIDATE_DIRECTOR_MODEL_CONFLICT")
    chosen=next(iter(models),oldenv.get(MODEL,"").strip() or devmodel)
    require(re.fullmatch(r"[A-Za-z0-9_.:/-]{1,120}",chosen),"DIRECTOR_MODEL_INVALID")
    authority={n:q.env(q.inspect(n)).get(KEY,"") for n in live if n not in (a.DB,a.REDIS)}
    values={v for v in authority.values() if v.strip()}
    # Existing director-specific authority takes priority; otherwise a single
    # unambiguous production provider authority may fill only absent values.
    prodkey=oldenv.get(KEY,"").strip() or (next(iter(values)) if len(values)==1 else "")
    overlay={}
    for n,e in current.items():
        emit("DIRECTOR_CONFIG_PRESENCE",{"role":n,"model_present":bool(e.get(MODEL,"").strip()),
            "model_matches_dev":e.get(MODEL,"").strip()==devmodel,"credential_present":bool(e.get(KEY,"").strip())})
        change={}
        if not e.get(MODEL,"").strip():change[MODEL]=chosen
        if not e.get(KEY,"").strip():
            require(bool(prodkey),"PRODUCTION_DIRECTOR_CREDENTIAL_AUTHORITY_REQUIRED")
            change[KEY]=prodkey
        if change:
            overlay[n]=change;emit("MISSING_DIRECTOR_CONFIGURATION_RECONCILED",{"role":n,"keys":sorted(change)})
    effective={n:{**e,**overlay.get(n,{})} for n,e in current.items()}
    require(len({e[MODEL] for e in effective.values()})==1 and len({e[KEY] for e in effective.values()})==1,"DIRECTOR_API_WORKER_CONFIG_MISMATCH")
    if any(KEY in d for d in overlay.values()):require(all(e[KEY]==prodkey for e in effective.values()),"PRODUCTION_DIRECTOR_KEY_CONFLICT")
    if any(MODEL in d for d in overlay.values()):require(chosen in (devmodel,oldenv.get(MODEL,"").strip()) or bool(models),"MODEL_AUTHORITY")
    return overlay
def checkpoint_overlay(man,devinfo,live):
    require(all(devinfo[n].get("checkpoint_ready") is True for n in DIRECTORS),"DEV_CHECKPOINT_CONTRACT_REQUIRED")
    old=q.jsonread(PREVIOUS_QUAL/"worker-qualification-receipt.json")
    require(old["qualification"]=="FAIL" and old["cleanup"] and old["live_schema_unchanged"]
        and old["candidate_unchanged"] and old["director_runtime_ready"]
        and {k for k,v in old["workers"].items() if v!="PASS"}=={DIRECTORS[1]},
        "EXPECTED_PREVIOUS_WORKER_FAILURE_REQUIRED")
    raw=(PREVIOUS_QUAL/("private-"+DIRECTORS[1]+".log")).read_text(errors="replace")
    require("psycopg.errors.ReadOnlySqlTransaction: cannot execute CREATE TABLE in a read-only transaction" in raw
        and "await checkpointer.setup()" in raw,"EXACT_CHECKPOINT_FAILURE_REQUIRED")
    prior_overlay=q.jsonread(PREVIOUS_QUAL/"director-config-overlay.json")
    require(q.digest(PREVIOUS_QUAL/"director-config-overlay.json")==old["overlay_sha256"],"PREVIOUS_MODEL_OVERLAY_DRIFT")
    overlay=director_overlay(man,devinfo,live)
    require(overlay==prior_overlay and all(set(x)=={MODEL} for x in overlay.values()),"DIRECTOR_MODEL_AUTHORITY_DRIFT")
    for n in DIRECTORS:
        delta=cp.connection_delta(config(n,man))
        if delta:
            overlay.setdefault(n,{}).update(delta)
        emit("DIRECTOR_CLIENT_READONLY_OPTION_RECONCILED",{"role":n,"keys":sorted(delta)})
    return overlay

def live_checkpoint_probe(role,rec,config,db):
    # Exact candidate image; no app lifespan, no worker loop, no providers.
    # All SQL inside cp.PROBE is SELECT; original DB network is not modified.
    ni=db["NetworkSettings"]["Networks"]["df-net"]
    from urllib.parse import urlsplit
    actual=urlsplit(config["DATABASE_URL"])
    require(actual.hostname in set(ni.get("Aliases") or [])|{a.DB} and actual.port in (None,5432),
        "DIRECTOR_LIVE_DB_ENDPOINT_REVIEW:"+role)
    # Supply only the connection configuration and synthetic auth for import.
    e={k:v for k,v in config.items() if k.startswith("PG") or k in ("DATABASE_URL","DF_DATABASE_URL","PYTHONPATH","DF_DIRECTOR_CHECKPOINTER_AUTO_SETUP")}
    e.update(JWT_SECRET=secrets.token_urlsafe(48),PYTHONDONTWRITEBYTECODE="1")
    name=q.PREFIX+"-dbprobe-"+role.removeprefix("df-svc-")
    require(q.run(*q.D,"inspect",name,check=False).returncode!=0,"PROBE_NAME_COLLISION")
    q.CREATED.append(name)
    runtime=q.jsonread(q.SOURCE/"source-evidence.json")["runtime"][role]
    args=["--rm","--pull=never","--network","df-net","--name",name,
        "--label","desifaces.run="+q.PREFIX,"--read-only","--tmpfs","/tmp",
        "--cap-drop","ALL","--security-opt","no-new-privileges","--cpus","0.25","--memory","512m",
        "--env-file",q.envfile("probe-"+role,e),"--entrypoint","python"]
    if runtime.get("user"):args+=["--user",runtime["user"]]
    if runtime.get("working_dir"):args+=["--workdir",runtime["working_dir"]]
    result=q.run(*q.D,"run",*args,rec["image"],"-c",cp.PROBE,timeout=60)
    result=json.loads(result.decode().splitlines()[-1])
    emit("DIRECTOR_PRODUCTION_CONNECTION",{"role":role,**cp.public_result(result)})
    require(cp.is_ready(result,ni["IPAddress"]),"DIRECTOR_PRODUCTION_CHECKPOINT_CONNECTION_NOT_READY:"+role)
    return True

def restore(db,backup,pw):
    n=q.create("db",db["Image"],["--cpus","0.75","--memory","1g","--network-alias","desifaces-db",
        "--env-file",q.envfile("db",{"POSTGRES_USER":"desifaces_admin","POSTGRES_DB":"desifaces","POSTGRES_PASSWORD":pw})])
    for _ in range(60):
        if not q.run(*q.D,"exec",n,"pg_isready","-h","127.0.0.1","-U","desifaces_admin","-d","desifaces",check=False).returncode:break
        time.sleep(2)
    else:raise RuntimeError("CLONE_DB_NOT_READY")
    with Path(backup["path"]).open("rb") as fd,(q.OUT/"private-restore.log").open("wb") as log:
        subprocess.run([*q.D,"exec","-i",n,"pg_restore","--exit-on-error","--single-transaction","--no-owner","--no-privileges","-U","desifaces_admin","-d","desifaces"],stdin=fd,stdout=log,stderr=subprocess.STDOUT,timeout=900,check=True)
    schema=q.run(*q.D,"exec",n,"pg_dump","--schema-only","--no-owner","--no-privileges","-U","desifaces_admin","-d","desifaces",timeout=120)
    require(b.normalize(schema)==b.normalize((h.QUAL/"current-production-schema.sql").read_bytes()),"PREVIOUS_BACKUP_SCHEMA_DRIFT")
    q.run(*q.D,"exec","-i",n,"psql","-X","-q","-v","ON_ERROR_STOP=1","-U","desifaces_admin","-d","desifaces",
        data=q.DDL.read_bytes()+b"\nSET application_name='desifaces_prod_route_pilot_migration';\n"+(q.PRE/"additive-pilot-route.sql").read_bytes(),timeout=180)
    return n
def schema_dump(db,live=False):
    if live:return q.run(*q.D,"exec",db,"sh","-ec",'pg_dump --schema-only --no-owner --no-privileges --lock-wait-timeout=5000 -U "$POSTGRES_USER" -d "$POSTGRES_DB"',timeout=120)
    return q.run(*q.D,"exec",db,"pg_dump","--schema-only","--no-owner","--no-privileges","-U","desifaces_admin","-d","desifaces",timeout=120)
def clone_app(canon,spec,man,overlay,pw,secret,internal,aliases):
    role=spec["role"];name=q.PREFIX+"-"+canon.removeprefix("df-");payload=copy.deepcopy(spec["payload"])
    original=dict(x.split("=",1) for x in payload["Env"]);original.update(overlay.get(canon,{}))
    e=q.clone_env(original,pw,secret,aliases)
    # Preserve the presence/absence of Director model/provider configuration.
    # Synthetic credentials only replace existing nonempty provider keys.
    if canon in DIRECTORS:
        if not original.get(KEY,"").strip():e.pop(KEY,None)
        else:e[KEY]=secret
    e.update(DF_PAYMENT_GATEWAY_ENABLED="false",DF_APPLE_IAP_ENABLE="false",DF_GOOGLE_PLAY_IAP_ENABLE="false",
        GOOGLE_PLAY_VALIDATE_PURCHASES="0",DF_PRICING_INTERNAL_BEARER=internal,SVC_TO_SVC_BEARER=internal)
    if role in ("music","music-worker"):e.update(AZURE_STORAGE_AUTO_CREATE_CONTAINER="false",FAL_KEY="isolated-test")
    if role=="pricing":e["DF_OFFLINE_PRICING_ACCEPTANCE"]="1"
    if role=="assistant":e.update(OPENAI_API_KEY=secret,DF_OFFLINE_GATEWAY_ACCEPTANCE="1")
    payload["Env"]=[k+"="+v for k,v in e.items()]
    payload["Labels"]={"desifaces.run":q.PREFIX,"desifaces.purpose":"offline-worker-qualification"}
    host=payload["HostConfig"];host["PortBindings"]={};host["NetworkMode"]=q.NET
    host["RestartPolicy"]={"Name":"no"};host["DeviceRequests"]=[]
    host["NanoCpus"]=300000000 if spec["worker"] else 400000000
    host["Memory"]=(1536 if role=="web" else 1024)*1024**2;host["PidsLimit"]=256
    payload["Healthcheck"]={"Test":["NONE"]}
    mounts=[]
    shared=set(q.candidate_shared_mounts(man["services"]["df-web-dev" if canon=="df-web-prod" else canon]))
    for m in host["Mounts"]:
        if m["Type"]=="volume":
            mounts.append({"Type":"volume","Target":m["Target"],"ReadOnly":m.get("ReadOnly",False)})
        elif m["Type"]=="bind" and (m["Source"],m["Target"]) in shared and m["ReadOnly"]:mounts.append(m)
        elif m["Type"]=="bind" and m["Target"]=="/host_tmp" and m["ReadOnly"]:
            scratch=q.OUT/"empty-scratch";scratch.mkdir(exist_ok=True)
            mounts.append({"Type":"bind","Source":str(scratch),"Target":m["Target"],"ReadOnly":True})
        else:raise RuntimeError("UNAPPROVED_OFFLINE_MOUNT:"+canon)
    host["Mounts"]=mounts
    require(not host.get("Privileged") and not host.get("Devices"),"OFFLINE_PRIVILEGE")
    require(q.run(*q.D,"inspect",name,check=False).returncode!=0,"OFFLINE_NAME_COLLISION")
    q.CREATED.append(name)
    p=q.run("sudo","-n","curl","-sS","--unix-socket","/var/run/docker.sock","-H","Content-Type: application/json","-X","POST","--data-binary","@-","-w","\n%{http_code}","http://localhost/containers/create?name="+name,
        data=json.dumps(payload).encode(),timeout=90,check=False)
    body,sep,status=p.stdout.rpartition(b"\n")
    if p.returncode or not sep or status!=b"201":
        (q.OUT/("private-create-"+canon+".log")).write_bytes(body+b"\n"+p.stderr)
        raise RuntimeError("OFFLINE_CONTAINER_CREATE:"+canon)
    c=q.inspect(name)
    require(c["Image"]==payload["Image"] and c["HostConfig"]["NetworkMode"]==q.NET and not c["HostConfig"].get("PortBindings") and not c["State"]["Running"],"OFFLINE_CONTAINER_IDENTITY:"+canon)
    for m in c.get("Mounts",[]):
        if m["Type"]=="volume":require(m["Name"] not in q.LIVE_VOLUMES and re.fullmatch(r"[a-f0-9]{64}",m["Name"]),"OFFLINE_VOLUME_NOT_ANONYMOUS")
        elif m["Type"]=="bind":require(not m["RW"] and ((m["Source"],m["Destination"]) in shared or m["Source"]==str(q.OUT/"empty-scratch")),"OFFLINE_BIND_DRIFT")
        else:raise RuntimeError("OFFLINE_MOUNT_TYPE")
    q.run(*q.D,"start",name)
    require(set(q.inspect(name)["NetworkSettings"]["Networks"])=={q.NET},"OFFLINE_NETWORK_DRIFT")
    return name
def log_worker(name,canon):
    p=q.run(*q.D,"logs","--tail","150",name,check=False)
    data=p.stdout+b"\n"+p.stderr;(q.OUT/("private-"+canon+".log")).write_bytes(data)
    raw=data.decode(errors="replace")
    classes=sorted(set(re.findall(r"\b(?:[A-Za-z_][A-Za-z0-9_]*(?:Error|Exception)|ReadOnlySqlTransaction|creative_director_llm_not_configured|DF_DIRECTOR_LLM_MODEL_required)\b",raw)))
    c=q.inspect(name)["State"]
    emit("WORKER_RUNTIME_DIAGNOSTIC",{"role":canon,"running":c["Running"],"exit_code":c["ExitCode"],"oom":c["OOMKilled"],"exception_types":classes,"log_bytes":len(data),
        "missing_modules":sorted(set(re.findall(r"No module named ['\"]([A-Za-z0-9_.]+)['\"]",raw))),
        "error_signals":[label for label,pattern in (
            ("credential_missing",r"(?i)(api[_ ]key|credential).{0,80}(missing|required|not set|not configured)"),
            ("database_auth",r"(?i)password authentication failed"),("missing_relation",r"(?i)relation .{0,100} does not exist"),
            ("connection_refused",r"(?i)connection refused"),("configuration_missing",r"creative_director_llm_not_configured|DF_DIRECTOR_LLM_MODEL_required"),("checkpoint_read_only",r"ReadOnlySqlTransaction|read-only transaction")
        ) if re.search(pattern,raw)]})
    return c,classes
def director_ready(name,port):
    code="""import json,sys,urllib.request
with urllib.request.urlopen('http://127.0.0.1:'+sys.argv[1]+'/api/health',timeout=5) as r:
 j=json.load(r);print(json.dumps({'runtime_ready':j.get('runtime_ready') is True,'llm_configured':j.get('llm_configured') is True,'configuration_error_present':bool(j.get('configuration_error'))}))
"""
    r=q.run(*q.D,"exec",name,"python","-c",code,str(port),check=False,timeout=15)
    require(r.returncode==0,"DIRECTOR_HEALTH_RUNTIME_PROBE")
    result=json.loads(r.stdout);emit("DIRECTOR_GRAPH_READINESS",result)
    require(result=={"runtime_ready":True,"llm_configured":True,"configuration_error_present":False},"DIRECTOR_GRAPH_NOT_READY")
def self_test():
    cp.self_test()
    import unittest.mock as mock
    # Exercise the real overlay policy: no DEV credential is exported, and
    # only missing keys get populated from one established production authority.
    d={n:{"image":"frozen-"+n,"model":"approved-dev-model","credential_present":True} for n in DIRECTORS}
    src={"runtime":{n:{"image":d[n]["image"]} for n in DIRECTORS}}
    e={DIRECTORS[0]:{MODEL:"approved-dev-model",KEY:"test-production-key"},
       DIRECTORS[1]:{MODEL:"",KEY:""}}
    old_plan=q.PLAN;q.PLAN={"production_routes":{"director":"old-director"}}
    try:
        fake=lambda n:{"Config":{"Env":[MODEL+"=approved-dev-model",KEY+"=test-production-key"]}}
        with mock.patch.object(q,"jsonread",return_value=src),mock.patch.object(q,"inspect",side_effect=fake),mock.patch.object(sys.modules[__name__],"config",side_effect=lambda n,m:e[n]):
            overlay=director_overlay({},d,["old-director"])
            assert overlay=={DIRECTORS[1]:{MODEL:"approved-dev-model",KEY:"test-production-key"}}
            e[DIRECTORS[1]]={MODEL:"different-model",KEY:"test-production-key"}
            try:director_overlay({},d,["old-director"])
            except RuntimeError as exc:assert str(exc)=="CANDIDATE_DIRECTOR_MODEL_CONFLICT"
            else:raise AssertionError("CONFLICTING_MODEL_ACCEPTED")
    finally:q.PLAN=old_plan
    emit("WORKER_QUALIFICATION_POLICY_TESTS")
def main():
    os.umask(0o077)
    if sys.argv[1:]==["--self-test"]:self_test();return
    if sys.argv[1:]==["--collect-dev"]:dev();return
    require(len(sys.argv)==2 and socket.gethostname().split(".")[0]==q.LOCK["production"]["host"],"PRODUCTION_HOST_REQUIRED")
    import fcntl
    lock=(HOME/".desifaces-production-cutover.lock").open("a");fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
    q.OUT=Path(tempfile.mkdtemp(prefix="desifaces-checkpoint-worker-qualification-",dir=HOME))
    q.PREFIX="df-workerq-"+secrets.token_hex(5);out={"qualification":"FAIL","cleanup":False}
    emit("WORKER_QUALIFICATION_DIRECTORY",str(q.OUT))
    prior=q.jsonread(FAILED/"journal.json")
    require(prior["phase"]=="ROLLED_BACK" and prior["migration_committed"] and not prior["rollback_errors"],"VERIFIED_ROLLBACK_REQUIRED")
    q.CANDIDATE=h.CANDIDATE;q.PLAN=q.jsonread(q.STAGE/"candidate-manifest.json")
    q.LIVE_SNAPSHOT=snapshot();require(q.LIVE_SNAPSHOT=={**prior["old_apps"],**prior["data_ids"]},"LIVE_ROLLBACK_IDENTITY_DRIFT")
    db=q.verify_live()
    q.LIVE_VOLUMES={m["Name"] for n in q.LIVE_SNAPSHOT for m in q.inspect(n).get("Mounts",[]) if m["Type"]=="volume"}
    require(int(re.search(r"MemAvailable:\s+(\d+)",Path("/proc/meminfo").read_text()).group(1))>=20*1024*1024 and shutil.disk_usage("/").free>=15*1024**3,"PRODUCTION_RESOURCE_HEADROOM")
    qual=q.jsonread(h.QUAL/"production-auth-qualification-receipt.json")
    inventory=q.jsonread(a.HANDOVER)
    require(qual["isolated_acceptance"]=="PASS" and all(v=="PASS" for v in qual["results"].values()) and inventory["qualification_sha256"]==q.digest(h.QUAL/"production-auth-qualification-receipt.json"),"PRIOR_QUALIFICATION_LOCK")
    man=q.jsonread(h.CANDIDATE/"inactive-release-manifest.json");final=q.jsonread(h.CANDIDATE/"final-container-set.json");receipt=q.jsonread(h.CANDIDATE/"candidate-image-receipt.json")
    q.validate_candidate(man,final,receipt,db)
    hashes=qual["candidate_manifest_sha256"]
    require(all(q.digest(h.CANDIDATE/k)==v for k,v in hashes.items()),"QUALIFIED_MANIFEST_DRIFT")
    require(q.digest(q.DDL)==qual["migration"]["ddl_sha256"] and q.digest(q.PRE/"additive-pilot-route.sql")==qual["migration"]["route_sha256"],"MIGRATION_SOURCE_DRIFT")
    backup=prior["fresh_backup"];require(q.digest(Path(backup["path"]))==backup["sha256"],"QUIESCENT_BACKUP_DRIFT")
    before_schema=schema_dump(a.DB,True)
    require(a.ng_hash()==prior["original_ingress_sha256"],"CURRENT_INGRESS_DRIFT")
    out.update(candidate_manifest_sha256=hashes,prior_journal_sha256=q.digest(FAILED/"journal.json"),backup_sha256=backup["sha256"])
    try:
        devinfo=q.jsonread(Path(sys.argv[1]))
        overlay=checkpoint_overlay(man,devinfo,q.LIVE_SNAPSHOT)
        overlay_file=q.OUT/"director-config-overlay.json";save(overlay_file,overlay)
        out["overlay_sha256"]=q.digest(overlay_file);out["overlay_keys"]={n:sorted(v) for n,v in overlay.items()}
        out["previous_worker_receipt_sha256"]=q.digest(PREVIOUS_QUAL/"worker-qualification-receipt.json")
        out["dev_checkpoint_ready"]=all(devinfo[n]["checkpoint_ready"] for n in DIRECTORS)
        out["live_checkpoint_ready"]={}
        # Test actual production connection before running any worker. No real
        # jobs can be polled and no table creation occurs during this probe.
        for n in DIRECTORS:
            out["live_checkpoint_ready"][n]=live_checkpoint_probe(n,man["services"][n],
                {**config(n,man),**overlay.get(n,{})},db)
        emit("PRODUCTION_DIRECTOR_CHECKPOINT_CONNECTIONS_READWRITE")
        net=q.PREFIX+"-net";q.run(*q.D,"network","create","--internal","--label","desifaces.run="+q.PREFIX,net);q.NET=net
        ni=json.loads(q.run(*q.D,"network","inspect",net))[0];require(ni["Internal"] and not ni.get("Containers"),"OFFLINE_NETWORK_REQUIRED")
        pw=secrets.token_urlsafe(32);secret=secrets.token_urlsafe(48);internal=secrets.token_urlsafe(48)
        clone=restore(db,backup,pw)
        restored=schema_dump(clone)
        if b.normalize(before_schema)!=b.normalize(restored):
            (q.OUT/"private-live-schema.sql").write_bytes(before_schema);(q.OUT/"private-clone-schema.sql").write_bytes(restored)
            raise RuntimeError("POSTMIGRATION_SCHEMA_NOT_EQUIVALENT")
        out["postmigration_schema_sha256"]=hashlib.sha256(b.normalize(before_schema)).hexdigest()
        require(out["postmigration_schema_sha256"]==q.jsonread(PREVIOUS_QUAL/"worker-qualification-receipt.json")["postmigration_schema_sha256"],"PREVIOUS_POSTMIGRATION_SCHEMA_DRIFT")
        emit("ALREADY_COMMITTED_SCHEMA_EQUIVALENCE")
        checkpoint_tables=[("public",x) for x in ("checkpoint_migrations","checkpoints","checkpoint_blobs","checkpoint_writes")]
        # Existing checkpoint migrations and customer graph state must not change.
        before_checkpoints=b.fingerprint(clone,checkpoint_tables)
        route=b.approved_route((q.PRE/"additive-pilot-route.sql").read_text())
        live_snapshot=b.pilot_snapshot(a.DB);clone_snapshot=b.pilot_snapshot(clone)
        for snap in (live_snapshot,clone_snapshot):
            require(b.expected_route_metadata(snap["locale"]["meta_json"],route)==snap["locale"]["meta_json"],"APPROVED_ROUTE_NOT_PRESENT")
        emit("PILOT_CONFIGURATION_PRESENT_NO_REAPPLY")
        q.create("redis",q.inspect(a.REDIS)["Image"],["--cpus","0.2","--memory","256m","--network-alias","desifaces-redis"],["redis-server","--save","","--appendonly","no"])
        a.stamp=q.PREFIX;a.directory=q.OUT;a.journal={"network":q.NET,"data_volumes":list(q.LIVE_VOLUMES)}
        specs,_=a.build_specs(man,final,qual,inventory)
        aliases={x for vs in inventory["proposed_candidate_aliases"].values() for x in vs}|{"desifaces-db","desifaces-redis"}
        running={}
        # Start exact pinned architecture; all traffic is internal to this network.
        order=["df-svc-core","df-svc-pricing"]+[n for n,s in specs.items() if not s["worker"] and n not in ("df-svc-core","df-svc-pricing")]
        for canon in order:running[canon]=clone_app(canon,specs[canon],man,overlay,pw,secret,internal,aliases)
        director_ok=True
        for canon in order:
            s=specs[canon];name=running[canon];web=canon=="df-web-prod"
            require(q.check(name,s["port"],"/auth/login" if web else "/api/health",web,attempts=35),"OFFLINE_API_HEALTH:"+canon)
            if canon=="df-svc-director":
                try:director_ready(name,s["port"])
                except Exception:
                    log_worker(name,canon)
                    director_ok=False
                    emit("DIRECTOR_GRAPH_READY","FAIL")
            emit("OFFLINE_API_HTTP_READY",canon)
        roles=[n for n,s in specs.items() if s["worker"]];require(len(roles)==14,"WORKER_ROLE_COUNT")
        # Verify every actual configured worker, including the Director command.
        # All 14 remain running for consecutive observations, not merely import.
        worker_names={}
        for canon in roles:
            try:
                worker_names[canon]=clone_app(canon,specs[canon],man,overlay,pw,secret,internal,aliases)
                emit("OFFLINE_WORKER_STARTED",canon)
            except Exception as e:
                emit("OFFLINE_WORKER_START_ERROR",{"role":canon,"type":type(e).__name__})
                name=q.PREFIX+"-"+canon.removeprefix("df-")
                if name in q.CREATED and q.run(*q.D,"inspect",name,check=False).returncode==0:
                    if q.inspect(name)["Config"]["Labels"].get("desifaces.run")==q.PREFIX:log_worker(name,canon)
        outcome={};starts={}
        for attempt in range(1,4):
            time.sleep(15)
            for canon in roles:
                name=worker_names.get(canon)
                if not name:outcome[canon]="FAIL";continue
                state,classes=log_worker(name,canon)
                top=q.run(*q.D,"top",name,check=False,timeout=15)
                first=starts.setdefault(canon,state["StartedAt"])
                healthy=state["Running"] and not state["OOMKilled"] and state["StartedAt"]==first and top.returncode==0 and len(top.stdout.splitlines())>=2
                if any(x in classes for x in ("creative_director_llm_not_configured","DF_DIRECTOR_LLM_MODEL_required","ModuleNotFoundError","ImportError","UndefinedTableError","InvalidPasswordError","ReadOnlySqlTransaction")):healthy=False
                outcome[canon]="PASS" if healthy and outcome.get(canon,"PASS")=="PASS" else "FAIL"
            emit("WORKER_OBSERVATION_ROUND",{"round":attempt,"passing":sum(v=="PASS" for v in outcome.values()),"total":14})
        out["workers"]=outcome;out["director_runtime_ready"]=director_ok
        require(director_ok,"DIRECTOR_GRAPH_NOT_READY")
        require(set(outcome)==set(roles) and all(x=="PASS" for x in outcome.values()),"ONE_OR_MORE_WORKER_STARTUP_FAILURES")
        emit("ALL_14_WORKER_PROCESSES_STABLE")
        # Probe the actual running worker and API checkpoint pools. In the clone
        # they must confirm readiness after the worker's real setup call.
        out["offline_checkpoint_ready"]={}
        for n in DIRECTORS:
            name=running[n] if n==DIRECTORS[0] else worker_names[n]
            response=json.loads(q.run(*q.D,"exec",name,"python","-c",cp.PROBE,timeout=45).decode().splitlines()[-1])
            emit("OFFLINE_DIRECTOR_CHECKPOINT",{"role":n,**cp.public_result(response)})
            require(cp.is_ready(response),"OFFLINE_CHECKPOINT_NOT_READY:"+n)
            out["offline_checkpoint_ready"][n]=True
        require(b.normalize(schema_dump(clone))==b.normalize(restored),"WORKER_STARTUP_SCHEMA_CHANGED")
        require(b.fingerprint(clone,checkpoint_tables)==before_checkpoints,"EXISTING_DIRECTOR_CHECKPOINT_DATA_CHANGED")
        out["checkpoint_schema_and_rows_unchanged"]=True
        emit("DIRECTOR_CHECKPOINT_SCHEMA_AND_ORIGINAL_ROWS_UNCHANGED")
        out["qualification"]="PASS"
    except Exception as exc:
        (q.OUT/"private-qualification-error.log").write_text(traceback.format_exc())
        emit("WORKER_QUALIFICATION_ERROR",str(exc) if re.fullmatch(r"[A-Za-z0-9_:.-]{1,200}",str(exc)) else type(exc).__name__)
    finally:
        q.cleanup();out["cleanup"]="OFFLINE_CLEANUP_REVIEW" not in q.BLOCKERS
        out["live_runtime_unchanged"]=snapshot()==q.LIVE_SNAPSHOT and a.ng_hash()==prior["original_ingress_sha256"]
        out["live_schema_unchanged"]=b.normalize(schema_dump(a.DB,True))==b.normalize(before_schema)
        out["live_database_modified_by_rehearsal"]=False
        out["candidate_unchanged"]=all(q.digest(h.CANDIDATE/k)==v for k,v in hashes.items())
        if not all(out[k] for k in ("cleanup","live_runtime_unchanged","live_schema_unchanged","candidate_unchanged")):out["qualification"]="FAIL"
        save(q.OUT/"worker-qualification-receipt.json",out)
        emit("WORKER_QUALIFICATION_RECEIPT",str(q.OUT/"worker-qualification-receipt.json"))
        emit("LIVE_PRODUCTION_CONTAINERS_UNCHANGED","PASS" if out["live_runtime_unchanged"] else "FAIL")
        emit("ALL_WORKER_ISOLATED_QUALIFICATION",out["qualification"])
        emit("PRODUCTION_DEPLOYMENT","NOT_STARTED")
    require(out["qualification"]=="PASS","WORKER_QUALIFICATION_FAILED")
if __name__=="__main__":main()
