#!/usr/bin/env python3
"""Close production-specific pre-activation evidence without changing serving resources."""
import copy, datetime, hashlib, importlib.util, json, os, re, secrets, shutil, socket, subprocess, sys, tempfile, time, traceback
from pathlib import Path
ROOT=Path(__file__).resolve().parent
spec=importlib.util.spec_from_file_location("final_evidence", ROOT/"collect-final-cutover-evidence.py")
f=importlib.util.module_from_spec(spec);spec.loader.exec_module(f)
q=f.q
PAYMENT_PROBE=r'''
import hashlib,json,os
from app.config import settings
from app.services.apple_iap_service import apple_iap_enabled,apple_iap_verification_mode,apple_iap_auto_fulfill_topups_enabled
from app.services.google_play_iap_service import google_play_iap_enabled,google_play_validate_purchases_enabled,google_play_acknowledge_purchases_enabled,google_play_verification_mode
def flag(v):return str(v).strip().lower() in ('1','true','t','yes','y','on')
def value(k):return str(getattr(settings,k,os.getenv(k,'')) or '')
# Send effective booleans/modes and digests only to the private driver.
# No API/provider calls.
keys=['DF_PAYMENT_GATEWAY_PROVIDER','DF_PAYMENT_CANCEL_URL_BASE','DF_PAYMENT_SUCCESS_URL_BASE','DF_PAYMENT_WEBHOOK_TOLERANCE_SECONDS',
'STRIPE_API_VERSION','STRIPE_BILLING_PORTAL_ENABLED','STRIPE_CANCEL_URL','STRIPE_PUBLISHABLE_KEY','STRIPE_SECRET_KEY','STRIPE_SUCCESS_URL','STRIPE_WEBHOOK_SECRET',
'GOOGLE_PLAY_PACKAGE_NAME','GOOGLE_PLAY_SERVICE_ACCOUNT_JSON','GOOGLE_PLAY_SERVICE_ACCOUNT_JSON_PATH']
out={'switches':{'apple':apple_iap_enabled(),'google':google_play_iap_enabled(),'stripe':bool(settings.DF_PAYMENT_GATEWAY_ENABLED)},
'apple_mode':apple_iap_verification_mode(),'apple_auto_fulfill':apple_iap_auto_fulfill_topups_enabled(),
'apple_local_placeholder_flag':flag(os.getenv('DF_APPLE_IAP_ALLOW_LOCAL_PLACEHOLDER_IDS') or getattr(settings,'DF_APPLE_IAP_ALLOW_LOCAL_PLACEHOLDER_IDS','')),
'google_mode':google_play_verification_mode(),'google_validate':google_play_validate_purchases_enabled(),'google_acknowledge':google_play_acknowledge_purchases_enabled(),
'comparison':{k:hashlib.sha256(value(k).encode()).hexdigest() for k in keys}}
print('PAYMENT_EFFECTIVE='+json.dumps(out))
'''
def result(output):
    lines=[l.split("=",1)[1] for l in output.decode().splitlines() if l.startswith("PAYMENT_EFFECTIVE=")]
    assert len(lines)==1,"EFFECTIVE_PAYMENT_PROBE_OUTPUT"
    return json.loads(lines[0])
def payment_diff(old,new):
    issues=[]
    if old["switches"]!=new["switches"]:issues.append("PAYMENT_ENABLEMENT_DRIFT")
    for kind,keys in {"apple":("apple_mode","apple_auto_fulfill","apple_local_placeholder_flag"),
                      "google":("google_mode","google_validate","google_acknowledge")}.items():
        if old["switches"][kind] or new["switches"][kind]:
            issues.extend("ACTIVE_SETTING_DRIFT:"+k for k in keys if old[k]!=new[k])
    for k,v in new["comparison"].items():
        kind="google" if k.startswith("GOOGLE") else "stripe"
        if (old["switches"][kind] or new["switches"][kind]) and v!=old["comparison"].get(k):
            issues.append("ACTIVE_SETTING_DRIFT:"+k)
    if new["switches"]["apple"]:
        # The pinned service parses JWS payloads; a mode string alone cannot
        # prove signature verification. Never authorize active Apple purchases
        # from this configuration comparison.
        issues.append("APPLE_ENABLED_SIGNATURE_VERIFICATION_REVIEW")
        if new["apple_mode"] not in ("production","strict","verified") or new["apple_local_placeholder_flag"]:
            issues.append("APPLE_ENABLED_WITH_NONPRODUCTION_VERIFICATION_REVIEW")
    if new["switches"]["google"] and (not new["google_validate"] or new["google_mode"]!="google_api"):
        issues.append("GOOGLE_ENABLED_WITH_NONPRODUCTION_VERIFICATION_REVIEW")
    return issues
def payment(man):
    rec=man["services"]["df-svc-pricing"]
    old=q.PLAN["production_routes"]["pricing"]
    # Import existing production settings without changing the running service.
    previous=result(q.run(*q.D,"exec",old,"python","-c",PAYMENT_PROBE))
    # Exact staged environment, exact image, network-none, no provider or database access.
    e=q.jsonread(q.CANDIDATE/rec["env_file"])
    e["PYTHONDONTWRITEBYTECODE"]="1"
    options=["--network","none","--read-only","--tmpfs","/tmp","--env-file",q.envfile("payment-probe",e)]
    for src,target in q.candidate_shared_mounts(rec):
        options+=["--mount","type=bind,source="+src+",target="+target+",readonly"]
    im=q.image(rec["image"])
    rt=q.jsonread(q.SOURCE/"source-evidence.json")["runtime"]["df-svc-pricing"]
    if rt.get("working_dir"):options+=["--workdir",rt["working_dir"]]
    if rt.get("user"):options+=["--user",rt["user"]]
    new=result(q.run(*q.D,"run","--rm","--pull=never","--cpus","0.25","--memory","384m",*options,
                     "--entrypoint","python",im["Id"],"-c",PAYMENT_PROBE))
    issues=payment_diff(previous,new)
    safe=lambda x:{k:(v if not k.endswith("_mode") or v in ("decode_only","mock","local","storekit","disabled","google_api","payload_only","production","strict","verified") else "OTHER_REVIEW") for k,v in x.items() if k!="comparison"}
    q.say("EXISTING_EFFECTIVE_PAYMENT_POLICY="+json.dumps(safe(previous)))
    q.say("CANDIDATE_EFFECTIVE_PAYMENT_POLICY="+json.dumps(safe(new)))
    q.say("EFFECTIVE_PAYMENT_POLICY_BLOCKERS="+json.dumps(issues))
    return {"issues":issues,"old_switches":previous["switches"],"candidate_switches":new["switches"],"provider_transactions_tested":False}
