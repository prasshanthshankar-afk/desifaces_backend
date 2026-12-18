#!/usr/bin/env python3
"""Activate the exact previously qualified release on the original DB/Redis.
Maintenance and bounded rollback; no build, pull, restore, drop or manual job repair.
"""
import concurrent.futures
import copy
import fcntl
import hashlib
import importlib.util
import json
import os
import re
import secrets
import signal
import socket
import subprocess
import sys
import tempfile
import time
import traceback
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import urlsplit

HERE=Path(__file__).resolve().parent
HOME=Path.home()
def load(name,file):
    s=importlib.util.spec_from_file_location(name,HERE/file)
    m=importlib.util.module_from_spec(s);s.loader.exec_module(m);return m
h=load("handover","final-handover-inventory.py")
b=load("boundary","prepare-activation-boundary.py")
q=h.q;f=h.f
b.q=q;b.f=f
cp=load("checkpoint_contract","director-checkpoint-contract.py")
PREVIOUS_ACTIVATION=HOME/"desifaces-production-activation-fku4tsvh"
PREVIOUS_WORKER=HOME/"desifaces-postrollback-worker-qualification-q2ipgyz1"
resume_receipt=None;resume_overlay={};resume_directory=None
DB=q.LOCK["production"]["database_container"];REDIS=q.LOCK["production"]["redis_container"]
HANDOVER=HOME/"desifaces-final-handover-adflpoip/handover-inventory.json"
NGINX="/etc/nginx/sites-enabled/desifaces-production-ingress.conf"
EXPECTED_OLD={"web":13006,"core":18016,"fusion":18102,"face":18113,"audio":18104,
 "dashboard":18105,"fusion-extension":18106,"pricing":18119,"director":18111,"assistant":18112}
CACHE_TARGETS={"/var/cache/df_saree_drape_runs","/var/cache/df_saree_templates",
 "/var/cache/huggingface","/tmp/df_marketing_output"}
PROTECTED=[("public",x) for x in ("billing_entitlements","payment_plan_subscriptions","apple_iap_transactions",
 "google_play_iap_purchases","pricing_credit_accounts","pricing_credit_ledger_events","pricing_credit_reservations","pricing_credit_lots")]+[("core","users")]
stamp=None;directory=None;journal={}
def require(ok,code):
    if not ok:raise RuntimeError(code)
def emit(k,v="PASS"):h.emit(k,v)
def save():
    p=directory/"journal.json";tmp=p.with_suffix(".tmp")
    tmp.write_text(json.dumps(journal,indent=2,sort_keys=True));os.chmod(tmp,0o600)
    with tmp.open("rb") as fh:os.fsync(fh.fileno())
    os.replace(tmp,p)
def command(*a,**kw):return q.run(*a,**kw)
def docker(*a,**kw):return command(*q.D,*a,**kw)
def inspect(n):return q.inspect(n)
def exists(n):
    p=docker("inspect",n,check=False,timeout=15)
    return json.loads(p.stdout)[0] if p.returncode==0 else None
def live_names():return docker("ps","--format","{{.Names}}").decode().splitlines()
def root_read(p):return command("sudo","-n","cat",str(p))
def ng_hash():return hashlib.sha256(root_read(NGINX)).hexdigest()
def install_ingress(p):
    # Atomic replacement of the exact resolved site file, never a wildcard edit.
    target=command("sudo","-n","readlink","-f",NGINX).decode().strip()
    require(target.startswith("/etc/nginx/") and target==journal["nginx_real_path"],"NGINX_TARGET_DRIFT")
    tmp="/etc/nginx/.desifaces-cutover-"+journal["stamp"]+".tmp"
    command("sudo","-n","install","-o","root","-g","root","-m","644",str(p),tmp)
    command("sudo","-n","mv","-T",tmp,target)
    require(ng_hash()==hashlib.sha256(p.read_bytes()).hexdigest(),"INSTALLED_INGRESS_HASH_DRIFT")
    command("sudo","-n","nginx","-t",timeout=30)
    command("sudo","-n","systemctl","reload","nginx",timeout=30)
def nginx_configs(original,ports):
    old_to_new={old:ports[role] for role,old in EXPECTED_OLD.items()}
    pat=re.compile(r"proxy_pass http://127\.0\.0\.1:(\d+)(/?)\s*;")
    matches=pat.findall(original)
    require(sorted(int(x[0]) for x in matches)==sorted(old_to_new),"INGRESS_ROUTE_SET_DRIFT")
    require(original.count("proxy_pass ")==len(matches),"UNRECOGNIZED_INGRESS_PROXY")
    future=pat.sub(lambda m:"proxy_pass http://127.0.0.1:"+str(old_to_new[int(m[1])])+m[2]+";",original)
    maintenance=pat.sub("return 503;",original)
    # Preserve previously closed direct API paths and all TLS/security/ACME directives.
    for path in ("music","commerce","marketing"):
        require(re.search(r"location\s+\^~\s+/"+path+r"/\s*\{\s*return 503;\s*\}",original),"LEGACY_PUBLIC_ROUTE_DRIFT:"+path)
    return maintenance,future
def https_probe(route):
    host,path,expected=route
    try:
        p=command("curl","--noproxy","*","--resolve",host+":443:127.0.0.1",
            "--silent","--show-error","--connect-timeout","3","--max-time","5",
            "-o","/dev/null","-w","%{http_code}","https://"+host+path,check=False,timeout=10)
        status=p.stdout.decode().strip()
        return {"route":host+path,"expected":expected,"http":status if re.fullmatch(r"[0-9]{3}",status) else "000",
                "exit":p.returncode,"error":p.stderr.decode(errors="replace").strip()[:240] if p.returncode else "",
                "passed":p.returncode==0 and status==str(expected)}
    except subprocess.TimeoutExpired:
        return {"route":host+path,"expected":expected,"http":"000","exit":28,"passed":False}
def ingress_routes(maintenance=False):
    expected=503 if maintenance else 200
    routes=[("web.desifaces.ai","/auth/login",expected)]
    routes += [("api.desifaces.ai",("/video/" if role=="fusion" else "/"+role+"/")+"api/health",expected)
               for role in EXPECTED_OLD if role!="web"]
    routes += [("api.desifaces.ai","/"+role+"/api/health",503) for role in ("music","commerce","marketing")]
    return routes
def wait_ingress(label,maintenance=False,attempts=12,interval=2,probe=None):
    """Require two complete successful rounds; nginx reload is asynchronous.
    Always retain numerical result for *every* route, not just the first failure.
    TLS verification remains enabled. No public traffic policy is weakened.
    """
    probe=probe or https_probe
    routes=ingress_routes(maintenance)
    consecutive=0
    for attempt in range(1,attempts+1):
        with concurrent.futures.ThreadPoolExecutor(max_workers=len(routes)) as pool:
            results=list(pool.map(probe,routes))
        ok=all(r["passed"] for r in results)
        consecutive=consecutive+1 if ok else 0
        emit("INGRESS_PROBE_ROUND",{"gate":label,"attempt":attempt,"passed":sum(r["passed"] for r in results),
            "total":len(routes),"consecutive":consecutive,"failures":[r for r in results if not r["passed"]]})
        if directory is not None:
            (directory/("ingress-"+label.lower()+".json")).write_text(json.dumps(results,indent=2))
        if consecutive>=2:
            emit(label)
            return
        if attempt<attempts:time.sleep(interval)
    raise RuntimeError(label+"_FAILED")
def restore_original_ingress():
    original=directory/"original.conf"
    require(hashlib.sha256(original.read_bytes()).hexdigest()==journal["original_ingress_sha256"],"ORIGINAL_INGRESS_BACKUP_HASH")
    install_ingress(original)
    require(ng_hash()==journal["original_ingress_sha256"],"INGRESS_ROLLBACK_HASH")
    emit("ORIGINAL_INGRESS_CONFIG_RESTORED")
    wait_ingress("ROLLBACK_INGRESS")
