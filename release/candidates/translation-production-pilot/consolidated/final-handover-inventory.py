#!/usr/bin/env python3
"""Read-only ownership/route handover of the already qualified release.
No builds, restores, provider calls, DDL, starts, stops or public traffic changes.
"""
import importlib.util
import json
import os
import re
import socket
import subprocess
import sys
import tempfile
from pathlib import Path
from urllib.parse import urlsplit

ROOT=Path(__file__).resolve().parent
HOME=Path.home()
BASE="d7c0514cedf47ed3376675387f7fa96f563354f8"
DEV_ACCOUNT="user_apple_iap_test1@desifaces.ai"
CANDIDATE=HOME/"desifaces-consolidated-stage-auth-v47z_3dc"
QUAL=HOME/"desifaces-production-auth-qualification-3xhy26hh"
spec=importlib.util.spec_from_file_location("final_evidence",ROOT/"collect-final-cutover-evidence.py")
f=importlib.util.module_from_spec(spec)
spec.loader.exec_module(f)
q=f.q

def emit(key, value):
    q.say(key+"="+(value if isinstance(value,str) else json.dumps(value,sort_keys=True)))

def require(ok, code):
    if not ok:raise RuntimeError(code)

def dev():
    q.D=["docker"]
    db="desifaces-db"
    activation=HOME/"desifaces-dev-auth-qualification-8_uojlu9/dev-activation-receipt.json"
    r=q.jsonread(activation)
    require(r["dev_activation"]=="PASS","DEV_ACTIVATION_RECEIPT")
    starts={}
    for role in ("core","pricing","web"):
        name="df-web-dev" if role=="web" else "df-svc-"+role
        c=q.inspect(name)
        require(c["State"]["Running"] and c["Image"]==r["images"][role],"DEV_ACTIVE_IMAGE_DRIFT:"+role)
        starts[role]=c["State"]["StartedAt"]
    emit("DEV_AUTH_IMAGES_CURRENT","PASS")
    emit("DEV_AUTH_IMAGE_STARTS",starts)
    # Exact account, aggregate only. No access tokens or individual IDs exported.
    cutoff=max(starts.values())
    require(re.fullmatch(r"[0-9TZ:.+\-]+",cutoff),"START_TIMESTAMP")
    data=f.jsql(q.D,db,f"""WITH u AS (
        SELECT id FROM core.users WHERE lower(email)='{DEV_ACCOUNT}'
      ), entries AS (
        SELECT l.reservation_id,count(*) FILTER (WHERE l.event_type='consume') AS n,
           -coalesce(sum(l.credits_delta) FILTER (WHERE l.event_type='consume'),0) AS credits,
           min(l.created_at) FILTER (WHERE l.event_type='consume') AS consumed_at
        FROM public.pricing_credit_ledger_events l JOIN u ON l.user_id=u.id
        GROUP BY l.reservation_id
      ), actual AS (
        SELECT e.*,r.status FROM entries e LEFT JOIN public.pricing_credit_reservations r ON r.id=e.reservation_id
        WHERE e.n>0 AND e.consumed_at >= '2026-12-18 00:00:00 America/New_York'::timestamptz
      )
      SELECT json_build_object('account_count',(SELECT count(*) FROM u),
        'today_consumptions',coalesce(sum(n),0),'today_credits',coalesce(sum(credits),0),
        'today_committed_exactly_once',count(*) FILTER(WHERE n=1 AND status='committed'),
        'after_auth_start_consumptions',coalesce(sum(n) FILTER(WHERE consumed_at >= '{cutoff}'::timestamptz),0),
        'after_auth_start_credits',coalesce(sum(credits) FILTER(WHERE consumed_at >= '{cutoff}'::timestamptz),0),
        'after_auth_start_committed_exactly_once',count(*) FILTER(WHERE n=1 AND status='committed' AND consumed_at >= '{cutoff}'::timestamptz))
      FROM actual""")
    emit("DEV_CORRELATED_LEDGER",data)
    balance=f.jsql(q.D,db,f"""SELECT coalesce(json_agg(json_build_object('balance_credits',a.balance_credits,
       'reserved_credits',a.reserved_credits)), '[]'::json)
       FROM public.pricing_credit_accounts a JOIN core.users u ON u.id=a.user_id WHERE lower(u.email)='{DEV_ACCOUNT}'""")
    emit("DEV_ACCOUNT_BALANCE",balance)
    emit("DEV_DATABASE_CHANGED","NO")