def clone_sql(db,sql):
    return q.run(*q.D,"exec","-i",db,"psql","-X","-qAt","-v","ON_ERROR_STOP=1","-U","desifaces_admin","-d","desifaces",
                 data=sql.encode(),timeout=180).decode().strip()
PILOT_ROWS={("public","tts_locales"):"t.locale IS DISTINCT FROM 'hi-IN'",
            ("public","masterdata_revision"):"t.domain IS DISTINCT FROM 'tts'"}
def fingerprint(db,tables,exclude_pilot_rows=False):
    queries=[]
    ident=lambda s:'"'+s.replace('"','""')+'"'
    for schema,table in tables:
        label=(schema+"."+table).replace("'","''")
        name=ident(schema)+"."+ident(table)
        # The two exact excluded rows are checked field-by-field independently.
        # No columns or other locale/domain rows are ignored.
        pred=PILOT_ROWS.get((schema,table)) if exclude_pilot_rows else None
        where=" WHERE "+pred if pred else ""
        queries.append(f"SELECT '{label}',count(*),md5(coalesce(string_agg(h,'' ORDER BY h),'')) FROM (SELECT md5(row_to_json(t)::text) h FROM ONLY {name} t{where}) f")
    return clone_sql(db,"SELECT * FROM ("+" UNION ALL ".join(queries)+") f ORDER BY 1;")
def compare_fingerprints(before,after,code):
    if before==after:return
    a={line.split("|",1)[0]:line for line in before.splitlines()}
    b={line.split("|",1)[0]:line for line in after.splitlines()}
    changed=sorted(n for n in set(a)|set(b) if a.get(n)!=b.get(n))
    q.say("UNEXPECTED_CHANGED_TABLES="+json.dumps(changed))
    raise RuntimeError(code)
def approved_route(route_sql):
    matches=re.findall(r"approved_route constant jsonb := '([^']+)'::jsonb;",route_sql)
    if len(matches)!=1:raise RuntimeError("PILOT_ROUTE_LITERAL_MISSING")
    route=json.loads(matches[0])
    fixed={"source_locale":"en-US","target_locale":"hi-IN","provider":"sarvam","model":"mayura:v1","approved":True,"enabled":True}
    if set(route)!=set(fixed)|{"provider_source_code","provider_target_code"} or any(route[k]!=v for k,v in fixed.items()):
        raise RuntimeError("PILOT_ROUTE_LITERAL_NOT_APPROVED")
    for k in ("provider_source_code","provider_target_code"):
        if not isinstance(route[k],str) or not re.fullmatch("[A-Za-z0-9_-]{1,24}",route[k]):
            raise RuntimeError("PILOT_PROVIDER_LOCALE_INVALID")
    return route
def expected_route_metadata(meta,route):
    """Independently implement only the pinned SQL's additive metadata merge."""
    old=copy.deepcopy(meta if meta is not None else {})
    if not isinstance(old,dict):raise RuntimeError("PILOT_ORIGINAL_METADATA_INVALID")
    routing=copy.deepcopy(old.get("translation_routing_v1",{}))
    if not isinstance(routing,dict):raise RuntimeError("PILOT_ORIGINAL_ROUTING_INVALID")
    caps=routing.get("capabilities",[])
    if not isinstance(caps,list) or any(not isinstance(c,dict) for c in caps):
        raise RuntimeError("PILOT_ORIGINAL_CAPABILITIES_INVALID")
    if routing.get("enabled") is not True and caps:
        raise RuntimeError("PILOT_OTHER_ROUTES_MUST_NOT_BE_ENABLED")
    matches=[c for c in caps if c.get("source_locale")=="en-US" and c.get("target_locale")=="hi-IN"]
    if len(matches)>1:raise RuntimeError("PILOT_EXISTING_ROUTE_AMBIGUOUS")
    if matches:
        if any(matches[0].get(k)!=v for k,v in route.items()):raise RuntimeError("PILOT_EXISTING_ROUTE_CONFLICT")
    else:caps.append(copy.deepcopy(route))
    routing.update(enabled=True,capabilities=caps)
    old["translation_routing_v1"]=routing
    return old
# From the pinned Git migrations 2026_01_15_tts_catalog.sql,
# 900_masterdata_revision.sql and 2026_08_02_tts_global_masterdata_revision.sql.
# The trigger catalog on the actual restored database determines the exact
# expected number of revision increments. Unknown update triggers fail closed.
PILOT_TRIGGERS={
    "trg_tts_locales_set_updated_at":("fn_set_updated_at",19,"timestamp"),
    "trg_tts_locales_bump":("masterdata_tts_trigger",28,"revision"),
    "trg_tts_mdrev_tts_locales":("fn_touch_tts_masterdata_revision",60,"revision"),
}
def pilot_trigger_policy(triggers):
    counts={"timestamp":0,"revision":0}
    for t in triggers:
        if t["enabled"] not in ("O","A"):continue
        if (t["type"] & 16)==0 or t["internal"]:continue
        entry=PILOT_TRIGGERS.get(t["name"])
        if not entry or t["schema"]!="public" or (t["function"],t["type"])!=entry[:2] or not t["unconditional"]:
            q.say("PILOT_UNRECOGNIZED_UPDATE_TRIGGER="+json.dumps({"name":t["name"],"function":t["function"],"type":t["type"]}))
            raise RuntimeError("PILOT_UPDATE_TRIGGER_REVIEW")
        counts[entry[2]]+=1
    if counts["timestamp"]!=1 or not 1<=counts["revision"]<=2:raise RuntimeError("PILOT_EXPECTED_TRIGGER_POLICY_MISSING")
    return counts
def pilot_snapshot(clone):
    # Only the two configuration rows from the isolated restore, no customer rows.
    data=clone_sql(clone,"""SELECT jsonb_build_object(
        'clock',clock_timestamp(),
        'locale',(SELECT to_jsonb(t) FROM public.tts_locales t WHERE locale='hi-IN'),
        'revision',(SELECT to_jsonb(t) FROM public.masterdata_revision t WHERE domain='tts'))::text;""")
    return json.loads(data)
def pilot_triggers(clone):
    return json.loads(clone_sql(clone,"""SELECT coalesce(json_agg(json_build_object(
     'name',t.tgname,'function',p.proname,'schema',n.nspname,'type',t.tgtype::int,
     'enabled',t.tgenabled,'internal',t.tgisinternal,
     'unconditional',t.tgqual IS NULL AND t.tgattr::text='' AND t.tgnargs=0)
     ORDER BY t.tgname),'[]'::json)
     FROM pg_trigger t JOIN pg_proc p ON p.oid=t.tgfoid JOIN pg_namespace n ON n.oid=p.pronamespace
     WHERE t.tgrelid='public.tts_locales'::regclass;"""))