def nginx_workers():
    master=command("systemctl","show","-p","MainPID","--value","nginx").decode().strip()
    require(master.isdigit() and int(master)>1,"NGINX_MASTER_REQUIRED")
    p=command("ps","--ppid",master,"-o","pid=,args=",check=False)
    return [int(x.split()[0]) for x in p.stdout.decode().splitlines() if "nginx: worker process" in x]
def drain_nginx(pids):
    deadline=time.monotonic()+310
    while time.monotonic()<deadline:
        if not any(Path("/proc/"+str(x)).exists() for x in pids):return
        time.sleep(2)
    raise RuntimeError("INGRESS_DRAIN_TIMEOUT")
def migration_body(data):
    s=data.decode().strip()
    require(s.startswith("BEGIN;") and s.endswith("COMMIT;"),"MIGRATION_WRAPPER_DRIFT")
    return s[len("BEGIN;"):-len("COMMIT;")].strip()
def fp_query(tables,exclude=False):
    parts=[]
    def ident(s):return '"'+s.replace('"','""')+'"'
    for schema,table in tables:
        label=(schema+"."+table).replace("'","''")
        pred=b.PILOT_ROWS.get((schema,table)) if exclude else None
        where=" WHERE "+pred if pred else ""
        parts.append(f"SELECT '{label}' AS name,count(*) AS n,md5(coalesce(string_agg(h,'' ORDER BY h),'')) AS digest FROM (SELECT md5(row_to_json(t)::text) h FROM ONLY {ident(schema)}.{ident(table)} t{where}) f")
    return "\nUNION ALL\n".join(parts)
def migration_sql(tables,before_pilot,approved,policy):
    all_fp=fp_query(tables);except_fp=fp_query(tables,True)
    route=migration_body((q.PRE/"additive-pilot-route.sql").read_bytes())
    ddl=migration_body(q.DDL.read_bytes())
    locale=copy.deepcopy(before_pilot["locale"]);rev=copy.deepcopy(before_pilot["revision"])
    require(isinstance(locale,dict) and isinstance(rev,dict),"PILOT_CONFIG_ROWS_MISSING")
    new_meta=b.expected_route_metadata(locale.get("meta_json"),approved)
    changed=new_meta!=(locale.get("meta_json") or {})
    if changed:
        locale["meta_json"]=new_meta;locale.pop("updated_at")
        rev["revision"]+=policy["revision"];rev.pop("updated_at")
    def lit(v):
        return "'"+json.dumps(v,separators=(",",":"),ensure_ascii=False).replace("'","''")+"'::jsonb"
    locale_expr="to_jsonb(t)-'updated_at'" if changed else "to_jsonb(t)"
    rev_expr="to_jsonb(t)-'updated_at'" if changed else "to_jsonb(t)"
    pilot_guard=f"""DO $pilot_guard$ BEGIN
       IF (SELECT {locale_expr} FROM public.tts_locales t WHERE locale='hi-IN') IS DISTINCT FROM {lit(locale)}
       OR (SELECT {rev_expr} FROM public.masterdata_revision t WHERE domain='tts') IS DISTINCT FROM {lit(rev)}
       THEN RAISE EXCEPTION 'PILOT_CONFIG_UNEXPECTED_CHANGE'; END IF;
       END $pilot_guard$;"""
    # Transaction-local comparison guards: rollback before commit on any
    # unrelated original-table data change. Route code independently rejects overwrites.
    def verify_temp(name,query,err):
        return f"""DO $guard$ BEGIN
        IF EXISTS (SELECT 1 FROM ((SELECT * FROM pg_temp.{name} EXCEPT ALL SELECT * FROM ({query}) actual)
        UNION ALL (SELECT * FROM ({query}) actual EXCEPT ALL SELECT * FROM pg_temp.{name})) diff)
        THEN RAISE EXCEPTION '{err}'; END IF; END $guard$;"""
    return f"""BEGIN;
SET LOCAL lock_timeout='5s';
SET LOCAL statement_timeout='180s';
CREATE TEMP TABLE df_cutover_before ON COMMIT DROP AS {all_fp};
CREATE TEMP TABLE df_cutover_route_before ON COMMIT DROP AS {except_fp};
{ddl}
{verify_temp("df_cutover_before",all_fp,"ORIGINAL_TABLE_DATA_DRIFT")}
SET LOCAL application_name='desifaces_prod_route_pilot_migration';
{route}
{pilot_guard}
{verify_temp("df_cutover_route_before",except_fp,"UNRELATED_PILOT_DATA_DRIFT")}
COMMIT;
"""
def queue_guard(inventory):
    now=q.cutover_evidence()
    require(not now["query_errors"],"JOB_INVENTORY_QUERY_ERROR")
    # A fresh job/state change since the authorized inventory stops activation.
    # Existing blocked/awaiting-review rows are deliberately not requeued.
    require(now["status_inventory"]==inventory["queue"]["status_inventory"],"QUEUE_STATE_CHANGED_SINCE_HANDOVER")
    ages=f.lease_age(DB)
    require(ages==inventory["ages"],"STALE_LEASE_INVENTORY_CHANGED")
    locks=f.jsql(q.D,DB,"""SELECT row_to_json(x) FROM (SELECT
      count(*) FILTER(WHERE wait_event_type='Lock') AS lock_waiters,
      count(*) FILTER(WHERE state='idle in transaction') AS idle_in_transaction,
      count(*) FILTER(WHERE xact_start<now()-interval '5 minutes') AS long_transactions
      FROM pg_stat_activity WHERE datname=current_database() AND pid<>pg_backend_pid()) x""")
    require(not any(locks.values()),"PRODUCTION_DB_LOCK_OR_TRANSACTION")
    require(inventory["attempts"]==[{"attempt_state":"running","count":1,"generation_job_state":None,
       "has_generation_job":False,"has_provider_reference":True,"provider_service":"svc-director","stage_state":"awaiting_review"}],"STALE_ATTEMPT_REVIEW_REQUIRED")
    # Prior rollback retained the migration, and the expirer legitimately
    # released the two previously expired holds. Never manually refund/debit.
    require(inventory["reservations"]==[] and ages["pricing_credit_reservations"]["total"]==0,
            "ACTIVE_RESERVATION_REQUIRES_DRAIN")
    for n in ("studio_coach_refresh_runs","v3_studio_stage_attempts"):
        require(not any(v for k,v in ages[n].items() if k.endswith("_current")),"CURRENT_WORK_LEASE_REQUIRES_DRAIN:"+n)
    emit("FRESH_JOB_AND_LOCK_GUARD")
def scheduler_window_guard():
    # The scheduler claims only the matching UTC minute (daily/weekly), not
    # every enabled schedule. Retain all existing schedules, reject a cutover
    # that would coincide with a due marketing run during maintenance.
    if f.sql(q.D,DB,"SELECT to_regclass('public.marketing_schedules') IS NOT NULL")=="t":
        n=f.sql(q.D,DB,"SELECT count(*) FROM public.marketing_schedules WHERE enabled=true")
        emit("EXISTING_ENABLED_MARKETING_SCHEDULES",int(n))
        due=f.sql(q.D,DB,r"""SELECT count(*) FROM public.marketing_schedules s
            WHERE enabled=true AND EXISTS (
              SELECT 1 FROM generate_series(date_trunc('minute',now() AT TIME ZONE 'UTC'),
              date_trunc('minute',now() AT TIME ZONE 'UTC')+interval '2 minutes',interval '1 minute') AS t(when_utc)
              WHERE extract(hour FROM t.when_utc)=s.hour AND extract(minute FROM t.when_utc)=s.minute
              AND (s.freq='daily' OR (s.freq='weekly' AND
               lower(to_char(t.when_utc,'Dy'))=ANY(regexp_split_to_array(lower(coalesce(s.dow,'')),'\s*,\s*'))))
            )""")
        require(due=="0","MARKETING_SCHEDULE_DUE_DURING_CUTOVER")
