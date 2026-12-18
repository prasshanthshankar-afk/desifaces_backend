#!/usr/bin/env python3
"""Read-only final-cutover evidence. No new containers, app/DB writes or provider charges."""
import hashlib
import importlib.util
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT=Path(__file__).resolve().parent
spec=importlib.util.spec_from_file_location("qualification", ROOT/"qualify-consolidated-release.py")
q=importlib.util.module_from_spec(spec);spec.loader.exec_module(q)
PAIRS=[
("fcb8d748-0362-4cc5-96dd-4cacde209c49",82),
("eb83b94d-b07f-423b-9b79-8c19627b6a75",82),
("6bdf7772-20df-4422-af24-1f93b4f9a7aa",16),
("95e2c2e6-0285-4536-8009-07ef7b17cd45",16),
("a4a42a8c-3a11-46f3-ac16-bbe0b26bf312",16),
("6c573c6f-ed7b-4f41-86bf-4a2b624e0f52",16),
("1b731bd7-ac08-480f-8618-676953abe7a7",16),
("cd44a6ca-d3cb-4a48-8b5d-906987d814d1",16),
("4b1b9f03-e19b-4df5-9f0a-13e020f5d8bc",594)]
def sql(d,db,statement):
    return q.run(*d,"exec","-i",db,"sh","-ec",
        'psql -X -qAt -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$POSTGRES_DB"',
        data=("BEGIN READ ONLY; SET LOCAL statement_timeout='15s'; SET LOCAL lock_timeout='2s'; "+statement+"; ROLLBACK;").encode(),timeout=25).decode().strip()
def jsql(d,db,statement):
    return json.loads(sql(d,db,statement))
def check_receipt(r, man, directory):
    assert r["isolated_candidate_acceptance"]=="PASS" and r["activation_authorized"] is False
    assert r["qualification_automation_git_revision"]=="57122cd9a9f229e30f80fa1e9c23c0f6f155058b"
    assert r["pricing_contract_lock_sha256"]==q.digest(ROOT/"pricing-contract-lock.json")
    assert r["pricing_acceptance_script_sha256"]==q.digest(ROOT/"real-pricing-api-acceptance.py")
    assert Path(r["candidate_directory"]).resolve()==directory
    assert len(r["results"])==35 and all(v=="PASS" for v in r["results"].values())
    names={"inactive-release-manifest.json","final-container-set.json","candidate-image-receipt.json"}|{v["env_file"] for v in man["services"].values()}
    assert set(r["candidate_manifest_sha256"])==names
    assert all(Path(k).name==k and q.digest(directory/k)==v for k,v in r["candidate_manifest_sha256"].items())
def dev():
    d=["docker"]
    q.OUT=Path(tempfile.mkdtemp(prefix="desifaces-dev-final-evidence-",dir=q.HOME))
    q.D=d
    pairs=",".join("('%s'::uuid,%d)"%p for p in PAIRS)
    audit=sql(d,"desifaces-db",f"""WITH expected(id,credits) AS (VALUES {pairs}), actual AS (
    SELECT e.id,e.credits,r.status,count(l.id) FILTER(WHERE l.event_type='consume') AS consumes,
    COALESCE(sum(l.credits_delta) FILTER(WHERE l.event_type='consume'),0) AS consumed
    FROM expected e LEFT JOIN public.pricing_credit_reservations r ON r.id=e.id
    LEFT JOIN public.pricing_credit_ledger_events l ON l.reservation_id=e.id
    GROUP BY e.id,e.credits,r.status)
    SELECT count(*) FILTER(WHERE status='committed' AND consumes=1 AND consumed=-credits),COALESCE(sum(consumed),0) FROM actual""")
    assert audit=="9|-854","DEV_AUDITED_SETTLEMENTS_DRIFT"
    q.say("DEV_PREVIOUS_REAL_CONVERSATION_SETTLEMENTS=PASS:9:854")
    for n,expected in (("df-web-dev",q.LOCK["web"]["observed_dev_image"]),("df-svc-assistant",q.LOCK["backend"]["assistant_observed_dev_image"])):
        c=q.inspect(n)
        q.say("DEV_FROZEN_IMAGE="+n+":"+("MATCH" if c["Image"]==expected and c["State"]["Running"] else "DRIFT_REVIEW"))
    q.say("DEV_UI_AND_PROVIDER_ACCEPTANCE_REQUIRES_CORRELATED_SESSION_EVIDENCE")
    q.say("NEW_PROVIDER_GENERATION=NO")