def parse_pg_instant(value):
    # PostgreSQL JSON timestamps omit trailing fractional zeroes. Older
    # Python's fromisoformat accepts fewer fractional precisions than modern
    # Python. Normalize to an exact six-digit microsecond value (no rounding,
    # no tolerance, no timezone inference) before parsing.
    if not isinstance(value,str):
        raise ValueError("TIMESTAMP_NOT_TEXT")
    m=re.fullmatch(r"(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})(?:\.(\d{1,6}))?(Z|[+-]\d{2}:\d{2})",value)
    if not m:
        raise ValueError("UNEXPECTED_POSTGRES_TIMESTAMP_FORMAT")
    base,fraction,offset=m.groups()
    offset="+00:00" if offset=="Z" else offset
    return datetime.datetime.fromisoformat(base+"."+(fraction or "").ljust(6,"0")+offset)

def within_window(value,start,end):
    try:
        a,b,c=[parse_pg_instant(x) for x in (start,value,end)]
        return a<=b<=c
    except (TypeError,ValueError,OverflowError):
        return False
def validate_pilot_transition(before,after,route,policy):
    old=before["locale"]; new=after["locale"]
    oldrev=before["revision"]; newrev=after["revision"]
    if not all(isinstance(x,dict) for x in (old,new,oldrev,newrev)):
        raise RuntimeError("PILOT_CONFIG_ROWS_MISSING")
    if old.get("locale")!="hi-IN" or old.get("is_enabled") is not True or oldrev.get("domain")!="tts":
        raise RuntimeError("PILOT_CONFIG_ROW_IDENTITY_MISMATCH")
    expected=copy.deepcopy(old)
    expected["meta_json"]=expected_route_metadata(old.get("meta_json"),route)
    changed=expected["meta_json"]!=(old.get("meta_json") or {})
    expected_revision=copy.deepcopy(oldrev)
    if changed:
        if not within_window(new.get("updated_at"),before["clock"],after["clock"]):
            raise RuntimeError("PILOT_LOCALE_UPDATE_TIMESTAMP_INVALID")
        expected["updated_at"]=new["updated_at"]
        expected_revision["revision"]=oldrev["revision"]+policy["revision"]
        if not within_window(newrev.get("updated_at"),before["clock"],after["clock"]):
            raise RuntimeError("PILOT_REVISION_UPDATE_TIMESTAMP_INVALID")
        expected_revision["updated_at"]=newrev["updated_at"]
    else:
        expected=old
    if expected!=new:raise RuntimeError("PILOT_LOCALE_UNEXPECTED_FIELD_CHANGE")
    if expected_revision!=newrev:raise RuntimeError("PILOT_REVISION_UNEXPECTED_FIELD_CHANGE")
    return {"route_changed":changed,"tts_revision_delta":policy["revision"] if changed else 0}
def normalize(data):
    return b"\n".join(l for l in data.splitlines() if not l.startswith((b"\\restrict ",b"\\unrestrict ")))
def validate_table_inventory(restored,live):
    a={tuple(x) for x in restored}
    b={tuple(x) for x in live}
    required={("core","users"),("public","pricing_credit_accounts"),("public","pricing_credit_reservations"),
        ("public","pricing_credit_ledger_events"),("public","studio_jobs"),("public","v3_studio_workflows"),
        ("public","tts_locales"),("public","billing_entitlements"),("public","payment_plan_subscriptions")}
    if len(a)!=len(restored) or len(b)!=len(live) or not required<=a or a!=b:
        q.say("RESTORED_TABLE_INVENTORY_DIFFERENCE="+json.dumps({"missing_count":len(b-a),"extra_count":len(a-b),"required_missing_count":len(required-a)}))
        raise RuntimeError("RESTORED_TABLE_INVENTORY_MISMATCH")