def volume_name(source):
    m=re.fullmatch(r"/var/lib/docker/volumes/([A-Za-z0-9][A-Za-z0-9_.-]*)/_data",source)
    require(bool(m),"VOLUME_SOURCE_FORMAT_REVIEW")
    return m[1]
def endpoint_review(env,keys):
    for k in keys:
        require(k in ("AZURE_CONTENT_MODERATOR_ENDPOINT","AZURE_OPENAI_ENDPOINT"),"UNRESOLVED_INTERNAL_AUTHORITY:"+k)
        u=urlsplit(env[k])
        require(u.scheme=="https" and not u.username and not u.password and not u.query and u.port in (None,443)
                and u.hostname and any(u.hostname.endswith(x) for x in (".openai.azure.com",".cognitiveservices.azure.com",".api.cognitive.microsoft.com",".services.ai.azure.com")),
                "AZURE_ENDPOINT_AUTHORITY_REVIEW:"+k)
def docker_mounts(name,r,mount_actions,volumes):
    out=[]
    shared=dict((t,s) for s,t in q.candidate_shared_mounts(r))
    seen=set()
    for m in r.get("mounts",[]):
        target=m["target"]
        require(target.startswith("/") and target not in seen and ".." not in Path(target).parts,"INVALID_MOUNT_TARGET:"+name)
        seen.add(target)
        if target in shared:
            out.append({"Type":"bind","Source":shared[target],"Target":target,"ReadOnly":True});continue
        if m["type"]=="bind":
            action=mount_actions[(name,target)]
            if action["action"]=="omit_missing_disabled_google_credential":continue
            src=action["source"]
            require(b.root_mount_type(src) in ("regular file","directory"),"APPROVED_BIND_SOURCE_MISSING:"+name)
            if action["action"]=="production_empty_readonly_scratch":
                require(not m["rw"] and not list(Path(src).iterdir()),"COMMERCE_SCRATCH_NOT_EMPTY")
            out.append({"Type":"bind","Source":src,"Target":target,"ReadOnly":not m["rw"]})
        elif m["type"]=="volume":
            require(target in CACHE_TARGETS,"UNAPPROVED_APP_VOLUME:"+name)
            src=volume_name(m["source"])
            require(src not in journal["data_volumes"],"DATA_VOLUME_MOUNT_FORBIDDEN")
            if src not in volumes:
                v=docker("volume","inspect",src,check=False)
                if v.returncode:
                    cache="df-production-cache-"+hashlib.sha256(src.encode()).hexdigest()[:14]
                    volumes[src]=cache
                else:
                    require(json.loads(v.stdout)[0]["Driver"]=="local","CACHE_VOLUME_DRIVER_REVIEW")
                    volumes[src]=src
            out.append({"Type":"volume","Source":volumes[src],"Target":target,"ReadOnly":not m["rw"]})
        else:raise RuntimeError("UNSUPPORTED_MOUNT_TYPE:"+name)
    return out
def build_specs(man,final,r,inventory):
    rt=q.jsonread(q.SOURCE/"source-evidence.json")["runtime"]
    mplan=q.jsonread(Path(r["mount_resolution"]["plan"]))
    actions={(x["role"],x["target"]):x for x in mplan["actions"]}
    vols={};specs={}
    for name,rec in man["services"].items():
        canon="df-web-prod" if name=="df-web-dev" else name
        role=q.family(name);worker=final["targets"][canon]["role"]=="worker"
        im=q.image(rec["image"]);cfg=q.env(im);cfg.update(q.jsonread(h.CANDIDATE/rec["env_file"]))
        cfg.update(resume_overlay.get(canon,{}))
        endpoint_review(cfg,inventory["internal_authorities"][name]["review_keys"])
        require(not any(v is None or not isinstance(v,str) or "\x00" in v for v in cfg.values()),"ENV_FORMAT_REVIEW:"+name)
        runtime=rt.get(name,{})
        if role=="assistant":runtime={"working_dir":im["Config"].get("WorkingDir"),"user":im["Config"].get("User")}
        require(not runtime.get("devices"),"HOST_DEVICE_MAPPING_REVIEW:"+name)
        require(not runtime.get("cap_add") and all(x in ("no-new-privileges","no-new-privileges:true","no-new-privileges=true") for x in (runtime.get("security_opt") or [])),"RUNTIME_PRIVILEGE_REVIEW:"+name)
        dreq=runtime.get("device_requests") or []
        for dev in dreq:
            require(not dev.get("DeviceIDs"),"HOST_GPU_ID_REVIEW:"+name)
        mounts=docker_mounts(name,rec,actions,vols)
        aliases=set(inventory["proposed_candidate_aliases"].get(canon,[]))|{canon,name}
        if not worker:aliases|={role,"svc-"+role}
        if worker:
            aliases={canon,name}
        binds={};port=None
        if not worker:
            port=int(cfg.get("PORT") or q.PORTS.get(role) or 3000)
            require(1<=port<=65535,"INVALID_API_PORT")
            binds={str(port)+"/tcp":[{"HostIp":"127.0.0.1","HostPort":str(inventory["proposed_loopback_ports"][role])}]}
        contract=q.contract(rec,im)
        host={"NetworkMode":journal["network"],"PortBindings":binds,"Mounts":mounts,
              "RestartPolicy":{"Name":"no"},"Privileged":False,"DeviceRequests":dreq,
              "ReadonlyRootfs":bool(runtime.get("read_only_rootfs"))}
        if runtime.get("init") is not None:host["Init"]=runtime["init"]
        if runtime.get("shm_size"):host["ShmSize"]=runtime["shm_size"]
        if runtime.get("cap_drop"):host["CapDrop"]=runtime["cap_drop"]
        if runtime.get("security_opt"):host["SecurityOpt"]=runtime["security_opt"]
        payload={"Image":rec["image"],"Env":[k+"="+v for k,v in cfg.items()],
                 "Entrypoint":contract["Entrypoint"] or [],"Cmd":contract["Cmd"] or [],
                 "WorkingDir":runtime.get("working_dir") or im["Config"].get("WorkingDir") or "",
                 "User":runtime.get("user") or im["Config"].get("User") or "",
                 "Labels":{"desifaces.release":stamp,"desifaces.role":canon},
                 "HostConfig":host,"NetworkingConfig":{"EndpointsConfig":{journal["network"]:{"Aliases":sorted(aliases)}}}}
        if binds:payload["ExposedPorts"]={k:{} for k in binds}
        if worker:payload["Healthcheck"]={"Test":["NONE"]} # workers have no HTTP listener
        if runtime.get("stop_signal"):payload["StopSignal"]=runtime["stop_signal"]
        specs[canon]={"role":role,"worker":worker,"port":port,"payload":payload}
    return specs,vols
def create_stopped(canon,spec):
    name="df-next-"+stamp+"-"+canon.removeprefix("df-")
    require(exists(name) is None,"STAGING_CONTAINER_COLLISION")
    journal["new"][canon]={"name":name,"id":None,"worker":spec["worker"],"port":spec["port"]};save()
    res=command("sudo","-n","curl","-sS","--unix-socket","/var/run/docker.sock",
        "-H","Content-Type: application/json","-X","POST","--data-binary","@-","-w","\n%{http_code}",
        "http://localhost/containers/create?name="+name,data=json.dumps(spec["payload"]).encode(),timeout=90,check=False)
    body,sep,status=res.stdout.rpartition(b"\n")
    if res.returncode or not sep or status!=b"201":
        (directory/("private-create-"+canon+".log")).write_bytes(body+b"\n"+res.stderr)
        raise RuntimeError("STAGED_CONTAINER_CREATE_FAILED:"+canon)
    cid=json.loads(body)["Id"]
    c=inspect(cid);require(c["Name"]=="/"+name and c["Image"]==spec["payload"]["Image"] and not c["State"]["Running"],"CANDIDATE_CREATE_IDENTITY")
    require(c["Config"]["Labels"]["desifaces.release"]==stamp,"CANDIDATE_LABEL_DRIFT")
    journal["new"][canon]["id"]=cid;save()
    emit("STAGED_CONTAINER",canon)