def lease_age(db):
    results={}
    for table,col,value in (("pricing_credit_reservations","status","reserved"),
        ("studio_coach_refresh_runs","status","running"),("v3_studio_stage_attempts","state","running")):
        stamps=sql(q.D,db,f"""SELECT column_name FROM information_schema.columns
        WHERE table_schema='public' AND table_name='{table}' AND data_type LIKE 'timestamp%'
        AND column_name IN ('created_at','started_at','updated_at','expires_at','lease_expires_at','heartbeat_at','last_heartbeat_at','locked_until','lease_until') ORDER BY 1""").splitlines()
        expr=["count(*) AS total"]
        for s in stamps:
            assert re.fullmatch("[a-z_]+",s)
            cutoff="now()" if s in ("expires_at","lease_expires_at","locked_until","lease_until") else "now()-interval '24h'"
            expr += [f"count(*) FILTER(WHERE {s}<{cutoff}) AS {s}_past",f"count(*) FILTER(WHERE {s}>={cutoff}) AS {s}_current",f"count(*) FILTER(WHERE {s} IS NULL) AS {s}_null"]
        results[table]=jsql(q.D,db,f"SELECT row_to_json(x) FROM (SELECT {','.join(expr)} FROM public.{table} WHERE {col}='{value}') x")
    return results
def backup(db):
    if shutil.disk_usage(q.HOME).free<15*1024**3:raise RuntimeError("BACKUP_DISK_HEADROOM")
    path=q.OUT/"production-precutover.dump"
    with path.open("wb") as f,(q.OUT/"private-backup.log").open("wb") as err:
        subprocess.run([*q.D,"exec","-e","PGOPTIONS=-c default_transaction_read_only=on",
            db,"sh","-ec",'pg_dump -Fc --lock-wait-timeout=5000 -U "$POSTGRES_USER" -d "$POSTGRES_DB"'],
            stdout=f,stderr=err,timeout=900,check=True)
        f.flush();os.fsync(f.fileno())
    with path.open("rb") as f,(q.OUT/"backup-toc.txt").open("wb") as toc:
        subprocess.run([*q.D,"exec","-i",db,"pg_restore","--list"],stdin=f,stdout=toc,stderr=subprocess.PIPE,timeout=120,check=True)
    assert path.stat().st_size>0 and "TABLE DATA" in (q.OUT/"backup-toc.txt").read_text()
    return {"path":str(path),"sha256":q.digest(path),"bytes":path.stat().st_size,"archive_inventory":"PASS","fresh_restore_rehearsal":"NOT_PERFORMED"}