def fresh_restore(db,backup,expected_schema,pw):
    rr=q.jsonread(q.PRE/"route-rehearsal-receipt.json")
    sr=q.jsonread(q.DDL.with_name("migration-rehearsal-receipt.json"))
    route=q.PRE/"additive-pilot-route.sql"
    assert all(sr.get(k) for k in ("existing_rows_preserved","existing_schema_preserved","new_objects_equivalent"))
    assert q.digest(route)==rr["route_sql_sha256"] and rr["offline_route_and_worker_sql"]=="PASS"
    clone=q.create("db",db["Image"],["--cpus","0.75","--memory","1g","--network-alias","desifaces-db",
         "--env-file",q.envfile("db",{"POSTGRES_USER":"desifaces_admin","POSTGRES_DB":"desifaces","POSTGRES_PASSWORD":pw})])
    for _ in range(60):
        if not q.run(*q.D,"exec",clone,"pg_isready","-h","127.0.0.1","-U","desifaces_admin","-d","desifaces",check=False).returncode:break
        time.sleep(2)
    else:raise RuntimeError("FRESH_RESTORE_DATABASE_NOT_READY")
    with backup.open("rb") as source,(q.OUT/"private-fresh-restore.log").open("wb") as log:
        subprocess.run([*q.D,"exec","-i",clone,"pg_restore","--exit-on-error","--single-transaction","--no-owner","--no-privileges","-U","desifaces_admin","-d","desifaces"],
            stdin=source,stdout=log,stderr=subprocess.STDOUT,timeout=900,check=True)
    restored=q.run(*q.D,"exec",clone,"pg_dump","--schema-only","--no-owner","--no-privileges","-U","desifaces_admin","-d","desifaces",timeout=120)
    assert normalize(restored)==normalize(expected_schema),"FRESH_RESTORED_SCHEMA_DRIFT"
    q.say("FRESH_PRODUCTION_BACKUP_RESTORE=PASS")
    inventory_sql="""SELECT coalesce(json_agg(json_build_array(n.nspname,c.relname) ORDER BY n.nspname,c.relname),'[]'::json)
    FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace WHERE c.relkind IN ('r','p')
    AND n.nspname NOT IN ('pg_catalog','information_schema') AND n.nspname NOT LIKE 'pg_toast%'"""
    tables=json.loads(clone_sql(clone,inventory_sql+";"))
    live_tables=f.jsql(q.D,q.LOCK["production"]["database_container"],inventory_sql)
    q.say("RESTORED_ORDINARY_TABLE_COUNT="+str(len(tables)))
    q.say("LIVE_ORDINARY_TABLE_COUNT="+str(len(live_tables)))
    validate_table_inventory(tables,live_tables)
    q.say("FRESH_RESTORED_TABLE_INVENTORY=PASS")
    before=fingerprint(clone,tables)
    q.run(*q.D,"exec","-i",clone,"psql","-X","-q","-v","ON_ERROR_STOP=1","-U","desifaces_admin","-d","desifaces",
        data=q.DDL.read_bytes(),timeout=180)
    compare_fingerprints(before,fingerprint(clone,tables),"ADDITIVE_DDL_EXISTING_DATA_DRIFT")
    q.say("FRESH_ADDITIVE_DDL_ORIGINAL_ROWS=PASS")
    # Check every table after additive DDL, including newly added ones.
    postddl_tables=json.loads(clone_sql(clone,inventory_sql+";"))
    if not set(map(tuple,tables))<=set(map(tuple,postddl_tables)):raise RuntimeError("ADDITIVE_DDL_REMOVED_ORIGINAL_TABLE")
    triggers=pilot_triggers(clone)
    policy=pilot_trigger_policy(triggers)
    q.say("PILOT_EXPECTED_TRIGGER_POLICY="+json.dumps(policy))
    route_content=route.read_bytes()
    approved=approved_route(route_content.decode())
    before_other=fingerprint(clone,postddl_tables,exclude_pilot_rows=True)
    before_pilot=pilot_snapshot(clone)
    q.run(*q.D,"exec","-i",clone,"psql","-X","-q","-v","ON_ERROR_STOP=1","-U","desifaces_admin","-d","desifaces",
        data=b"SET application_name='desifaces_prod_route_pilot_migration';\n"+route_content,timeout=180)
    effects=validate_pilot_transition(before_pilot,pilot_snapshot(clone),approved,policy)
    compare_fingerprints(before_other,fingerprint(clone,postddl_tables,exclude_pilot_rows=True),"PILOT_MIGRATION_UNRELATED_DATA_DRIFT")
    q.say("PILOT_EXACT_EXPECTED_CONFIG_CHANGE=PASS:"+json.dumps(effects))
    # Reapplying must change absolutely nothing, including timestamps/revisions.
    full_after=fingerprint(clone,postddl_tables)
    q.run(*q.D,"exec","-i",clone,"psql","-X","-q","-v","ON_ERROR_STOP=1","-U","desifaces_admin","-d","desifaces",
        data=b"SET application_name='desifaces_prod_route_pilot_migration';\n"+route_content,timeout=180)
    compare_fingerprints(full_after,fingerprint(clone,postddl_tables),"PILOT_MIGRATION_NOT_IDEMPOTENT")
    q.say("PILOT_MIGRATION_IDEMPOTENT=PASS")
    q.say("FRESH_BACKUP_ADDITIVE_MIGRATION_AND_ORIGINAL_TABLES=PASS:"+str(len(tables)))
    return clone,{"ddl_sha256":q.digest(q.DDL),"route_sha256":q.digest(route),"tables_preserved":len(tables),"all_postddl_tables_checked":len(postddl_tables),"pilot_effects":effects,"pilot_idempotent":True}
BILLING_TEST=r'''
import asyncio,json,os,re,sys,time,urllib.request,urllib.error
from decimal import Decimal
import asyncpg,jwt
async def main():
    assert os.getenv("DF_OFFLINE_PRICING_ACCEPTANCE")=="1"
    assert os.getenv("DF_PAYMENT_GATEWAY_ENABLED")=="false" and os.getenv("DF_GOOGLE_PLAY_IAP_ENABLE")=="false"
    c=await asyncpg.connect(os.environ["DATABASE_URL"],server_settings={"default_transaction_read_only":"on","statement_timeout":"10000"})
    try:
        user=await c.fetchrow("SELECT id,country_code FROM core.users WHERE lower(email)=lower($1)",sys.argv[1])
        assert user is not None
        uid=str(user["id"]); now=int(time.time())
        assert os.getenv("JWT_ALG","HS256")=="HS256"
        token=jwt.encode({"sub":uid,"iat":now,"exp":now+600,"iss":os.getenv("JWT_ISSUER","desifaces"),"aud":os.getenv("JWT_AUDIENCE","desifaces_clients"),"token_type":"access","type":"access","roles":[]},os.environ["JWT_SECRET"],algorithm="HS256")
        base="http://web:"+str(int(sys.argv[2]))+"/api/gateway/pricing"
        def get(path,auth=True,access=None,expected_denied=False):
            h={"Accept":"application/json"}
            if auth:h["Cookie"]="df_access="+(token if access is None else access)
            req=urllib.request.Request(base+path,headers=h)
            try:
                with urllib.request.urlopen(req,timeout=25) as r:return json.load(r)
            except urllib.error.HTTPError as e:
                if (not auth or expected_denied) and e.code in (401,403):return None
                raise RuntimeError("BILLING_HTTP_"+str(e.code)+":"+path) from None
        noauth=get("/api/payments/overview",auth=False) is None
        print("AUTHENTICATED_BILLING_MISSING_AUTH_REJECTED="+("PASS" if noauth else "FAIL"),flush=True)
        invalid_token=jwt.encode({"sub":uid,"iat":now,"exp":now+600,"iss":os.getenv("JWT_ISSUER","desifaces"),"aud":os.getenv("JWT_AUDIENCE","desifaces_clients"),"token_type":"access","type":"access","roles":[]},"offline-untrusted-key-"+str(now),algorithm="HS256")
        invalid_rejected=get("/api/payments/overview",access=invalid_token,expected_denied=True) is None
        print("AUTHENTICATED_BILLING_INVALID_SIGNATURE_REJECTED="+("PASS" if invalid_rejected else "FAIL"),flush=True)
        curr=get("/api/payments/subscriptions/current")
        over=get("/api/payments/overview")
        plans=get("/api/payments/plans/catalog")
        packs=get("/api/payments/topups/catalog")
        assert str(curr["user_id"])==uid and str(over["user_id"])==uid and str(packs["user_id"])==uid,"BILLING_ACCOUNT_IDENTITY_MISMATCH"
        pc=lambda v:str(v).strip().lower()
        assert pc(curr["plan_code"])==pc(over["plan_code"])==pc(plans["current_plan_code"])==pc(packs["current_plan_code"]),"BILLING_PLAN_MISMATCH"
        assert over["currency"]==plans["currency"]==packs["currency"] and re.fullmatch("[A-Z]{3}",over["currency"]),"BILLING_CURRENCY_MISMATCH"
        assert plans["items"] and packs["items"],"BILLING_CATALOG_EMPTY"
        wallet=await c.fetchrow("SELECT balance_credits,reserved_credits FROM public.pricing_credit_accounts WHERE user_id=$1",user["id"])
        balance=get("/api/credits/balance")
        assert wallet and Decimal(str(balance["balance_credits"]))==Decimal(str(wallet["balance_credits"])) and Decimal(str(balance["reserved_credits"]))==Decimal(str(wallet["reserved_credits"])),"BILLING_BALANCE_MISMATCH"
        print("AUTHENTICATED_BILLING_ENTITLEMENT_CATALOG=PASS",flush=True)
        print("AUTHENTICATED_BILLING_CREDIT_BALANCE=PASS",flush=True)
        if not noauth or not invalid_rejected:raise RuntimeError("GATEWAY_AUTHORIZATION_REVIEW")
        print("AUTHENTICATED_BILLING_READONLY=PASS",flush=True)
    finally:await c.close()
asyncio.run(main())
'''
def root_mount_type(source):
    # Docker runs as root. An unprivileged Path.exists() is not evidence of absence.
    p=Path(source)
    if not p.is_absolute() or ".." in p.parts:return "invalid"
    r=q.run("sudo","-n","stat","-L","-c","%F","--",str(p),check=False,timeout=10)
    if r.returncode==0:return r.stdout.decode().strip()
    if b"No such file or directory" in r.stderr:return "missing"
    return "review"