def verify_new(canon,r):
    c=exists(r["id"] or r["name"])
    if c is None:return None
    require(c["Config"].get("Labels",{}).get("desifaces.release")==journal["stamp"] and c["Config"]["Labels"].get("desifaces.role")==canon,"NEW_CONTAINER_IDENTITY_DRIFT")
    if r["id"]:require(c["Id"]==r["id"],"NEW_CONTAINER_ID_MISMATCH")
    return c
def start_set(names):
    ids=[journal["new"][n]["id"] for n in names]
    if ids:docker("start",*ids,timeout=120)
def probe(item):
    canon,r=item
    if r["worker"]:return canon,True
    path="/auth/login" if canon=="df-web-prod" else "/api/health"
    ok=q.check(r["id"],r["port"],path,canon=="df-web-prod",attempts=35)
    if ok and canon!="df-web-prod":ok=q.check(r["id"],r["port"],"/openapi.json")
    if ok and canon=="df-svc-face":ok=q.check(r["id"],r["port"],"/api/face/config/countries?language=en")
    if ok and canon=="df-svc-assistant":ok=q.check(r["id"],r["port"],"/api/ready",attempts=5)
    if ok and canon=="df-svc-music":ok=q.check(r["id"],r["port"],"/api/music/catalog",attempts=3)
    return canon,ok
def auth_rejection(port,path):
    url="http://127.0.0.1:"+str(port)+path
    for auth in (None,"invalid-cutover-token"):
        req=urllib.request.Request(url,headers={"Authorization":"Bearer "+auth,"Cookie":"df_access="+auth} if auth else {})
        try:
            with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(req,timeout=12) as resp:status=resp.status
        except urllib.error.HTTPError as exc:status=exc.code
        require(status in (401,403),"LIVE_AUTH_REJECTION_FAILED:"+path)
def billing_rejection(ports):
    auth_rejection(ports["pricing"],"/api/payments/overview")
    auth_rejection(ports["web"],"/api/gateway/pricing/api/payments/overview")
    emit("PRODUCTION_AUTH_FAIL_CLOSED")
def rollback():
    journal["phase"]="ROLLBACK";save();errors=[]
    # If no original application has been stopped, immediately restore its
    # known-good ingress. Never prolong a failed initial maintenance transition.
    early=journal.get("ingress_touched") and not journal.get("old_stop_started")
    ingress_errors=[]
    if early:
        try:
            for name,cid in {**journal["old_apps"],**journal["data_ids"]}.items():
                c=inspect(name);require(c["Id"]==cid and c["State"]["Running"],"ORIGINAL_RUNTIME_DRIFT:"+name)
            restore_original_ingress()
        except Exception:
            (directory/"private-early-ingress-rollback.log").write_text(traceback.format_exc())
            ingress_errors.append("EARLY_INGRESS_RESTORE_OR_HEALTH_FAILED")
    # Reclose traffic before stopping any newly activated instance.
    elif journal.get("ingress_touched"):
        try:
            pids=nginx_workers()
            install_ingress(directory/"maintenance.conf")
            wait_ingress("ROLLBACK_MAINTENANCE",maintenance=True)
            drain_nginx(pids)
        except Exception:
            (directory/"private-maintenance-rollback.log").write_text(traceback.format_exc())
            errors.append("MAINTENANCE_RESTORE_FAILED")
            journal["rollback_errors"]=errors;save();emit("ROLLBACK",errors);return False
    if journal.get("worker_start_started"):
        # A customer request or normal scheduled work may have entered the new stack
        # during startup/traffic switching. Never kill it or start a competing old worker.
        try:
            baseline=journal["pre_worker_job_inventory"]
            current=q.cutover_evidence()
            require(not current["query_errors"],"ROLLBACK_QUEUE_QUERY_ERROR")
            def customer_jobs(items):
                return [i for i in items if i["table"] not in (
                    "public.pricing_credit_reservations","public.studio_coach_refresh_runs")]
            require(customer_jobs(current["status_inventory"])==customer_jobs(baseline),"NEW_WORK_REQUIRES_DRAIN_BEFORE_ROLLBACK")
        except Exception:
            errors.append("NEW_WORK_REQUIRES_DRAIN_BEFORE_ROLLBACK")
            journal["rollback_errors"]=errors;save();emit("ROLLBACK",errors);return False
    # Stop and discard only release-owned candidate containers. No -v or prune.
    for canon,r in reversed(list(journal["new"].items())):
        try:
            c=verify_new(canon,r)
            if c and c["State"]["Running"]:docker("stop","--time","25",c["Id"],timeout=45)
            if c:docker("rm",c["Id"],timeout=30)
        except Exception:errors.append("CANDIDATE_CLEANUP:"+canon)
    if errors:
        errors+=ingress_errors
        journal["rollback_errors"]=errors;save();emit("ROLLBACK",errors);return False
    # Restore original names, including any previously stopped canonical collision.
    for old,entry in journal.get("renamed",{}).items():
        try:
            c=inspect(entry["id"])
            if c["Name"]!="/"+old:
                require(c["Name"]=="/"+entry["rollback_name"] and exists(old) is None,"ROLLBACK_NAME_CONFLICT")
                docker("rename",c["Id"],old)
        except Exception:errors.append("ORIGINAL_NAME_RESTORE:"+old)
    try:
        if journal.get("old_stop_started"):
            ids=[]
            for old,cid in journal["old_apps"].items():
                c=inspect(cid)
                require(c["Name"]=="/"+old,"ROLLBACK_ORIGINAL_IDENTITY")
                if not c["State"]["Running"]:ids.append(cid)
            if ids:docker("start",*ids,timeout=180)
            for old,cid in journal["old_apps"].items():require(inspect(cid)["State"]["Running"],"OLD_APP_NOT_RUNNING:"+old)
    except Exception:errors.append("OLD_APPLICATION_RESTART_FAILED")
    for n,cid in journal.get("data_network_attached",{}).items():
        try:
            c=inspect(cid)
            if journal["network"] in c["NetworkSettings"]["Networks"]:
                docker("network","disconnect",journal["network"],cid,timeout=30)
        except Exception:errors.append("DATA_NETWORK_DISCONNECT:"+n)
    try:
        net=docker("network","inspect",journal["network"],check=False)
        if net.returncode==0:
            require(json.loads(net.stdout)[0].get("Labels",{}).get("desifaces.release")==journal["stamp"],"NETWORK_IDENTITY")
            docker("network","rm",journal["network"])
    except Exception:errors.append("RELEASE_NETWORK_CLEANUP")
    if journal.get("ingress_touched") and not early and not errors:
        try:
            restore_original_ingress()
        except Exception:
            (directory/"private-ingress-rollback.log").write_text(traceback.format_exc())
            errors.append("INGRESS_ROLLBACK_FAILED")
    errors+=ingress_errors
    journal["rollback_errors"]=errors;journal["phase"]="ROLLED_BACK" if not errors else "ROLLBACK_REVIEW";save()
    emit("ROLLBACK", "PASS" if not errors else errors)
    emit("ADDITIVE_MIGRATION_COMMITTED",str(bool(journal.get("migration_committed"))).lower())
    if journal.get("migration_previously_committed"):emit("PREVIOUSLY_COMMITTED_MIGRATION_RETAINED")
    # Never restore a database backup over live records; additive schema retained if committed.
    return not errors
def schema_digest():
    schema=docker("exec",DB,"sh","-ec",'pg_dump --schema-only --no-owner --no-privileges --lock-wait-timeout=5000 -U "$POSTGRES_USER" -d "$POSTGRES_DB"',timeout=120)
    return hashlib.sha256(b.normalize(schema)).hexdigest()

