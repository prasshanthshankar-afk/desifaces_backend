#!/usr/bin/env python3
"""Restore the verified production archive into a disposable, offline Postgres.
Never connects to, migrates, or writes to the live production database.
Captures key-only runtime configuration for later explicit reconciliation.
Run after DEV functional acceptance; resource use is capped but not zero.
"""
import datetime
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import socket
import subprocess
import sys
import time

PROD_HOST="desifaces-clean-os-20261110"
LIVE="df-pg-recovery-stage"
LIVE_DB="desifaces"
BASELINE=Path.home()/"desifaces-prod-baseline-20261216T181928Z"
EXPECTED_TABLES=192
REQUIRED=[
    ("core","users"),("core","sessions"),("public","artifacts"),("public","media_assets"),
    ("public","pricing_credit_accounts"),("public","pricing_credit_reservations"),
    ("public","pricing_credit_ledger_events"),("public","pricing_credit_lots"),
    ("public","billing_entitlements"),("public","payment_plan_subscriptions"),
    ("public","studio_jobs"),("public","v3_studio_workflows"),
]
D=["sudo","-n","docker"]

def run(*args):
    p=subprocess.run(args,stdout=subprocess.PIPE,stderr=subprocess.PIPE)
    if p.returncode:
        raise RuntimeError("COMMAND_FAILED:"+args[0]+":"+str(p.returncode))
    return p.stdout

def inspect(name):
    return json.loads(run(*D,"inspect",name))[0]

def schema_digest(path):
    # PostgreSQL pg_dump uses randomized psql restriction tokens in recent
    # releases. Exclude only those tokens, not schema statements or DDL.
    data=path.read_bytes()
    normalized=b"\n".join(line for line in data.splitlines()
                         if not line.startswith((b"\\restrict ",b"\\unrestrict ")))
    return hashlib.sha256(normalized).hexdigest()

def file_digest(path):
    h=hashlib.sha256()
    with path.open("rb") as f:
        for b in iter(lambda:f.read(1024*1024),b""):h.update(b)
    return h.hexdigest()

def inventory(out):
    records={}
    for name in run(*D,"ps","--format","{{.Names}}").decode().splitlines():
        c=inspect(name)
        cfg=c["Config"]; labs=cfg.get("Labels") or {}
        records[name]={"image":c["Image"],"revision":labs.get("org.opencontainers.image.revision"),
            "compose_service":labs.get("com.docker.compose.service"),
            "compose_project":labs.get("com.docker.compose.project"),
            "environment_keys":sorted({e.split("=",1)[0] for e in cfg.get("Env") or []}),
            "network_aliases":{n:v.get("Aliases") or [] for n,v in c["NetworkSettings"]["Networks"].items()},
            "ports":c["NetworkSettings"].get("Ports") or {},
            "mount_targets":sorted(m["Destination"] for m in c.get("Mounts",[]))}
    (out/"prod-runtime-key-inventory.json").write_text(json.dumps(records,indent=2))
    print("PROD_ENV_KEY_INVENTORY=PASS",flush=True)
    # No environment values, DSNs, credentials or user records are exported.