def mount_resolution(man,payment):
    """Derive only a host-specific mount plan. Never edit a qualified manifest."""
    actions=[]; unresolved=[]
    old=q.PLAN["production_routes"]
    existing={n:q.inspect(n).get("Mounts",[]) for n in q.LIVE_SNAPSHOT}
    for role,rec in man["services"].items():
        for m in rec.get("mounts",[]):
            if m.get("type")!="bind":continue
            source=m["source"];target=m["target"]
            if Path(source).resolve().is_relative_to(q.CANDIDATE/"effective-shared"):continue
            status=root_mount_type(source)
            expected="regular file" if target=="/run/secrets/google_play_service_account.json" else "directory" if target=="/host_tmp" else None
            # Generic binds that have a valid source retain the exact original path.
            if (status==expected or expected is None and status in ("directory","regular file")):
                actions.append({"role":role,"target":target,"action":"retain","source":source})
                q.say("PRODUCTION_BIND_READY="+json.dumps({"role":role,"target":target,"action":"retain"}))
                continue
            # Preserve any authoritative matching production mount, never copy DEV content.
            family=q.family(role).removesuffix("-worker")
            related={old.get(family)}|{n for n in existing if n in (role,role.replace("df-svc-","df-"))}
            alternatives={x["Source"] for n in related if n in existing for x in existing[n]
                if x.get("Type")=="bind" and x.get("Destination")==target and x.get("Source")
                and (expected is None or root_mount_type(x["Source"])==expected)}
            if len(alternatives)==1:
                chosen=next(iter(alternatives))
                actions.append({"role":role,"target":target,"action":"reuse_existing_production_bind","source":chosen})
                q.say("PRODUCTION_BIND_READY="+json.dumps({"role":role,"target":target,"action":"reuse_existing_production_bind"}))
                continue
            if target=="/run/secrets/google_play_service_account.json" and role=="df-svc-pricing" and not payment.get("issues") and payment.get("old_switches",{}).get("google") is False and payment.get("candidate_switches",{}).get("google") is False and status in ("missing","directory"):
                # Disabled Google is not a requirement for read-only entitlement or credits.
                # Never make a dummy credential, copy a key, or turn purchases on.
                actions.append({"role":role,"target":target,"action":"omit_missing_disabled_google_credential","source":None})
                q.say("PRODUCTION_BIND_READY="+json.dumps({"role":role,"target":target,"action":"omit_missing_disabled_google_credential"}))
                continue
            if role=="df-svc-commerce-worker" and target=="/host_tmp" and status=="missing" and Path(source).name=="tmp" and not alternatives:
                # Pinned compose declares ./tmp:/host_tmp:ro. Only prepare an empty
                # production scratch mount if no application or env reference to it
                # is found. Do not expose host /tmp or import DEV temporary data.
                cfg=q.jsonread(q.CANDIDATE/rec["env_file"])
                env_refs=sum("/host_tmp" in v for v in cfg.values() if isinstance(v,str))
                scan=r"""import pathlib
root=pathlib.Path('/app/app')
assert (root/'workers'/'commerce_worker.py').is_file()
hits=sum(b'/host_tmp' in p.read_bytes() for p in root.rglob('*.py') if p.is_file())
print('HOST_TMP_SOURCE_REFERENCES='+str(hits))
"""
                probe=q.run(*q.D,"run","--rm","--pull=never","--network","none","--read-only","--cpus","0.25","--memory","256m",
                    "--entrypoint","python",rec["image"],"-c",scan,check=False,timeout=120)
                if not env_refs and probe.returncode==0 and b"HOST_TMP_SOURCE_REFERENCES=0" in probe.stdout.splitlines():
                    scratch=q.OUT/"commerce-host-tmp"
                    scratch.mkdir(mode=0o755);scratch.chmod(0o755)
                    actions.append({"role":role,"target":target,"action":"production_empty_readonly_scratch","source":str(scratch)})
                    q.say("PRODUCTION_BIND_READY="+json.dumps({"role":role,"target":target,"action":"production_empty_readonly_scratch"}))
                    continue
            unresolved.append({"role":role,"target":target,"source_status":status,"production_match_count":len(alternatives)})
    q.say("UNRESOLVED_PRODUCTION_BINDS="+json.dumps(unresolved))
    plan=q.OUT/"production-bind-plan.json"
    plan.write_text(json.dumps({"actions":actions,"unresolved":unresolved,"qualified_manifest_unchanged":True},indent=2))
    return {"plan":str(plan),"sha256":q.digest(plan),"unresolved":unresolved}