def checkpoint_tables():
    return [("public",n) for n in ("checkpoint_migrations","checkpoints","checkpoint_blobs","checkpoint_writes")]

def queue_nonterminal(items):
    # Historical terminal rows can naturally increase while the old production
    # application serves users. No additional pending/claimable work may appear.
    excluded={"public.pricing_credit_reservations","public.studio_coach_refresh_runs"}
    terminal={"succeeded","failed","completed","committed","released","cancelled","canceled","expired","complete"}
    return [(r["table"],r["column"],sorted((x["state"],x["count"]) for x in r["counts"] if x["state"] not in terminal))
            for r in items if r["table"] not in excluded]

def verify_resume_qualification(man,final,r,inventory):
    global resume_overlay
    previous=q.jsonread(PREVIOUS_ACTIVATION/"journal.json")
    require(previous["phase"]=="ROLLED_BACK" and previous["migration_committed"] is True
        and not previous["rollback_errors"],"PREVIOUS_COMMITTED_ROLLBACK_REQUIRED")
    require(q.LIVE_SNAPSHOT=={**previous["old_apps"],**previous["data_ids"]},"ROLLBACK_ORIGINAL_IDENTITIES_DRIFT")
    require(ng_hash()==previous["original_ingress_sha256"],"ROLLBACK_INGRESS_DRIFT")
    w=resume_receipt
    require(w["qualification"]=="PASS" and all(w.get(k) is True for k in (
        "cleanup","live_runtime_unchanged","live_schema_unchanged","candidate_unchanged",
        "director_runtime_ready","dev_checkpoint_ready","checkpoint_schema_and_rows_unchanged"))
        and w["live_database_modified_by_rehearsal"] is False,"EXACT_CHECKPOINT_QUALIFICATION_REQUIRED")
    require(w["prior_journal_sha256"]==q.digest(PREVIOUS_ACTIVATION/"journal.json") and
        w["backup_sha256"]==previous["fresh_backup"]["sha256"],"QUALIFICATION_ROLLBACK_PROVENANCE")
    require(w["candidate_manifest_sha256"]==r["candidate_manifest_sha256"],"QUALIFIED_MANIFEST_HASH_DRIFT")
    require(w["previous_worker_receipt_sha256"]==q.digest(PREVIOUS_WORKER/"worker-qualification-receipt.json"),"PREVIOUS_WORKER_RECEIPT_DRIFT")
    roles={n for n,x in final["targets"].items() if x["role"]=="worker"}
    require(len(roles)==14 and set(w["workers"])==roles and all(v=="PASS" for v in w["workers"].values()),"ALL_WORKERS_REQUIRED")
    for k in ("live_checkpoint_ready","offline_checkpoint_ready"):
        require(w[k]=={n:True for n in cp.ROLES},"CHECKPOINT_CONNECTION_QUALIFICATION_REQUIRED")
    overlay_path=resume_directory/"director-config-overlay.json"
    require(overlay_path.is_file() and not overlay_path.is_symlink() and overlay_path.stat().st_mode&0o077==0 and
        q.digest(overlay_path)==w["overlay_sha256"],"QUALIFIED_DIRECTOR_CONFIGURATION_DRIFT")
    overlay=q.jsonread(overlay_path)
    old=q.jsonread(PREVIOUS_WORKER/"worker-qualification-receipt.json")
    base_file=PREVIOUS_WORKER/"director-config-overlay.json"
    require(q.digest(base_file)==old["overlay_sha256"],"PRIOR_MODEL_CONFIGURATION_DRIFT")
    base=q.jsonread(base_file)
    expected=copy.deepcopy(base)
    require(set(base)==set(cp.ROLES) and all(set(v)=={cp.MODEL} for v in base.values()),"FROZEN_DIRECTOR_MODEL_REVIEW")
    for n in cp.ROLES:
        rec=man["services"][n]
        cfg=q.env(q.image(rec["image"]));cfg.update(q.jsonread(h.CANDIDATE/rec["env_file"]))
        require(not cfg.get(cp.MODEL,"").strip() and cfg.get(cp.KEY,"").strip(),"DIRECTOR_CONFIGURATION_CHANGED")
        expected[n].update(cp.connection_delta(cfg))
    require(overlay==expected and {n:sorted(e) for n,e in overlay.items()}==w["overlay_keys"],"OVERLAY_EXACT_KEYS_AND_VALUES_DRIFT")
    require(schema_digest()==w["postmigration_schema_sha256"]==old["postmigration_schema_sha256"],"POSTMIGRATION_SCHEMA_DRIFT")
    route=b.approved_route((q.PRE/"additive-pilot-route.sql").read_text())
    pilot=b.pilot_snapshot(DB)
    require(b.expected_route_metadata(pilot["locale"]["meta_json"],route)==pilot["locale"]["meta_json"],"EXISTING_APPROVED_PILOT_ROUTE_DRIFT")
    # The current fresh inventory must retain the same nonterminal customer work
    # from the rollback, not silently authorize newly queued or running jobs.
    require(queue_nonterminal(inventory["queue"]["status_inventory"])==queue_nonterminal(previous["pre_worker_job_inventory"]),
        "NEW_NONTERMINAL_CUSTOMER_WORK_REVIEW")
    resume_overlay=overlay
    emit("POSTMIGRATION_QUALIFIED_DIRECTOR_OVERLAY",w["overlay_keys"])
    emit("EXACT_PREVIOUS_MIGRATION_AND_ALL_WORKER_QUALIFICATION")

def live_checkpoint_ready(name,cid):
    p=docker("exec",cid,"python","-c",cp.PROBE,timeout=60,check=False)
    if p.returncode:
        (directory/("private-checkpoint-"+name+".log")).write_bytes(p.stdout+b"\n"+p.stderr)
        raise RuntimeError("LIVE_CHECKPOINT_PROBE_FAILED:"+name)
    result=json.loads(p.stdout.decode().splitlines()[-1])
    # The new network must resolve the original PostgreSQL container.
    expected=inspect(DB)["NetworkSettings"]["Networks"][journal["network"]]["IPAddress"]
    emit("LIVE_DIRECTOR_CHECKPOINT",{"role":name,**cp.public_result(result)})
    require(cp.is_ready(result,expected),"LIVE_CHECKPOINT_NOT_WRITABLE:"+name)

def director_graph_ready(cid,port):
    code="""import json,sys,urllib.request
with urllib.request.urlopen('http://127.0.0.1:'+sys.argv[1]+'/api/health',timeout=5) as r:
 j=json.load(r);print(json.dumps({'runtime_ready':j.get('runtime_ready') is True,'llm_configured':j.get('llm_configured') is True,'configuration_error_present':bool(j.get('configuration_error'))}))
"""
    result=json.loads(docker("exec",cid,"python","-c",code,str(port),timeout=20))
    emit("LIVE_DIRECTOR_GRAPH_READINESS",result)
    require(result=={"runtime_ready":True,"llm_configured":True,"configuration_error_present":False},"LIVE_DIRECTOR_GRAPH_NOT_READY")