def main():
    assert __debug__
    os.umask(0o077)
    if sys.argv[1:]==["--dev"]:
        assert socket.gethostname().split(".")[0]=="desifaces-dev"
        dev();return
    assert len(sys.argv)==4
    assert socket.gethostname().split(".")[0]==q.LOCK["production"]["host"]
    q.CANDIDATE=Path(sys.argv[1]).resolve()
    qualification=Path(sys.argv[2]).resolve()
    assert q.CANDIDATE.parent==q.HOME and q.CANDIDATE.name.startswith("desifaces-consolidated-stage-")
    assert qualification.parent==q.HOME and qualification.name.startswith("desifaces-consolidated-pricing-recheck-")
    assert re.fullmatch("[0-9a-f]{40}",sys.argv[3])
    q.OUT=Path(tempfile.mkdtemp(prefix="desifaces-final-cutover-evidence-",dir=q.HOME))
    q.say("EVIDENCE_DIRECTORY="+str(q.OUT))
    q.PLAN=q.jsonread(q.STAGE/"candidate-manifest.json")
    db=q.verify_live();dbn=q.LOCK["production"]["database_container"]
    q.LIVE_SNAPSHOT={n:q.inspect(n)["Id"] for n in q.run(*q.D,"ps","--format","{{.Names}}").decode().splitlines()}
    man=q.jsonread(q.CANDIDATE/"inactive-release-manifest.json")
    final=q.jsonread(q.CANDIDATE/"final-container-set.json")
    receipt=q.jsonread(q.CANDIDATE/"candidate-image-receipt.json")
    r=q.jsonread(qualification/"qualification-receipt.json")
    q.validate_candidate(man,final,receipt,db)
    check_receipt(r,man,q.CANDIDATE)
    q.say("FROZEN_ISOLATED_QUALIFICATION_PARITY=PASS")
    ev=q.cutover_evidence()
    q.say("QUEUE_STATUS_INVENTORY="+json.dumps(ev["status_inventory"]))
    q.say("QUEUE_QUERY_ERRORS="+json.dumps(ev["query_errors"]))
    ages=lease_age(dbn)
    q.say("CURRENT_LEASE_AGE_INVENTORY="+json.dumps(ages))
    locks=jsql(q.D,dbn,"""SELECT row_to_json(q) FROM (
    SELECT count(*) FILTER(WHERE state='idle in transaction') AS idle_in_transaction,
    count(*) FILTER(WHERE wait_event_type='Lock') AS lock_waiters,
    count(*) FILTER(WHERE xact_start<now()-interval '5 minutes') AS transactions_over_5min
    FROM pg_stat_activity WHERE datname=current_database() AND pid<>pg_backend_pid()) q""")
    q.say("CURRENT_DATABASE_LOCK_INVENTORY="+json.dumps(locks))
    # Only key presence/equality: no production credentials ever emitted.
    old=q.env(q.inspect(q.PLAN["production_routes"]["pricing"]))
    new=q.jsonread(q.CANDIDATE/man["services"]["df-svc-pricing"]["env_file"])
    payment={}
    for k in sorted(set(old)|set(new)):
        if k.startswith(("DF_PAYMENT_","DF_APPLE_IAP_","DF_GOOGLE_PLAY_","GOOGLE_PLAY_","STRIPE_")):
            payment[k]="MATCH" if old.get(k)==new.get(k) else "REVIEW_DIFFERENCE"
    q.say("PRODUCTION_PAYMENT_CONFIGURATION_COMPARISON="+json.dumps(payment))
    counts={}
    for t in ("billing_entitlements","payment_plan_subscriptions","apple_iap_transactions","google_play_iap_purchases","pricing_credit_accounts","pricing_credit_ledger_events"):
        counts[t]=int(sql(q.D,dbn,f"SELECT count(*) FROM public.{t}"))
    q.say("PRODUCTION_BILLING_RECORD_COUNTS="+json.dumps(counts))
    # Save rollback ingress contents privately on production. Never reload nginx here.
    ingress="/etc/nginx/sites-enabled/desifaces-production-ingress.conf"
    config=q.run("sudo","-n","cat",ingress)
    (q.OUT/"existing-production-ingress.conf").write_bytes(config)
    assert hashlib.sha256(config).hexdigest()==ev["ingress"]["ingress_config_sha256"]
    q.say("EXISTING_INGRESS_BACKUP_AND_CONFIG_TEST="+ev["ingress"]["nginx_config_test"])
    schema=q.run(*q.D,"exec",dbn,"sh","-ec",
        'pg_dump --schema-only --no-owner --no-privileges --lock-wait-timeout=5000 -U "$POSTGRES_USER" -d "$POSTGRES_DB"',timeout=120)
    (q.OUT/"current-production-schema.sql").write_bytes(schema)
    def normalize(data):
        return b"\n".join(line for line in data.splitlines() if not line.startswith((b"\\restrict ",b"\\unrestrict ")))
    baseline_schema=q.BASE.with_name("production-schema.sql")
    schema_match=baseline_schema.is_file() and normalize(schema)==normalize(baseline_schema.read_bytes())
    q.say("PRODUCTION_SCHEMA_BASELINE_PARITY="+("PASS" if schema_match else "REVIEW_REQUIRED"))
    b=backup(dbn)
    q.say("FRESH_PRECUTOVER_BACKUP_ARCHIVE_INVENTORY=PASS")
    q.say("BACKUP_SHA256="+b["sha256"])
    assert q.verify_live()["Id"]==db["Id"]
    now={n:q.inspect(n)["Id"] for n in q.run(*q.D,"ps","--format","{{.Names}}").decode().splitlines()}
    assert now==q.LIVE_SNAPSHOT
    check_receipt(r,man,q.CANDIDATE)
    out={"automation_git_revision":sys.argv[3],"qualification_receipt":str(qualification/"qualification-receipt.json"),
         "candidate_manifest_sha256":r["candidate_manifest_sha256"],"queue":ev,"lease_ages":ages,
         "database_locks":locks,"production_schema_baseline_match":schema_match,"payment_configuration":payment,"billing_record_counts":counts,"backup":b,
         "blockers":r["blockers"],"activation_authorized":False,"live_db_modified":False}
    (q.OUT/"cutover-evidence-receipt.json").write_text(json.dumps(out,indent=2))
    q.say("FINAL_CUTOVER_EVIDENCE_RECEIPT="+str(q.OUT/"cutover-evidence-receipt.json"))
    q.say("LIVE_PRODUCTION_CONTAINERS_UNCHANGED=PASS")
    q.say("NEW_DOCKER_CONTAINERS_CREATED=0")
    q.say("LIVE_DATABASE_MODIFIED=NO")
    q.say("PRODUCTION_DEPLOYMENT=NOT_STARTED")
if __name__=="__main__":main()