def topology(man,final):
    # Collect just identities/ports and mount targets; no raw env/commands.
    live={}
    for n in q.LIVE_SNAPSHOT:
        c=q.inspect(n);live[n]={"networks":{k:{"aliases":v.get("Aliases",[])} for k,v in c["NetworkSettings"]["Networks"].items()},
            "ports":c["NetworkSettings"].get("Ports") or {},"restart":c["HostConfig"].get("RestartPolicy",{}).get("Name"),
            "labels":{k:v for k,v in (c["Config"].get("Labels") or {}).items() if k in ("com.docker.compose.project","com.docker.compose.service")}}
    # Save exact old bindings for reversible routing design.
    ingress=q.run("sudo","-n","cat","/etc/nginx/sites-enabled/desifaces-production-ingress.conf").decode()
    port_refs=sorted(set(int(p) for p in re.findall(r"(?:127\.0\.0\.1|localhost):([0-9]{1,5})",ingress)))
    q.say("CURRENT_INGRESS_LOOPBACK_PORTS="+json.dumps(port_refs))
    q.say("CURRENT_PRODUCTION_ROUTE_IDENTITIES="+json.dumps(q.PLAN["production_routes"],sort_keys=True))
    q.say("PRODUCTION_BOUND_PORTS="+json.dumps({role:live[n]["ports"] for role,n in q.PLAN["production_routes"].items() if n in live},sort_keys=True))
    missing=[]
    for n,r in man["services"].items():
        other=[x for x in r.get("mounts",[]) if x.get("type")!="bind" or not Path(x.get("source","/")).resolve().is_relative_to(q.CANDIDATE/"effective-shared")]
        if other:q.say("RETAINED_NONCODE_MOUNT_TARGETS="+json.dumps({"role":n,"mounts":[{"type":x["type"],"target":x["target"],"rw":x.get("rw")} for x in other]}))
        for x in other:
            if x.get("type")=="bind" and root_mount_type(x["source"]) not in ("directory","regular file"):missing.append({"role":n,"target":x["target"]})
    q.say("MISSING_NONCODE_BIND_TARGETS="+json.dumps(missing))
    (q.OUT/"private-rollback-topology.json").write_text(json.dumps(live,indent=2))
    return {"port_refs":port_refs,"route_identities":q.PLAN["production_routes"],"ingress_sha256":hashlib.sha256(ingress.encode()).hexdigest(),"missing_noncode_mounts":missing}
def main():
    assert __debug__ and len(sys.argv)==5
    assert socket.gethostname().split(".")[0]==q.LOCK["production"]["host"]
    os.umask(0o077)
    q.CANDIDATE=Path(sys.argv[1]).resolve()
    qual=Path(sys.argv[2]).resolve()
    evidence=Path(sys.argv[3]).resolve()
    revision=sys.argv[4]
    assert re.fullmatch("[0-9a-f]{40}",revision)
    assert all(p.parent==q.HOME for p in (q.CANDIDATE,qual,evidence))
    assert evidence.name.startswith("desifaces-final-cutover-evidence-")
    q.OUT=Path(tempfile.mkdtemp(prefix="desifaces-activation-boundary-",dir=q.HOME))
    q.say("ACTIVATION_BOUNDARY_DIRECTORY="+str(q.OUT))
    q.PLAN=q.jsonread(q.STAGE/"candidate-manifest.json")
    db=q.verify_live()
    q.LIVE_SNAPSHOT={n:q.inspect(n)["Id"] for n in q.run(*q.D,"ps","--format","{{.Names}}").decode().splitlines()}
    q.LIVE_VOLUMES={m["Name"] for n in q.LIVE_SNAPSHOT for m in q.inspect(n).get("Mounts",[]) if m["Type"]=="volume"}
    man=q.jsonread(q.CANDIDATE/"inactive-release-manifest.json")
    final=q.jsonread(q.CANDIDATE/"final-container-set.json")
    r=q.jsonread(qual/"qualification-receipt.json")
    e=q.jsonread(evidence/"cutover-evidence-receipt.json")
    q.validate_candidate(man,final,q.jsonread(q.CANDIDATE/"candidate-image-receipt.json"),db)
    f.check_receipt(r,man,q.CANDIDATE)
    assert e["automation_git_revision"]=="cc777ac1d9ed3949b049da203c2df7c358293bab"
    assert e["candidate_manifest_sha256"]==r["candidate_manifest_sha256"] and e["production_schema_baseline_match"]
    backup=Path(e["backup"]["path"])
    assert backup==evidence/"production-precutover.dump" and q.digest(backup)==e["backup"]["sha256"]
    top=topology(man,final)
    assert top["ingress_sha256"]==e["queue"]["ingress"]["ingress_config_sha256"]
    expected=(evidence/"current-production-schema.sql").read_bytes()
    actual=q.run(*q.D,"exec",q.LOCK["production"]["database_container"],"sh","-ec",'pg_dump --schema-only --no-owner --no-privileges --lock-wait-timeout=5000 -U "$POSTGRES_USER" -d "$POSTGRES_DB"',timeout=120)
    assert normalize(actual)==normalize(expected)
    out={"git_revision":revision,"qualification":str(qual),"evidence":str(evidence),"backup_sha256":q.digest(backup),"topology":top,"activation_authorized":False}
    try:
        try:out["payment"]=payment(man)
        except Exception as exc:
            out["payment"]={"issues":["EFFECTIVE_PAYMENT_PROBE_FAILED"],"exception":type(exc).__name__}
            (q.OUT/"private-payment-probe-error.txt").write_text(str(exc))
            q.say("EFFECTIVE_PAYMENT_PROBE_FAILED="+type(exc).__name__)
        out["mount_resolution"]=mount_resolution(man,out["payment"])
        avail=int(re.search(r"MemAvailable:\s+(\d+)",Path("/proc/meminfo").read_text()).group(1))
        assert avail>=8*1024*1024 and shutil.disk_usage("/").free>=15*1024**3,"OFFLINE_RESOURCE_HEADROOM_INSUFFICIENT"
        q.PREFIX="df-activation-rehearsal-"+secrets.token_hex(5)
        net=q.PREFIX+"-net"
        q.run(*q.D,"network","create","--internal","--label","desifaces.run="+q.PREFIX,net)
        q.NET=net
        ni=json.loads(q.run(*q.D,"network","inspect",net))[0]
        assert ni["Internal"] and not ni.get("Containers")
        pw=secrets.token_urlsafe(32)
        clone,out["migration"]=fresh_restore(db,backup,expected,pw)
        redis=q.inspect("df-redis-recovery-stage")
        q.create("redis",redis["Image"],["--cpus","0.2","--memory","256m","--network-alias","desifaces-redis"],["redis-server","--save","","--appendonly","no"])
        protected=[("public",t) for t in ("billing_entitlements","payment_plan_subscriptions","apple_iap_transactions","google_play_iap_purchases","pricing_credit_accounts","pricing_credit_ledger_events")]
        before=fingerprint(clone,protected)
        running=q.api_stack(man,final,pw,only={"pricing","web","core"})
        assert all(q.RESULT.get(role+"_health")=="PASS" for role in ("core","pricing","web")) and q.RESULT.get("pricing_openapi")=="PASS","ISOLATED_BILLING_STACK_NOT_READY"
        name,_=running["pricing"]
        compare_fingerprints(before,fingerprint(clone,protected),"BILLING_STARTUP_CHANGED_FINANCIAL_RECORDS")
        q.say("BILLING_STARTUP_FINANCIAL_RECORDS_UNCHANGED=PASS")
        p=q.run(*q.D,"exec","-i",name,"python","-",q.ACCOUNT,str(running["web"][1]),data=BILLING_TEST.encode(),timeout=180,check=False)
        (q.OUT/"private-authenticated-billing.log").write_bytes(p.stdout+b"\n"+p.stderr)
        for line in p.stdout.decode(errors="replace").splitlines():
            if re.fullmatch(r"AUTHENTICATED_[A-Z_]+=(PASS|FAIL)",line):q.say(line)
        ok=p.returncode==0 and b"AUTHENTICATED_BILLING_READONLY=PASS" in p.stdout
        compare_fingerprints(before,fingerprint(clone,protected),"BILLING_GET_CHANGED_FINANCIAL_RECORDS")
        q.say("BILLING_READONLY_FINANCIAL_RECORDS_UNCHANGED=PASS")
        out["billing_readonly"]="PASS" if ok else "FAIL"
        if not ok:
            failure=re.findall(r"(?:AssertionError|RuntimeError): (GATEWAY_[A-Z_]+|BILLING_[A-Z_]+|BILLING_HTTP_[0-9]+:[/a-z_]+)(?:\n|$)",p.stderr.decode(errors="replace"))
            q.say("AUTHENTICATED_BILLING_FAILURE="+(failure[-1] if failure else "PRIVATE_LOG_REVIEW"))
            q.say("AUTHENTICATED_BILLING_FAILURE_LOG="+str(q.OUT/"private-authenticated-billing.log"))
    except Exception as exc:
        out["error"]=type(exc).__name__
        (q.OUT/"private-boundary-error.txt").write_text(traceback.format_exc())
        msg=str(exc)
        safe=msg if re.fullmatch("[A-Z][A-Z_0-9]{0,100}",msg) else type(exc).__name__
        q.say("ACTIVATION_BOUNDARY_ERROR="+safe)
    finally:
        q.cleanup()
        q.verify_live()
        assert {n:q.inspect(n)["Id"] for n in q.run(*q.D,"ps","--format","{{.Names}}").decode().splitlines()}==q.LIVE_SNAPSHOT
        f.check_receipt(r,man,q.CANDIDATE)
        out["cleanup"]="OFFLINE_CLEANUP_REVIEW" not in q.BLOCKERS
        out["live_database_modified"]=False
        (q.OUT/"activation-boundary-receipt.json").write_text(json.dumps(out,indent=2))
        q.say("ACTIVATION_BOUNDARY_RECEIPT="+str(q.OUT/"activation-boundary-receipt.json"))
        q.say("PRODUCTION_CONTAINERS_UNCHANGED=PASS")
        q.say("LIVE_DATABASE_MODIFIED=NO")
        q.say("REAL_PROVIDER_OR_PAYMENT_TRANSACTION=NO")
        q.say("PRODUCTION_DEPLOYMENT=NOT_STARTED")
    return 0 if not out.get("error") and out.get("billing_readonly")=="PASS" and not out["payment"]["issues"] and not out.get("mount_resolution",{}).get("unresolved",[True]) and out["cleanup"] else 2