def verify_baseline():
    q.CANDIDATE=h.CANDIDATE
    r=q.jsonread(h.QUAL/"production-auth-qualification-receipt.json")
    inventory=q.jsonread(HANDOVER)
    require(r["automation_git_revision"]==h.BASE and r["isolated_acceptance"]=="PASS" and r["candidate_unchanged"] and r["cleanup"] and r["live_container_identities_unchanged"],"EXACT_AUTH_QUALIFICATION_REQUIRED")
    require(all(v=="PASS" for v in r["results"].values()),"QUALIFICATION_RESULTS")
    require(Path(r["candidate_directory"])==h.CANDIDATE and inventory["qualification_sha256"]==q.digest(h.QUAL/"production-auth-qualification-receipt.json"),"HANDOVER_RECEIPT_DRIFT")
    require(inventory["manifest_sha256"]==r["candidate_manifest_sha256"],"HANDOVER_MANIFEST_DRIFT")
    q.PLAN=q.jsonread(q.STAGE/"candidate-manifest.json")
    db=q.verify_live()
    q.LIVE_SNAPSHOT={n:inspect(n)["Id"] for n in live_names()}
    man=q.jsonread(h.CANDIDATE/"inactive-release-manifest.json");final=q.jsonread(h.CANDIDATE/"final-container-set.json")
    receipt=q.jsonread(h.CANDIDATE/"candidate-image-receipt.json")
    q.validate_candidate(man,final,receipt,db)
    names={"inactive-release-manifest.json","final-container-set.json","candidate-image-receipt.json"}|{x["env_file"] for x in man["services"].values()}
    require(set(r["candidate_manifest_sha256"])==names and all(q.digest(h.CANDIDATE/k)==v for k,v in r["candidate_manifest_sha256"].items()),"CANDIDATE_HASH_DRIFT")
    shared=h.CANDIDATE/"effective-shared"
    require({p.relative_to(shared).as_posix():q.digest(p) for p in shared.rglob("*") if p.is_file()}==receipt["effective_shared_sha256"],"SHARED_SOURCE_DRIFT")
    require(not r["payment"]["issues"] and not any(r["payment"]["candidate_switches"].values()) and not r["mount_resolution"]["unresolved"],"PAYMENT_OR_MOUNT_REVIEW")
    require(q.digest(Path(r["mount_resolution"]["plan"]))==r["mount_resolution"]["sha256"],"MOUNT_PLAN_DRIFT")
    require(q.digest(Path(r["backup"]["path"]))==r["backup"]["sha256"],"PRIOR_RESTORE_BACKUP_DRIFT")
    require(q.digest(q.DDL)==r["migration"]["ddl_sha256"] and q.digest(q.PRE/"additive-pilot-route.sql")==r["migration"]["route_sha256"],"MIGRATION_HASH_DRIFT")
    require(ng_hash()==r["topology"]["ingress_sha256"],"INGRESS_HASH_DRIFT")
    require(set(q.LIVE_SNAPSHOT)==set(receipt["existing_container_ids"]),"OLD_CONTAINER_SET_DRIFT")
    require(all(x.startswith("df-") for x in q.LIVE_SNAPSHOT),"UNRELATED_LIVE_CONTAINER_REVIEW")
    require(not inventory["port_conflicts"],"PREVIOUS_PORT_CONFLICT")
    ss=command("ss","-H","-ltn").decode()
    occupied={int(m.group(1)) for line in ss.splitlines() for m in [re.search(r":(\d+)\s",line)] if m}
    require(not occupied&set(inventory["proposed_loopback_ports"].values()),"ALTERNATE_PORT_CONFLICT")
    require(set(inventory["proposed_loopback_ports"])==set(q.PORTS)|{"web"},"PORT_MAP_DRIFT")
    verify_resume_qualification(man,final,r,inventory)
    queue_guard(inventory)
    scheduler_window_guard()
    emit("PINNED_RELEASE_BASELINE")
    return db,man,final,r,inventory