WORKER=re.compile(r"(?i)\b(?:app\.workers\.[\w.]+|(?:[\w.]+\.)?studio_coach_refresh_worker|reservation_expirer|marketing_scheduler|celery|rq\s+worker)\b")
def worker_inventory(containers):
    result={}
    for name,c in containers.items():
        proc=q.run(*q.D,"top",c["Id"],check=False,timeout=12)
        if proc.returncode:
            proc=q.run(*q.D,"top",c["Id"],"-eo","pid,ppid,comm,args",check=False,timeout=12)
        if proc.returncode:
            result[name]={"process_observation":"UNAVAILABLE","pid":c["State"]["Pid"]}
            continue
        lines=proc.stdout.decode(errors="replace").splitlines()[1:]
        # Matches only worker module names; command arguments never printed.
        hits=sorted({m.group(0) for line in lines for m in WORKER.finditer(line)})
        result[name]={"process_observation":"OBSERVED" if lines else "EMPTY","process_count":len(lines),
                      "explicit_worker_modules":hits,
                      "restart":c["HostConfig"].get("RestartPolicy",{}).get("Name")}
    return result

def authority_inventory(man,final,containers):
    # Known aliases for planned isolated application network. Never include URL values,
    # credentials, paths, queries or external service names in output.
    names={}
    for name,c in containers.items():
        all_aliases={name}
        for n in c["NetworkSettings"]["Networks"].values():
            all_aliases.update(n.get("Aliases") or [])
        names[name]=all_aliases
    db=q.LOCK["production"]["database_container"]
    redis=q.LOCK["production"]["redis_container"]
    aliases={**{name:db for name in names[db]|{"desifaces-db"}},
             **{name:redis for name in names[redis]|{"desifaces-redis"}}}
    routes=q.PLAN["production_routes"]
    collisions=set()
    for role,old in routes.items():
        canon="df-web-prod" if role=="web" else "df-svc-"+role
        for a in {canon,"df-web-dev" if role=="web" else canon,"svc-"+role,role,old}|names[old]:
            if a in aliases and aliases[a]!=canon:collisions.add(a)
            aliases[a]=canon
    for a in collisions:aliases.pop(a,None)
    emit("ALIAS_COLLISION_COUNT",len(collisions))
    out={}
    for name,rec in man["services"].items():
        e=q.env(q.image(rec["image"]))
        e.update(q.jsonread(q.CANDIDATE/rec["env_file"]))
        internal={};review=[]
        for k,v in e.items():
            if not isinstance(v,str):continue
            u=k.upper()
            try:
                if v.startswith(("postgres://","postgresql://","postgresql+","redis://","rediss://","http://","https://")):
                    host=urlsplit(v).hostname or ""
                    db_redis=v.startswith(("postgres://","postgresql://","postgresql+","redis://","rediss://"))
                    if host in aliases:internal[k]=aliases[host]
                    elif db_redis or host.startswith(("df-","svc-","desifaces-")) or host in ("localhost","127.0.0.1","host.docker.internal"):
                        review.append(k)
                elif u in ("DB_HOST","POSTGRES_HOST","DATABASE_HOST","PGHOST","REDIS_HOST") and v:
                    if v in aliases:internal[k]=aliases[v]
                    else:review.append(k)
            except ValueError:
                review.append(k)
        cmd=q.contract(rec,q.image(rec["image"]))
        cmdtext=" ".join(str(x) for k in ("Entrypoint","Cmd") for x in (cmd.get(k) or []))
        switches={k:v.lower() for k,v in e.items() if isinstance(v,str)
            and re.search(r"WORKER|SCHEDULER|COORDINATOR|EXPIRER|AUTOCREATE|AUTO_CREATE",k,re.I)
            and v.lower() in ("true","false","1","0","yes","no","on","off")}
        out[name]={"internal_authorities":internal,"review_keys":sorted(set(review)),
            "explicit_worker_modules":sorted(set(m.group(0) for m in WORKER.finditer(cmdtext))),
            "worker_and_startup_switches":switches}
    return out,{n:sorted(a for a,v in aliases.items() if v==n) for n in set(aliases.values())}