def self_test():
    import copy,unittest
    from unittest.mock import patch
    class PolicyTests(unittest.TestCase):
        def base(self):
            return {"switches":{"apple":False,"google":False,"stripe":False},
                "apple_mode":"decode_only","apple_auto_fulfill":False,"apple_local_placeholder_flag":False,
                "google_mode":"google_api","google_validate":True,"google_acknowledge":True,
                "comparison":{"STRIPE_API_VERSION":"a","GOOGLE_PLAY_PACKAGE_NAME":"b"}}
        def test_inactive_defaults(self):
            a=self.base();b=copy.deepcopy(a);b["google_acknowledge"]=False;b["comparison"]["STRIPE_API_VERSION"]="different"
            self.assertEqual(payment_diff(a,b),[])
        def test_switch_drift(self):
            a=self.base();b=copy.deepcopy(a);b["switches"]["stripe"]=True
            self.assertIn("PAYMENT_ENABLEMENT_DRIFT",payment_diff(a,b))
        def test_enabled_stripe_drift(self):
            a=self.base();a["switches"]["stripe"]=True;b=copy.deepcopy(a);b["comparison"]["STRIPE_API_VERSION"]="different"
            self.assertIn("ACTIVE_SETTING_DRIFT:STRIPE_API_VERSION",payment_diff(a,b))
        def test_apple_not_certified_by_mode(self):
            a=self.base();a["switches"]["apple"]=True
            self.assertIn("APPLE_ENABLED_WITH_NONPRODUCTION_VERIFICATION_REVIEW",payment_diff(a,a))
            a["apple_mode"]="production"
            self.assertIn("APPLE_ENABLED_SIGNATURE_VERIFICATION_REVIEW",payment_diff(a,a))
        def test_google_verification(self):
            a=self.base();a["switches"]["google"]=True;a["google_validate"]=False
            self.assertIn("GOOGLE_ENABLED_WITH_NONPRODUCTION_VERIFICATION_REVIEW",payment_diff(a,a))
        def test_table_inventory_exact_not_arbitrary_count(self):
            sample=[["core","users"]]+[["public",t] for t in ("pricing_credit_accounts","pricing_credit_reservations","pricing_credit_ledger_events","studio_jobs","v3_studio_workflows","tts_locales","billing_entitlements","payment_plan_subscriptions")]
            validate_table_inventory(sample,list(reversed(sample)))
            with patch.object(q,"say"):
                with self.assertRaisesRegex(RuntimeError,"RESTORED_TABLE_INVENTORY_MISMATCH"):
                    validate_table_inventory(sample,sample+[["public","extra"]])
                with self.assertRaisesRegex(RuntimeError,"RESTORED_TABLE_INVENTORY_MISMATCH"):
                    validate_table_inventory(sample[:-1],sample[:-1])
        def route_case(self):
            route={"source_locale":"en-US","target_locale":"hi-IN","provider":"sarvam","model":"mayura:v1","approved":True,"enabled":True,"provider_source_code":"en-IN","provider_target_code":"hi-IN"}
            before={"clock":"2026-12-18T10:00:00+00:00","locale":{"locale":"hi-IN","is_enabled":True,"meta_json":{"preserve":"yes"},"updated_at":"2026-12-17T10:00:00+00:00","display_name":"Hindi"},"revision":{"domain":"tts","revision":41,"updated_at":"2026-12-17T10:00:00+00:00"}}
            after=copy.deepcopy(before);after["clock"]="2026-12-18T10:00:02+00:00"
            after["locale"]["meta_json"]={"preserve":"yes","translation_routing_v1":{"enabled":True,"capabilities":[route]}}
            after["locale"]["updated_at"]=after["revision"]["updated_at"]="2026-12-18T10:00:01+00:00"
            after["revision"]["revision"]=43
            return before,after,route,{"timestamp":1,"revision":2}
        def test_postgres_json_all_fractional_precisions(self):
            for precision in range(7):
                digits="123456"[:precision]
                suffix="."+digits if digits else ""
                timestamp="2026-12-18T10:00:00"+suffix+"+00:00"
                expected=datetime.datetime(2026,12,18,10,0,0,int(digits.ljust(6,"0") or "0"),tzinfo=datetime.timezone.utc)
                with self.subTest(precision=precision):
                    self.assertEqual(parse_pg_instant(timestamp),expected)
                    self.assertTrue(within_window(timestamp,"2026-12-18T10:00:00Z","2026-12-18T10:00:01Z"))
        def test_timestamp_precision_is_not_tolerance(self):
            self.assertTrue(within_window("2026-12-18T15:30:00.12345+05:30","2026-12-18T10:00:00.123449Z","2026-12-18T10:00:00.123451Z"))
            self.assertFalse(within_window("2026-12-18T10:00:00.12345Z","2026-12-18T10:00:00.123451Z","2026-12-18T10:00:00.123452Z"))
            self.assertFalse(within_window("2026-12-18T10:00:00.12345Z","2026-12-18T10:00:00.123448Z","2026-12-18T10:00:00.123449Z"))
            for invalid in (None,"2026-12-18T10:00:00.12","2026-12-18T10:00:00.1234567Z","not-a-timestamp"):
                self.assertFalse(within_window(invalid,"2026-12-18T10:00:00Z","2026-12-18T10:00:01Z"))
        def test_pilot_transition_with_trimmed_fractions(self):
            before,after,route,policy=self.route_case()
            before["clock"]="2026-12-18T10:00:00.12345+00:00"
            after["clock"]="2026-12-18T10:00:00.98765+00:00"
            after["locale"]["updated_at"]="2026-12-18T10:00:00.2+00:00"
            after["revision"]["updated_at"]="2026-12-18T10:00:00.2345+00:00"
            self.assertEqual(validate_pilot_transition(before,after,route,policy),{"route_changed":True,"tts_revision_delta":2})
            after["locale"]["updated_at"]="2026-12-18T10:00:00.123449+00:00"
            with self.assertRaisesRegex(RuntimeError,"PILOT_LOCALE_UPDATE_TIMESTAMP_INVALID"):
                validate_pilot_transition(before,after,route,policy)
            after["locale"]["updated_at"]="2026-12-18T10:00:00.2+00:00"
            after["revision"]["updated_at"]="2026-12-18T10:00:00.987651+00:00"
            with self.assertRaisesRegex(RuntimeError,"PILOT_REVISION_UPDATE_TIMESTAMP_INVALID"):
                validate_pilot_transition(before,after,route,policy)
        def test_exact_pilot_trigger_effects(self):
            before,after,route,policy=self.route_case()
            self.assertEqual(validate_pilot_transition(before,after,route,policy),{"route_changed":True,"tts_revision_delta":2})
            after["revision"]["revision"]=44
            with self.assertRaisesRegex(RuntimeError,"PILOT_REVISION_UNEXPECTED_FIELD_CHANGE"):
                validate_pilot_transition(before,after,route,policy)
        def test_pilot_never_allows_locale_or_metadata_drift(self):
            before,after,route,policy=self.route_case()
            after["locale"]["display_name"]="changed"
            with self.assertRaisesRegex(RuntimeError,"PILOT_LOCALE_UNEXPECTED_FIELD_CHANGE"):
                validate_pilot_transition(before,after,route,policy)
            before,after,route,policy=self.route_case()
            after["locale"]["meta_json"]["preserve"]="changed"
            with self.assertRaisesRegex(RuntimeError,"PILOT_LOCALE_UNEXPECTED_FIELD_CHANGE"):
                validate_pilot_transition(before,after,route,policy)
        def test_pilot_noop_preserves_timestamps_and_revision(self):
            _,after,route,policy=self.route_case()
            self.assertEqual(validate_pilot_transition(after,copy.deepcopy(after),route,policy),{"route_changed":False,"tts_revision_delta":0})
        def test_exact_runtime_trigger_count(self):
            triggers=[{"name":n,"function":fn,"type":typ,"enabled":"O","schema":"public","internal":False,"unconditional":True} for n,(fn,typ,_) in PILOT_TRIGGERS.items()]
            self.assertEqual(pilot_trigger_policy(triggers),{"timestamp":1,"revision":2})
            triggers[-1]["enabled"]="D"
            self.assertEqual(pilot_trigger_policy(triggers),{"timestamp":1,"revision":1})
            triggers[0]["function"]="unknown"
            with patch.object(q,"say"), self.assertRaisesRegex(RuntimeError,"PILOT_UPDATE_TRIGGER_REVIEW"):
                pilot_trigger_policy(triggers)
        def test_route_append_preserves_existing_other_route(self):
            _,_,route,_=self.route_case()
            existing={"some":"field","translation_routing_v1":{"enabled":True,"capabilities":[{"source_locale":"ta-IN","target_locale":"en-US","enabled":True}],"other":"preserved"}}
            expected=expected_route_metadata(existing,route)
            self.assertEqual(expected["translation_routing_v1"]["capabilities"],existing["translation_routing_v1"]["capabilities"]+[route])
            self.assertEqual(expected["translation_routing_v1"]["other"],"preserved")
            self.assertEqual(existing["translation_routing_v1"]["capabilities"],[{"source_locale":"ta-IN","target_locale":"en-US","enabled":True}])
        def test_embedded_scripts_parse(self):
            compile(BILLING_TEST,"isolated_billing","exec");compile(PAYMENT_PROBE,"payment_policy","exec")
    suite=unittest.defaultTestLoader.loadTestsFromTestCase(PolicyTests)
    return 0 if unittest.TextTestRunner(verbosity=2).run(suite).wasSuccessful() else 1
if __name__=="__main__":sys.exit(self_test() if sys.argv[1:]==["--self-test"] else main())