def main():
    if socket.gethostname().split(".")[0]!=PROD_HOST:
        raise SystemExit("Production host required")
    if os.environ.get("DF_PROD_RESTORE_REHEARSAL")!="confirmed":
        raise SystemExit("Run only after DEV acceptance and approval of capped offline rehearsal")
    os.umask(0o077)
    dump=BASELINE/"desifaces-production.dump"
    schema=BASELINE/"production-schema.sql"
    if not dump.is_file() or not schema.is_file() or not dump.stat().st_size or not schema.stat().st_size:
        raise RuntimeError("BACKUP_OR_SCHEMA_MISSING")
    live=inspect(LIVE)
    if not live["State"]["Running"] or "desifaces-db" not in live["NetworkSettings"]["Networks"]["df-net"]["Aliases"]:
        raise RuntimeError("PRODUCTION_BASELINE_MISMATCH")
    volume=[m for m in live["Mounts"] if m["Destination"]=="/var/lib/postgresql/data"]
    if len(volume)!=1 or volume[0].get("Name")!="desifaces-recovery-pg16-stage":
        raise RuntimeError("PRODUCTION_VOLUME_MISMATCH")
    # Only the immutable image ID is used in the disposable container.
    image=live["Image"]
    stamp=datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    nonce=secrets.token_hex(5)
    out=Path.home()/f"desifaces-prod-rehearsal-{stamp}-{nonce}"
    out.mkdir(mode=0o700)
    print("REHEARSAL_DIRECTORY="+str(out),flush=True)
    inventory(out)
    name="df-prod-offline-restore-"+nonce
    secretfile=out/"isolated.env"
    secretfile.write_text("POSTGRES_USER=desifaces_admin\nPOSTGRES_DB=desifaces\nPOSTGRES_PASSWORD="+secrets.token_urlsafe(32)+"\n")
    candidate_id=None
    original_ids={n:inspect(n)["Id"] for n in run(*D,"ps","--format","{{.Names}}").decode().splitlines()}
    before=file_digest(dump)
    try:
        candidate_id=run(*D,"run","-d","--pull=never","--network","none",
            "--cpus","0.75","--memory","1g","--pids-limit","128",
            "--name",name,"--env-file",str(secretfile),
            "--label","desifaces.purpose=offline-restore-rehearsal",image).decode().strip()
        c=inspect(candidate_id)
        if c["Image"]!=image or c["HostConfig"]["NetworkMode"]!="none" or c["HostConfig"].get("PortBindings"):
            raise RuntimeError("RESTORE_ISOLATION_FAILED")
        if any(m.get("Name")==volume[0]["Name"] or m.get("Source")==volume[0]["Source"] or m.get("Type")!="volume" for m in c.get("Mounts",[])):
            raise RuntimeError("RESTORE_MOUNT_ISOLATION_FAILED")
        for _ in range(90):
            if subprocess.run([*D,"exec",candidate_id,"pg_isready","-h","127.0.0.1","-U","desifaces_admin","-d",LIVE_DB],
                              stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL).returncode==0:
                break
            time.sleep(2)
        else:
            raise RuntimeError("ISOLATED_DB_STARTUP_FAILED")
        print("OFFLINE_POSTGRES_ISOLATION=PASS",flush=True)
        with dump.open("rb") as source,(out/"restore.log").open("wb") as log:
            subprocess.run([*D,"exec","-i",candidate_id,"pg_restore","--exit-on-error",
                "--single-transaction","--no-owner","--no-privileges",
                "-U","desifaces_admin","-d",LIVE_DB],stdin=source,stdout=log,stderr=subprocess.STDOUT,check=True)
        print("BACKUP_RESTORE=PASS",flush=True)
        def sql(q):
            return run(*D,"exec",candidate_id,"psql","-X","-qAt","-v","ON_ERROR_STOP=1",
                       "-U","desifaces_admin","-d",LIVE_DB,"-c",q).decode().strip()
        tables=int(sql("SELECT count(*) FROM pg_tables WHERE schemaname NOT IN ('pg_catalog','information_schema');"))
        if tables!=EXPECTED_TABLES:
            raise RuntimeError("RESTORED_TABLE_COUNT_MISMATCH:"+str(tables))
        counts={f"{s}.{t}":int(sql(f'SELECT count(*) FROM "{s}"."{t}";')) for s,t in REQUIRED}
        if any(n<=0 for n in counts.values()):
            raise RuntimeError("RESTORED_REQUIRED_TABLE_EMPTY")
        extensions=sql("SELECT extname||'='||extversion FROM pg_extension ORDER BY extname;").splitlines()
        with (out/"restored-schema.sql").open("wb") as f:
            subprocess.run([*D,"exec",candidate_id,"pg_dump","-U","desifaces_admin","-d",LIVE_DB,
                "--schema-only","--no-owner","--no-privileges"],stdout=f,check=True)
        # Schema and archive were captured separately, so a mismatch is a
        # review gate rather than justification for a destructive repair.
        schema_match=schema_digest(schema)==schema_digest(out/"restored-schema.sql")
        if before!=file_digest(dump):
            raise RuntimeError("BACKUP_CHANGED_DURING_RESTORE")
        for n,cid in original_ids.items():
            if inspect(n)["Id"]!=cid:
                raise RuntimeError("PRODUCTION_CONTAINER_ID_DRIFT:"+n)
        receipt={"source_archive":str(dump),"archive_sha256":before,"restored_tables":tables,
            "required_table_counts":counts,"extensions":extensions,"schema_text_match":schema_match,
            "role_acl_rehearsal":False,"migration_rehearsal":False,
            "live_database_modified":False,"production_container_replaced":False}
        (out/"restore-receipt.json").write_text(json.dumps(receipt,indent=2))
        print("RESTORED_TABLES="+str(tables),flush=True)
        print("RESTORED_REQUIRED_TABLE_COUNTS="+json.dumps(counts),flush=True)
        print("RESTORED_EXTENSIONS="+",".join(extensions),flush=True)
        print("RESTORED_SCHEMA_TEXT_MATCH="+("PASS" if schema_match else "REVIEW_REQUIRED"),flush=True)
        print("RESTORE_RECEIPT="+str(out/"restore-receipt.json"),flush=True)
    finally:
        secretfile.unlink(missing_ok=True)
        if not candidate_id:
            try:
                c=inspect(name)
            except RuntimeError:
                c=None
            if c and (c["Config"].get("Labels") or {}).get("desifaces.purpose")=="offline-restore-rehearsal" and c["Image"]==image:
                candidate_id=c["Id"]
        if candidate_id:
            run(*D,"rm","-fv",candidate_id)
    print("OFFLINE_RESTORE_CLEANUP=PASS",flush=True)
    print("LIVE_DATABASE_MODIFIED=NO",flush=True)
    print("PRODUCTION_SERVICE_REPLACED=NO",flush=True)
    print("PRODUCTION_DEPLOYMENT=NOT_STARTED",flush=True)

if __name__=="__main__":
    main()