def prod():
    q.CANDIDATE=CANDIDATE
    r=q.jsonread(QUAL/"production-auth-qualification-receipt.json")
    require(r["automation_git_revision"]==BASE and r["isolated_acceptance"]=="PASS" and r["candidate_unchanged"] and r["cleanup"] and r["live_container_identities_unchanged"],"EXACT_QUALIFICATION_REQUIRED")
    require(Path(r["candidate_directory"])==CANDIDATE,"CANDIDATE_PATH_DRIFT")
    require(all(v=="PASS" for v in r["results"].values()),"ISOLATED_RESULT_REVIEW")
    q.PLAN=q.jsonread(q.STAGE/"candidate-manifest.json")
    db=q.verify_live();dbn=q.LOCK["production"]["database_container"]
    containers={n:q.inspect(n) for n in q.run(*q.D,"ps","--format","{{.Names}}").decode().splitlines()}
    q.LIVE_SNAPSHOT={n:c["Id"] for n,c in containers.items()}
    man=q.jsonread(CANDIDATE/"inactive-release-manifest.json")
    final=q.jsonread(CANDIDATE/"final-container-set.json")
    receipt=q.jsonread(CANDIDATE/"candidate-image-receipt.json")
    q.validate_candidate(man,final,receipt,db)
    names={"inactive-release-manifest.json","final-container-set.json","candidate-image-receipt.json"}|{v["env_file"] for v in man["services"].values()}
    require(set(r["candidate_manifest_sha256"])==names and all(q.digest(CANDIDATE/k)==v for k,v in r["candidate_manifest_sha256"].items()),"CANDIDATE_HASH_DRIFT")
    shared=CANDIDATE/"effective-shared"
    actual={p.relative_to(shared).as_posix():q.digest(p) for p in shared.rglob("*") if p.is_file()}
    require(actual==receipt["effective_shared_sha256"],"SHARED_SOURCE_HASH_DRIFT")
    require(not r["payment"]["issues"] and not r["mount_resolution"]["unresolved"],"PAYMENT_MOUNT_REVIEW")
    require(q.digest(Path(r["mount_resolution"]["plan"]))==r["mount_resolution"]["sha256"],"MOUNT_PLAN_DRIFT")
    require(q.digest(Path(r["backup"]["path"]))==r["backup"]["sha256"],"BACKUP_HASH_DRIFT")
    require(q.digest(q.DDL)==r["migration"]["ddl_sha256"] and q.digest(q.PRE/"additive-pilot-route.sql")==r["migration"]["route_sha256"],"MIGRATION_SQL_DRIFT")
    ev=q.cutover_evidence()
    require(ev["ingress"]["nginx_config_test"]=="PASS" and ev["ingress"]["ingress_config_sha256"]==r["topology"]["ingress_sha256"],"INGRESS_DRIFT")
    emit("EXACT_APPROVED_MANIFEST_AND_SOURCE","PASS")
    emit("VERIFIED_EXISTING_BACKUP_AND_MIGRATIONS","PASS")
    emit("CURRENT_QUEUE_STATUS",ev["status_inventory"])
    emit("QUEUE_QUERY_ERRORS",ev["query_errors"])
    ages=f.lease_age(dbn);emit("CURRENT_LEASE_AGES",ages)
    locks=f.jsql(q.D,dbn,"""SELECT row_to_json(x) FROM (SELECT
      count(*) FILTER(WHERE wait_event_type='Lock') AS lock_waiters,
      count(*) FILTER(WHERE state='idle in transaction') AS idle_in_transaction,
      count(*) FILTER(WHERE xact_start<now()-interval '5 minutes') AS long_transactions
      FROM pg_stat_activity WHERE datname=current_database() AND pid<>pg_backend_pid()) x""")
    emit("CURRENT_LOCKS",locks)
    workers=worker_inventory(containers);emit("OBSERVED_WORKER_PROCESSES",workers)
    # Link stale attempts to canonical generation jobs, not merely timestamps.
    attempts=f.jsql(q.D,dbn,"""SELECT coalesce(json_agg(x),'[]'::json) FROM (
      SELECT a.state AS attempt_state,a.provider_service,
        (a.provider_job_ref IS NOT NULL) AS has_provider_reference,
        (a.generation_job_id IS NOT NULL) AS has_generation_job,
        j.state::text AS generation_job_state,s.state::text AS stage_state,
        count(*) AS count
      FROM public.v3_studio_stage_attempts a
      LEFT JOIN public.v3_generation_jobs j ON j.job_id=a.generation_job_id
      LEFT JOIN public.v3_studio_stage_runs s ON s.stage_run_id=a.stage_run_id
      WHERE a.state IN ('dispatching','queued','running')
      GROUP BY 1,2,3,4,5,6) x""")
    emit("ATTEMPT_OWNERSHIP_EVIDENCE",attempts)
    # to_jsonb allows older schema to report an absent correlation field safely.
    reservations=f.jsql(q.D,dbn,"""WITH holds AS (
      SELECT r.id,r.expires_at,to_jsonb(r) AS data FROM public.pricing_credit_reservations r WHERE r.status='reserved'
    ), summary AS (
      SELECT h.id,h.expires_at<now() AS expired,
       coalesce(h.data->>'studio_job_id',h.data->'meta'->>'studio_job_id',h.data->'meta_json'->>'studio_job_id',h.data->'metadata_json'->>'studio_job_id') AS job,
       (SELECT count(*) FROM public.pricing_credit_ledger_events l WHERE l.reservation_id=h.id AND l.event_type='consume') AS debits
      FROM holds h
    ) SELECT coalesce(json_agg(x),'[]'::json) FROM (
      SELECT s.expired,(s.job IS NOT NULL) AS has_job_reference,j.status::text AS linked_studio_status,
        s.debits,count(*) AS count FROM summary s LEFT JOIN public.studio_jobs j ON coalesce(to_jsonb(j)->>'id',to_jsonb(j)->>'job_id')=s.job GROUP BY 1,2,3,4
    ) x""")
    emit("RESERVATION_OWNERSHIP_EVIDENCE",reservations)
    auth,alias_plan=authority_inventory(man,final,containers)
    emit("INTERNAL_AUTHORITY_REVIEW", {k:v["review_keys"] for k,v in auth.items() if v["review_keys"]})
    # Capture exact network relationships privately; print only Docker network names
    # and planned candidate-to-service dependencies.
    network={n:{k:sorted(v.get("Aliases") or []) for k,v in c["NetworkSettings"]["Networks"].items()} for n,c in containers.items()}
    emit("DATA_SERVICE_NETWORKS",{n:network[n] for n in (dbn,q.LOCK["production"]["redis_container"])})
    emit("CANDIDATE_INTERNAL_DEPENDENCIES",auth)
    # Ports are proposed, not allocated. Live socket checks are repeated at cutover.
    ss=q.run("ss","-H","-ltn").decode()
    occupied={int(m.group(1)) for line in ss.splitlines() for m in [re.search(r":(\d+)\s",line)] if m}
    roles=sorted(q.PORTS)+["web"]
    ports={x:19000+i for i,x in enumerate(roles)}
    emit("PROPOSED_ALTERNATE_PORTS",ports)
    emit("ALTERNATE_PORT_CONFLICTS",sorted(set(ports.values())&occupied))
    require({n:q.inspect(n)["Id"] for n in q.run(*q.D,"ps","--format","{{.Names}}").decode().splitlines()}==q.LIVE_SNAPSHOT,"RUNTIME_CHANGED_DURING_INVENTORY")
    report={"qualification_sha256":q.digest(QUAL/"production-auth-qualification-receipt.json"),
            "manifest_sha256":r["candidate_manifest_sha256"],"workers":workers,"queue":ev,"ages":ages,"locks":locks,
            "attempts":attempts,"reservations":reservations,"internal_authorities":auth,"network_aliases":network,
            "proposed_candidate_aliases":alias_plan,"proposed_loopback_ports":ports,
            "port_conflicts":sorted(set(ports.values())&occupied),"activation_authorized":False}
    p=q.OUT/"handover-inventory.json";p.write_text(json.dumps(report,indent=2))
    emit("HANDOVER_INVENTORY",str(p))
    emit("LIVE_DATABASE_MODIFIED","NO")
    emit("NEW_CONTAINERS_CREATED","0")
    emit("PRODUCTION_DEPLOYMENT","NOT_STARTED")

def main():
    os.umask(0o077)
    require(sys.argv[1:] in (["--dev"],["--prod"]),"HOST_MODE_REQUIRED")
    isdev=sys.argv[1]=="--dev"
    require(socket.gethostname().split(".")[0]==("desifaces-dev" if isdev else q.LOCK["production"]["host"]),"WRONG_HOST")
    q.OUT=Path(tempfile.mkdtemp(prefix="desifaces-final-handover-",dir=HOME))
    try:dev() if isdev else prod()
    except Exception as exc:
        import traceback
        (q.OUT/"private-error.txt").write_text(traceback.format_exc())
        code=str(exc)
        emit("HANDOVER_ERROR",code if re.fullmatch(r"[A-Z0-9_:. -]+",code) else type(exc).__name__)
        emit("PRIVATE_EVIDENCE_DIRECTORY",str(q.OUT))
        raise SystemExit(2)

if __name__=="__main__":main()