def apply():
    db,man,final,r,inventory=verify_baseline()
    wait_ingress("BASELINE_INGRESS")
    journal.update({"stamp":stamp,"phase":"PREPARING","network":"df-prod-release-"+stamp,
        "new":{},"renamed":{},"old_apps":{n:cid for n,cid in q.LIVE_SNAPSHOT.items() if n not in (DB,REDIS)},
        "data_ids":{DB:db["Id"],REDIS:inspect(REDIS)["Id"]},
        "data_volumes":[m["Name"] for n in (DB,REDIS) for m in inspect(n).get("Mounts",[]) if m["Type"]=="volume"],
        "data_network_attached":{},"nginx_real_path":command("sudo","-n","readlink","-f",NGINX).decode().strip(),
        "original_ingress_sha256":ng_hash(),"ingress_touched":False,"old_stop_started":False,"migration_committed":False,
        "migration_previously_committed":True,"worker_qualification_sha256":q.digest(resume_directory/"worker-qualification-receipt.json")})
    save()
    original=root_read(NGINX).decode();ports=inventory["proposed_loopback_ports"]
    maintenance,future=nginx_configs(original,ports)
    for fname,s in (("original.conf",original),("maintenance.conf",maintenance),("future.conf",future)):
        (directory/fname).write_text(s)
    specs,vols=build_specs(man,final,r,inventory)
    require(len(specs)==27 and sum(x["worker"] for x in specs.values())==14,"CANONICAL_ROLE_COUNT_DRIFT")
    # All create-time dependencies validated before disrupting the old app.
    docker("network","create","--label","desifaces.release="+stamp,journal["network"])
    for name in sorted(set(vols.values())-set(vols)):
        docker("volume","create","--label","desifaces.cache=true",name)
    for canon,spec in specs.items():create_stopped(canon,spec)
    emit("ALL_27_APPLICATION_CONTAINERS_STAGED")
    require(ng_hash()==journal["original_ingress_sha256"],"INGRESS_CHANGED_BEFORE_CUTOVER")
    queue_guard(inventory)
    # Confirm rollback identity and all app names; no mutation to data services.
    require({n:inspect(n)["Id"] for n in live_names()}==q.LIVE_SNAPSHOT,"LIVE_SET_CHANGED_BEFORE_MAINTENANCE")
    wait_ingress("PRECUTOVER_INGRESS")
    scheduler_window_guard()
    pids=nginx_workers();require(bool(pids),"NGINX_WORKER_INVENTORY_REQUIRED")
    journal["ingress_touched"]=True;journal["phase"]="MAINTENANCE";save()
    install_ingress(directory/"maintenance.conf")
    wait_ingress("MAINTENANCE_ROUTE_CHECK",maintenance=True)
    emit("MAINTENANCE_ENABLED")
    drain_nginx(pids)
    wait_ingress("MAINTENANCE_AFTER_DRAIN",maintenance=True)
    queue_guard(inventory)
    journal["old_stop_started"]=True;save()
    docker("stop","--time","30",*journal["old_apps"].values(),timeout=180)
    require(set(live_names())=={DB,REDIS},"OLD_APPLICATION_DRAIN_FAILED")
    queue_guard(inventory)
    emit("OLD_APPLICATION_PROCESSES_STOPPED")
    # Fresh backup of the quiescent authoritative database, never restore over it.
    backup=f.backup(DB);journal["fresh_backup"]=backup;save();emit("FRESH_QUIESCENT_PRODUCTION_BACKUP")
    # The legacy application has stopped; no customer writes should occur.
    for _ in range(4):
        if f.sql(q.D,DB,"SELECT count(*) FROM pg_stat_activity WHERE datname=current_database() AND pid<>pg_backend_pid() AND backend_type='client backend'")=="0":break
        time.sleep(2)
    else:raise RuntimeError("UNEXPECTED_DATABASE_CLIENTS")
    table_sql="""SELECT coalesce(json_agg(json_build_array(n.nspname,c.relname) ORDER BY n.nspname,c.relname),'[]'::json)
    FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace WHERE c.relkind IN ('r','p')
    AND n.nspname NOT IN ('pg_catalog','information_schema') AND n.nspname NOT LIKE 'pg_toast%'"""
    tables=f.jsql(q.D,DB,table_sql)
    require(len(tables)==r["migration"]["all_postddl_tables_checked"],"POSTMIGRATION_TABLE_COUNT_DRIFT")
    fingerprint=b.fingerprint(DB,PROTECTED)
    checkpoint_fingerprint=b.fingerprint(DB,checkpoint_tables())
    # The migration was committed during the prior cutover. No DDL is replayed.
    require(schema_digest()==resume_receipt["postmigration_schema_sha256"],"QUIESCENT_SCHEMA_DRIFT")
    route=b.approved_route((q.PRE/"additive-pilot-route.sql").read_text())
    pilot=b.pilot_snapshot(DB)
    require(b.expected_route_metadata(pilot["locale"]["meta_json"],route)==pilot["locale"]["meta_json"],"QUIESCENT_PILOT_ROUTE_DRIFT")
    emit("PREVIOUSLY_COMMITTED_MIGRATION_RETAINED")
    emit("NEW_MIGRATION_EXECUTED","NO")
    emit("EXISTING_POSTMIGRATION_TABLE_COUNT",len(tables))
    # Attach existing data containers to the new app-only network. Existing df-net remains intact.
    for n,cid in journal["data_ids"].items():
        c=inspect(cid);require("df-net" in c["NetworkSettings"]["Networks"],"ORIGINAL_DATA_NETWORK_DRIFT")
        aliases=inventory["proposed_candidate_aliases"][n]
        journal["data_network_attached"][n]=cid;save()
        extra=[v for a in sorted(set(aliases)|{n}) for v in ("--alias",a)]
        docker("network","connect",*extra,journal["network"],cid)
    # Preserve every old canonical collision intact, then assign exactly the final names.
    for canon,entry in journal["new"].items():
        old=exists(canon)
        if old:
            require(not old["State"]["Running"] and canon not in (DB,REDIS),"CANONICAL_NAME_STILL_RUNNING")
            rollback_name="df-rollback-"+stamp+"-"+canon.removeprefix("df-")
            require(exists(rollback_name) is None,"ROLLBACK_NAME_COLLISION")
            journal["renamed"][canon]={"id":old["Id"],"rollback_name":rollback_name};save()
            docker("rename",old["Id"],rollback_name)
        docker("rename",entry["id"],canon)
    journal["phase"]="STARTING_APIS";save()
    core=["df-svc-core","df-svc-pricing"]
    start_set(core)
    for n in core:require(probe((n,journal["new"][n]))[1],"FOUNDATION_HEALTH:"+n)
    apis=[n for n,x in journal["new"].items() if not x["worker"] and n not in core]
    start_set(apis)
    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
        for name,ok in pool.map(probe,[(n,journal["new"][n]) for n in apis]):
            emit("API_READY",name+":"+("PASS" if ok else "FAIL"))
            require(ok,"PRODUCTION_API_HEALTH:"+name)
    director_graph_ready(journal["new"]["df-svc-director"]["id"],journal["new"]["df-svc-director"]["port"])
    live_checkpoint_ready("df-svc-director",journal["new"]["df-svc-director"]["id"])
    billing_rejection(ports)
    require(b.fingerprint(DB,PROTECTED)==fingerprint,"API_STARTUP_FINANCIAL_DATA_DRIFT")
    emit("LIVE_API_STARTUP_FINANCIAL_RECORDS_UNCHANGED")
    # Workers are activated once all API authorities are alive. No old polling process exists.
    workers=[n for n,x in journal["new"].items() if x["worker"]]
    before_debits=f.sql(q.D,DB,"SELECT count(*)||'|'||coalesce(sum(credits_delta),0)||'|'||md5(coalesce(string_agg(md5(row_to_json(l)::text),'' ORDER BY md5(row_to_json(l)::text)),'')) FROM public.pricing_credit_ledger_events l WHERE event_type='consume'")
    scheduler_window_guard()
    journal["phase"]="STARTING_WORKERS"
    journal["pre_worker_job_inventory"]=q.cutover_evidence()["status_inventory"]
    journal["worker_start_started"]=True;save()
    start_set(workers)
    first={n:inspect(journal["new"][n]["id"])["State"]["StartedAt"] for n in workers}
    # Collect all worker states before failing; preserve private traceback logs
    # before rollback removes candidate containers.
    observed={n:True for n in workers}
    for attempt in range(1,4):
        time.sleep(15)
        for n in workers:
            cid=journal["new"][n]["id"];c=inspect(cid)
            p=docker("logs","--tail","150",cid,check=False,timeout=15)
            raw=p.stdout+b"\n"+p.stderr
            (directory/("private-runtime-"+n+".log")).write_bytes(raw)
            top=docker("top",cid,check=False,timeout=15)
            ok=(c["State"]["Running"] and not c["State"]["OOMKilled"] and
                c["State"]["StartedAt"]==first[n] and top.returncode==0 and len(top.stdout.splitlines())>=2
                and not re.search(rb"ReadOnlySqlTransaction|creative_director_llm_not_configured|ModuleNotFoundError|UndefinedTableError|InvalidPasswordError",raw))
            observed[n]=observed[n] and ok
            if not ok:emit("WORKER_STARTUP_FAILURE",{"role":n,"exit_code":c["State"]["ExitCode"],"oom":c["State"]["OOMKilled"]})
        emit("LIVE_WORKER_OBSERVATION",{"round":attempt,"passing":sum(observed.values()),"total":len(workers)})
    require(all(observed.values()),"WORKER_STARTUP_FAILED:"+",".join(n for n,v in observed.items() if not v))
    for n in workers:emit("WORKER_PROCESS_READY",n)
    live_checkpoint_ready("df-svc-director-worker",journal["new"]["df-svc-director-worker"]["id"])
    require(schema_digest()==resume_receipt["postmigration_schema_sha256"],"UNEXPECTED_STARTUP_SCHEMA_CHANGE")
    require(b.fingerprint(DB,checkpoint_tables())==checkpoint_fingerprint,"UNEXPECTED_EXISTING_CHECKPOINT_ROW_CHANGE")
    emit("LIVE_DIRECTOR_CHECKPOINT_SCHEMA_AND_ORIGINAL_ROWS_UNCHANGED")
    after_debits=f.sql(q.D,DB,"SELECT count(*)||'|'||coalesce(sum(credits_delta),0)||'|'||md5(coalesce(string_agg(md5(row_to_json(l)::text),'' ORDER BY md5(row_to_json(l)::text)),'')) FROM public.pricing_credit_ledger_events l WHERE event_type='consume'")
    require(before_debits==after_debits,"UNEXPECTED_PRETRAFFIC_USAGE_DEBIT")
    for n in journal["new"]:docker("update","--restart","unless-stopped",journal["new"][n]["id"])
    expected=set(q.LOCK["production"]["canonical_container_names"])
    require(set(live_names())==expected,"FINAL_RUNNING_SET_DRIFT")
    for n,cid in journal["data_ids"].items():require(inspect(n)["Id"]==cid,"DATA_CONTAINER_REPLACED")
    for n,cid in journal["data_ids"].items():require("df-net" in inspect(cid)["NetworkSettings"]["Networks"],"DATA_NETWORK_REPLACED")
    emit("EXPIRED_RESERVATION_STATUS",f.jsql(q.D,DB,"SELECT json_build_object('still_expired_reserved',count(*) FILTER(WHERE status='reserved' AND expires_at<now()),'released',count(*) FILTER(WHERE status='released')) FROM public.pricing_credit_reservations"))
    journal["phase"]="SWITCHING_INGRESS";save()
    install_ingress(directory/"future.conf")
    wait_ingress("FINAL_PUBLIC_ROUTES")
    require(set(live_names())==expected,"FINAL_CONTAINER_SET_AFTER_INGRESS")
    journal["phase"]="ACTIVE";journal["active_ingress_sha256"]=ng_hash();save()
    emit("PRODUCTION_RUNNING_CONTAINER_COUNT",len(expected))
    emit("PRODUCTION_DATA_SERVICES_RETAINED")
    emit("PRODUCTION_INGRESS_SWITCH")
    emit("PRODUCTION_DEPLOYMENT","ACTIVE")
    emit("NEW_DATABASE_MIGRATION_EXECUTED","NO")
    emit("AUTHENTICATED_BROWSER_ACCEPTANCE","REQUIRED")
    emit("ROLLBACK_JOURNAL",str(directory/"journal.json"))
def self_test():
    cfg="\n".join(f"proxy_pass http://127.0.0.1:{p}{'/' if r!='web' else ''};" for r,p in EXPECTED_OLD.items())
    cfg+="\n"+"\n".join(f"location ^~ /{r}/ {{ return 503; }}" for r in ("music","commerce","marketing"))
    ports={n:19000+i for i,n in enumerate(sorted(q.PORTS)+["web"])}
    maintenance,future=nginx_configs(cfg,ports)
    assert "proxy_pass" not in maintenance
    assert future.count("proxy_pass")==len(EXPECTED_OLD)
    assert "proxy_pass http://127.0.0.1:19012;" in future
    assert "proxy_pass http://127.0.0.1:19006/;" in future
    assert migration_body(b"BEGIN;\nSELECT 1;\nCOMMIT;")=="SELECT 1;"
    assert "IS DISTINCT FROM 'hi-IN'" in fp_query([("public","tts_locales")],True)
    assert volume_name("/var/lib/docker/volumes/cache/_data")=="cache"
    try:nginx_configs(cfg+"\nproxy_pass http://127.0.0.1:80;",ports)
    except RuntimeError:pass
    else:raise AssertionError("UNRECOGNIZED_PROXY_ACCEPTED")
    # Simulated asynchronous reload: initial routes still serve the old
    # configuration, then converge. A single healthy round is not enough.
    assert len(ingress_routes())==13
    assert sum(x[2]==200 for x in ingress_routes())==10
    assert all(x[2]==503 for x in ingress_routes(True))
    calls=[]
    def delayed(route):
        host,path,expected=route
        calls.append(route)
        ready=len(calls)>13
        actual=expected if ready else (200 if expected==503 else 503)
        return {"route":host+path,"expected":expected,"http":str(actual),"exit":0,"passed":ready}
    wait_ingress("TEST_RELOAD_CONVERGENCE",True,attempts=3,interval=0,probe=delayed)
    assert len(calls)==39
    # A single misrouted service must block the transition, even if web and
    # core already serve the desired status.
    def wrong_route(route):
        host,path,expected=route
        ok=path!="/pricing/api/health"
        return {"route":host+path,"expected":expected,"http":str(expected if ok else 200),"exit":0,"passed":ok}
    try:wait_ingress("TEST_INCOMPLETE_MAINTENANCE",True,attempts=2,interval=0,probe=wrong_route)
    except RuntimeError as e:assert str(e)=="TEST_INCOMPLETE_MAINTENANCE_FAILED"
    else:raise AssertionError("PARTIAL_MAINTENANCE_ACCEPTED")
    # Exercise the real early rollback control flow against mocked Docker
    # identities. No maintenance re-entry or old stop/restart is permitted.
    import unittest.mock as mock
    global directory,journal
    saved_directory,saved_journal=directory,journal
    try:
        with tempfile.TemporaryDirectory() as temp:
            directory=Path(temp)
            journal={"stamp":"test","phase":"MAINTENANCE","ingress_touched":True,
                     "old_stop_started":False,"migration_committed":False,
                     "old_apps":{"old-web":"old-id"},"data_ids":{"db":"db-id"},
                     "new":{"df-svc-core":{"id":"new-id","name":"next-core"}},
                     "network":"test-network"}
            events=[]
            def fake_docker(*args,**kwargs):
                events.append(args)
                if args==("network","inspect","test-network"):
                    return subprocess.CompletedProcess(args,1,b"",b"")
                assert args==("rm","new-id"),args
                return b""
            def fake_inspect(name):
                return {"Id":{"old-web":"old-id","db":"db-id"}[name],"State":{"Running":True}}
            with mock.patch.multiple(sys.modules[__name__],
                    inspect=fake_inspect,
                    restore_original_ingress=lambda:events.append(("restore-original",)),
                    install_ingress=mock.Mock(side_effect=AssertionError("early rollback re-entered maintenance")),
                    verify_new=lambda *_:{"Id":"new-id","State":{"Running":False}},
                    docker=fake_docker):
                assert rollback()
            assert events==[("restore-original",),("rm","new-id"),("network","inspect","test-network")]
            assert journal["phase"]=="ROLLED_BACK" and not journal["migration_committed"]
        emit("TEST_EARLY_ROLLBACK_ORIGINAL_FIRST")
    finally:
        directory,journal=saved_directory,saved_journal
    cp.self_test()
    statuses=[{"table":"public.studio_jobs","column":"status","counts":[{"state":"succeeded","count":1},{"state":"running","count":1}]}]
    extra=copy.deepcopy(statuses);extra[0]["counts"][0]["count"]=5
    assert queue_nonterminal(statuses)==queue_nonterminal(extra)
    extra[0]["counts"][1]["count"]=2
    assert queue_nonterminal(statuses)!=queue_nonterminal(extra)
    emit("CUTOVER_AUTOMATION_SELF_TEST")
def main():
    global directory,stamp,journal,HANDOVER,resume_receipt,resume_directory
    os.umask(0o077)
    if sys.argv[1:]==["--self-test"]:self_test();return
    require(socket.gethostname().split(".")[0]==q.LOCK["production"]["host"],"PRODUCTION_HOST_REQUIRED")
    require(os.getenv("DF_PROD_MAINTENANCE_APPROVED")=="confirmed","MAINTENANCE_APPROVAL_REQUIRED")
    lock=(HOME/".desifaces-production-cutover.lock").open("a")
    fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
    if len(sys.argv)==3 and sys.argv[1]=="--rollback":
        directory=Path(sys.argv[2]).resolve()
        require(directory.parent==HOME and directory.name.startswith("desifaces-production-activation-"),"ROLLBACK_DIRECTORY")
        q.OUT=directory;journal=q.jsonread(directory/"journal.json")
        stamp=journal["stamp"]
        require(journal["phase"] not in ("ACTIVE","ROLLED_BACK"),"ACTIVE_OR_FINISHED_RELEASE_REQUIRES_NEW_DRAIN")
        raise SystemExit(0 if rollback() else 2)
    require(len(sys.argv)==4 and sys.argv[1]=="--apply-migrated","POSTMIGRATION_APPLY_MODE_REQUIRED")
    resume_directory=Path(sys.argv[2]).resolve()
    require(resume_directory.parent==HOME and resume_directory.name.startswith("desifaces-checkpoint-worker-qualification-"),"CHECKPOINT_QUALIFICATION_DIRECTORY")
    resume_receipt=q.jsonread(resume_directory/"worker-qualification-receipt.json")
    HANDOVER=Path(sys.argv[3]).resolve()
    require(HANDOVER.parent.parent==HOME and HANDOVER.parent.name.startswith("desifaces-final-handover-") and HANDOVER.name=="handover-inventory.json","FRESH_HANDOVER_PATH_REQUIRED")
    stamp=time.strftime("%Y%m%dT%H%M%SZ",time.gmtime())+"-"+secrets.token_hex(2)
    directory=Path(tempfile.mkdtemp(prefix="desifaces-production-activation-",dir=HOME));q.OUT=directory
    emit("ACTIVATION_DIRECTORY",str(directory))
    def interrupted(signum,frame):raise RuntimeError("CUTOVER_INTERRUPTED")
    signal.signal(signal.SIGTERM,interrupted);signal.signal(signal.SIGINT,interrupted)
    try:apply()
    except BaseException as exc:
        (directory/"private-activation-error.log").write_text(traceback.format_exc())
        code=str(exc)
        emit("ACTIVATION_ERROR",code if re.fullmatch("[A-Z0-9_:. -]+",code) else type(exc).__name__)
        if journal:
            try:rollback()
            except BaseException:
                (directory/"private-rollback-error.log").write_text(traceback.format_exc());emit("ROLLBACK","REVIEW_REQUIRED")
        else:emit("LIVE_APPLICATION","UNCHANGED")
        emit("RECOVERY_DIRECTORY",str(directory))
        raise SystemExit(2)
if __name__=="__main__":main()
