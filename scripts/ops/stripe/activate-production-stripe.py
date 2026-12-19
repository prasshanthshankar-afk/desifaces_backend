#!/usr/bin/env python3
"""Release the qualified Stripe pricing image only. Never restore over production.
Credentials, database rows, and container inspect output stay private.
"""
import argparse, concurrent.futures, copy, fcntl, hashlib, hmac, json, os
import re, runpy, secrets, signal, socket, subprocess, tempfile, time
import urllib.request, urllib.parse, urllib.error
from pathlib import Path
from decimal import Decimal

HOME=Path.home()
HERE=Path(__file__).resolve().parent
D=("sudo","-n","docker")
PRICING="df-svc-pricing"
DB="df-pg-recovery-stage"
JOURNAL=HOME/"desifaces-production-activation-y998arw3/journal.json"
QUAL=HOME/"desifaces-stripe-qualification-8eqhqbv_/stripe-candidate-receipt.json"
PORTAL=HOME/"desifaces-stripe-provider-config-dkoxygb9/provider-config-receipt.json"
IMAGE="sha256:4c726164bb2d8b8f931e11097b39a50f5fa7d13ebb685a411444c29160b742fc"
DEV_IMAGE="sha256:6c3115f77d96d91714a2357593a2dcdf3e99566f91c01d5ec09e1597805c1376"
ACCOUNT="acct_1TIIxvPA22bn06oY"
DEV_ACCOUNT="acct_1UoSA0A3hT2FsS49"
API_VERSION="2025-03-31.basil"
NGINX="/etc/nginx/sites-enabled/desifaces-production-ingress.conf"
URL="https://api.desifaces.ai/pricing/api/payments/webhooks/stripe"
EVENT="billing_portal.configuration.updated"
MARKER="desifaces_ingress_certification"
SOURCE={
    "api/routes/payment_webhooks.py":"760620018d3ca5dc9d6167bc95d12b6c18e80137",
    "api/routes/payments.py":"d827480c78f0e41bbd5a949a09f9dda9810c1285",
    "services/gateways/stripe_gateway.py":"9bf8a002d12428fc60535e4f4f042e3f9e74be64",
}
ROUTES=[("web.desifaces.ai","/auth/login")]+[
    ("api.desifaces.ai","/"+r+"/api/health") for r in
    ("core","video","face","audio","dashboard","fusion-extension","pricing","director","assistant")]
# All previously open routes are checked; preservation of the closed routes is checked separately.
CLOSED=[("api.desifaces.ai","/"+r+"/api/health") for r in ("music","commerce","marketing")]
FINANCIAL=[("public",x) for x in (
    "billing_entitlements","payment_plan_subscriptions","payment_wallet_orders",
    "payment_gateway_customers","payment_gateway_checkout_sessions","pricing_credit_accounts",
    "pricing_credit_lots","pricing_credit_ledger_events","pricing_credit_reservations",
    "apple_iap_transactions","google_play_iap_purchases","pricing_plan_prices","pricing_credit_packs"
)]+[("core","users")]

def require(ok,code):
    if not ok: raise RuntimeError(code)

def emit(k,v="PASS"):
    print(k+"="+(v if isinstance(v,str) else json.dumps(v,sort_keys=True)),flush=True)

def run(*args,data=None,timeout=120):
    p=subprocess.run(args,input=data,stdout=subprocess.PIPE,stderr=subprocess.PIPE,timeout=timeout)
    if p.returncode: raise RuntimeError("COMMAND_FAILED:"+str(args[0])+":"+str(p.returncode))
    return p.stdout

def docker(*args,**kw): return run(*D,*args,**kw)
def inspect(name): return json.loads(docker("inspect",name))[0]
def live_set(): return {n:inspect(n)["Id"] for n in docker("ps","--format","{{.Names}}").decode().splitlines()}
def sha(b): return hashlib.sha256(b).hexdigest()
def readj(p): return json.loads(p.read_text())
def writej(p,obj):
    tmp=p.with_suffix(".tmp")
    with tmp.open("w") as f:
        json.dump(obj,f,indent=2,sort_keys=True); f.flush(); os.fsync(f.fileno())
    os.replace(tmp,p)
def blob(b): return hashlib.sha1(b"blob "+str(len(b)).encode()+b"\0"+b).hexdigest()
def env_of(c): return dict(x.split("=",1) for x in c["Config"]["Env"] if "=" in x)
def psql(sql):
    return docker("exec","-i",DB,"sh","-ec",
        'psql -X -qAt -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$POSTGRES_DB"',
        data=("BEGIN READ ONLY;\n"+sql+"\nROLLBACK;").encode()).decode().strip()
def fingerprint():
    parts=[]
    for schema,table in FINANCIAL:
        parts.append(f"""SELECT '{schema}.{table}' AS name,count(*) AS n,
        md5(coalesce(string_agg(h,'' ORDER BY h),'')) AS digest
        FROM (SELECT md5(row_to_json(t)::text) h FROM "{schema}"."{table}" t) f""")
    return json.loads(psql("SELECT json_agg(x ORDER BY name) FROM ("+" UNION ALL ".join(parts)+") x;"))
def fresh_guard():
    counts=json.loads(psql("""SELECT json_build_object(
       'reservations',(SELECT count(*) FROM public.pricing_credit_reservations WHERE status='reserved'),
       'studio_jobs',(SELECT count(*) FROM public.studio_jobs WHERE status IN ('queued','running','pending','processing','retrying')),
       'locks',(SELECT count(*) FROM pg_stat_activity WHERE datname=current_database()
           AND pid<>pg_backend_pid() AND (wait_event_type='Lock' OR state='idle in transaction'
           OR xact_start<now()-interval '5 minutes'))
    );"""))
    require(not any(counts.values()),"ACTIVE_RESERVATION_OR_DATABASE_LOCK")
    emit("FRESH_FINANCIAL_AND_LOCK_GUARD",counts)

def stripe_call(key,path,params=None,form=None,idem=None):
    require(re.fullmatch(r"/v1/[A-Za-z0-9_/]+",path),"STRIPE_PATH")
    headers={"Authorization":"Bearer "+key,"Stripe-Version":API_VERSION}
    url="https://api.stripe.com"+path
    if params: url+="?"+urllib.parse.urlencode(params,doseq=True)
    data=None
    if form is not None:
        # Narrow write allowlist: only webhook event selections and the portal
        # certification metadata key. No Checkout/customer/payment writes.
        allowed=(re.fullmatch(r"/v1/webhook_endpoints/we_[A-Za-z0-9]+",path)
                 and all(k=="enabled_events[]" for k,v in form)) or (
                 re.fullmatch(r"/v1/billing_portal/configurations/bpc_[A-Za-z0-9]+",path)
                 and len(form)==1 and form[0][0]=="metadata["+MARKER+"]")
        require(allowed and idem,"STRIPE_WRITE_SCOPE")
        data=urllib.parse.urlencode(form).encode()
        headers.update({"Content-Type":"application/x-www-form-urlencoded","Idempotency-Key":idem})
    try:
        with urllib.request.urlopen(urllib.request.Request(url,data=data,headers=headers),timeout=25) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        raise RuntimeError("STRIPE_HTTP_"+str(e.code)+":"+path.split("/")[2]) from None

def pages(key,path,params=None):
    p=dict(params or {},limit=100); result=[]
    for _ in range(20):
        r=stripe_call(key,path,p); rows=r.get("data")
        require(isinstance(rows,list),"STRIPE_PAGE")
        result.extend(rows)
        if not r.get("has_more"): return result
        require(rows,"STRIPE_PAGE_EMPTY"); p["starting_after"]=rows[-1]["id"]
    raise RuntimeError("STRIPE_PAGE_LIMIT")

def change_events(key,eid,events,nonce):
    require(events and ("*" not in events or events=={"*"}),"WEBHOOK_EVENT_SELECTION")
    path="/v1/webhook_endpoints/"+eid
    stripe_call(key,path,form=[("enabled_events[]",e) for e in sorted(events)],idem=nonce)
    got=stripe_call(key,path)
    require(got.get("id")==eid and got.get("url")==URL and got.get("livemode") is True
        and got.get("status")=="enabled" and set(got.get("enabled_events",[]))==events,"WEBHOOK_EVENT_WRITE_NOT_VERIFIED")

def make_ingress(original,port):
    pat=re.compile(r"proxy_pass http://127\.0\.0\.1:(\d+)(/?)\s*;")
    matches=pat.findall(original)
    require(len(matches)==len(ROUTES) and original.count("proxy_pass ")==len(matches)
        and sum(int(p)==port for p,_ in matches)==1,"INGRESS_ROUTE_SET")
    maintenance=pat.sub("return 503;",original)
    prefix=re.compile(r"location\s+\^~\s+/pricing/\s*\{")
    require(len(prefix.findall(maintenance))==1,"PRICING_LOCATION_NOT_UNIQUE")
    webhook=("location = /pricing/api/payments/webhooks/stripe {\n"
      f"            proxy_pass http://127.0.0.1:{port}/api/payments/webhooks/stripe;\n"
      "            proxy_http_version 1.1;\n"
      "            proxy_set_header Host $host;\n"
      "            proxy_set_header X-Forwarded-Proto https;\n"
      "            proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;\n"
      "        }\n        ")
    webhook_only=prefix.sub(lambda m:webhook+m[0],maintenance)
    return maintenance,webhook_only

def probe(host,path,expected,public=False):
    cmd=["curl","--noproxy","*","-sS","--connect-timeout","3","--max-time","7","-o","/dev/null","-w","%{http_code}"]
    if not public: cmd+=["--resolve",host+":443:127.0.0.1"]
    try: return run(*cmd,"https://"+host+path,timeout=10).decode()==str(expected)
    except (RuntimeError,subprocess.TimeoutExpired): return False

def wait_routes(maintenance=False):
    routes=[(h,p,503 if maintenance else 200) for h,p in ROUTES]+[(h,p,503) for h,p in CLOSED]
    consecutive=0
    for _ in range(15):
        with concurrent.futures.ThreadPoolExecutor(max_workers=13) as pool:
            result=list(pool.map(lambda r:probe(*r),routes))
        consecutive=consecutive+1 if all(result) else 0
        if consecutive>=2: return
        time.sleep(2)
    raise RuntimeError("MAINTENANCE_ROUTE_CHECK" if maintenance else "PUBLIC_ROUTE_CHECK")

def nginx_workers():
    master=run("systemctl","show","-p","MainPID","--value","nginx").decode().strip()
    require(master.isdigit() and int(master)>1,"NGINX_MASTER")
    raw=run("ps","--ppid",master,"-o","pid=,args=").decode()
    ids=[int(x.split()[0]) for x in raw.splitlines() if "nginx: worker process" in x]
    require(ids,"NGINX_WORKERS")
    return ids

def drain(ids):
    deadline=time.monotonic()+120
    while time.monotonic()<deadline:
        if not any(Path("/proc/"+str(x)).exists() for x in ids): return
        time.sleep(1)
    raise RuntimeError("NGINX_DRAIN_TIMEOUT")

def install_ingress(path,target,nonce):
    require(run("sudo","-n","readlink","-f",NGINX).decode().strip()==target,"NGINX_TARGET_DRIFT")
    tmp="/etc/nginx/.desifaces-stripe-"+nonce+".tmp"
    run("sudo","-n","install","-o","root","-g","root","-m","644",str(path),tmp)
    run("sudo","-n","mv","-T",tmp,target)
    require(run("sudo","-n","cat",NGINX)==path.read_bytes(),"NGINX_HASH_MISMATCH")
    run("sudo","-n","nginx","-t",timeout=30)
    run("sudo","-n","systemctl","reload","nginx",timeout=30)

def backup(root):
    path=root/"production-pre-stripe.dump"
    with path.open("wb") as out:
        p=subprocess.run([*D,"exec",DB,"sh","-ec",
          'pg_dump -Fc --no-owner --no-privileges -U "$POSTGRES_USER" -d "$POSTGRES_DB"'],
          stdout=out,stderr=subprocess.PIPE,timeout=1800)
    require(p.returncode==0 and path.stat().st_size>100,"BACKUP_FAILED")
    with path.open("rb") as f:
        p=subprocess.run([*D,"exec","-i",DB,"pg_restore","-l"],stdin=f,
              stdout=subprocess.PIPE,stderr=subprocess.PIPE,timeout=180)
    require(p.returncode==0 and b"TABLE DATA" in p.stdout,"BACKUP_ARCHIVE_INVALID")
    (root/"backup-inventory.txt").write_bytes(p.stdout)
    digest=hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda:f.read(1024*1024),b""): digest.update(chunk)
    emit("FRESH_PRODUCTION_BACKUP_SHA256",digest.hexdigest())
    return digest.hexdigest()

def clone_spec(current,network,overlay):
    host=copy.deepcopy(current["HostConfig"])
    cfg=copy.deepcopy(current["Config"])
    require(not host.get("Privileged") and host.get("NetworkMode")==network
        and set(current["NetworkSettings"]["Networks"])=={network},"PRICING_NETWORK_OR_PRIVILEGE_DRIFT")
    endpoint=current["NetworkSettings"]["Networks"][network]
    require(not endpoint.get("IPAMConfig") and not endpoint.get("Links"),"STATIC_NETWORK_CONFIGURATION")
    bindings=host.get("PortBindings") or {}
    require(set(bindings)=={"8009/tcp"} and len(bindings["8009/tcp"])==1
        and bindings["8009/tcp"][0]["HostIp"]=="127.0.0.1","PRICING_PORT_BINDINGS")
    port=int(bindings["8009/tcp"][0]["HostPort"])
    require(1024<=port<=65535,"PRICING_PORT")
    # No anonymous volume or code shadow. Preserve actual named mounts and binds.
    declared=(host.get("Binds") or [])
    explicit_mounts=host.get("Mounts") or []
    for m in current.get("Mounts",[]):
        dest=m["Destination"].rstrip("/")
        require(not (dest=="/app" or dest.startswith("/app/") or "/app".startswith(dest+"/")),"PRICING_CODE_MOUNT")
        if m["Type"]=="volume":
            require(any(x.get("Source")==m.get("Name") and x.get("Target")==m["Destination"] for x in explicit_mounts)
                or any(x.startswith(m["Name"]+":"+m["Destination"]+":") or x==m["Name"]+":"+m["Destination"] for x in declared),"ANONYMOUS_VOLUME_REVIEW")
    restart=copy.deepcopy(host.get("RestartPolicy") or {})
    host["RestartPolicy"]={"Name":"no","MaximumRetryCount":0}
    env=env_of(current); env.update(overlay)
    cfg["Env"]=[k+"="+v for k,v in env.items()]
    cfg["Image"]=IMAGE
    cfg["Labels"]=dict(cfg.get("Labels") or {},**{"desifaces.stripe.release":IMAGE})
    # Copy only user-set endpoint aliases, not old container ID or endpoint addresses.
    aliases=[a for a in endpoint.get("Aliases") or [] if a!=current["Id"][:12] and a!=current["Id"]]
    for a in (PRICING,):
        if a not in aliases: aliases.append(a)
    cfg["HostConfig"]=host
    cfg["NetworkingConfig"]={"EndpointsConfig":{network:{"Aliases":aliases}}}
    return cfg,port,restart

def create(name,spec):
    # Stdin rather than argv or an environment-file argument: keys never appear in process listings.
    raw=run("sudo","-n","curl","--unix-socket","/var/run/docker.sock","--silent","--show-error",
       "--fail","-H","Content-Type: application/json","--data-binary","@-",
       "http://localhost/containers/create?name="+name,data=json.dumps(spec).encode())
    cid=json.loads(raw).get("Id","")
    require(re.fullmatch(r"[a-f0-9]{64}",cid),"CONTAINER_CREATE_RESPONSE")
    return cid

def status_http(url,header=None,body=None,host=None):
    cmd=["curl","--noproxy","*","-sS","--connect-timeout","3","--max-time","6","-o","/dev/null","-w","%{http_code}"]
    if host: cmd+=["--resolve",host+":443:127.0.0.1"]
    # Header may include a locally computed short-lived signature, never the secret.
    if header: cmd+=["-H",header]
    if body is not None: cmd+=["-H","Content-Type: application/json","--data-binary","@-"]
    return run(*cmd,url,data=body,timeout=10).decode()

def wait_pricing(cid,port):
    base=f"http://127.0.0.1:{port}"
    for _ in range(45):
        c=inspect(cid); require(c["State"]["Running"] and not c["State"]["OOMKilled"],"PRICING_STARTUP_FAILED")
        try:
            if status_http(base+"/api/health")=="200" and status_http(base+"/openapi.json")=="200": break
        except (RuntimeError,subprocess.TimeoutExpired): pass
        time.sleep(2)
    else: raise RuntimeError("PRICING_HEALTH_TIMEOUT")
    require(status_http(base+"/api/payments/overview") in {"401","403"}
        and status_http(base+"/api/payments/overview","Authorization: Bearer invalid.invalid.invalid") in {"401","403"},"BILLING_AUTH_REJECTION")
    emit("PRICING_HEALTH_OPENAPI_AND_AUTH")

def verify_source(cid):
    code="import pathlib,json,hashlib\npaths="+repr(list(SOURCE))+"\n"
    code+="out={}\nfor p in paths:\n b=(pathlib.Path('/app/app')/p).read_bytes(); out[p]=hashlib.sha1(b'blob '+str(len(b)).encode()+b'\\0'+b).hexdigest()\nprint(json.dumps(out))\n"
    require(json.loads(docker("exec","-i",cid,"python","-",data=code.encode()))==SOURCE,"CANDIDATE_SOURCE_DRIFT")
    emit("EXACT_CANDIDATE_SOURCE")

def check_live_prices(key,snapshot):
    # Revalidate every price, not only the eight used in the portal.
    require(len(snapshot["plan_prices"])==8 and len(snapshot["pack_prices"])==6,"CATALOG_COUNT")
    for category in ("plan_prices","pack_prices"):
        for r in snapshot[category]:
            require(re.fullmatch(r"price_[A-Za-z0-9]+",r["price_id"]),"PRICE_ID")
            remote=stripe_call(key,"/v1/prices/"+r["price_id"])
            require(remote.get("livemode") is True and remote.get("active") is True
                and remote.get("unit_amount")==int(Decimal(r["amount"])*100)
                and remote.get("currency","").upper()==r["currency"]
                and remote.get("type")==("recurring" if category=="plan_prices" else "one_time"),"LIVE_PRICE_DRIFT")
    emit("LIVE_ALL_14_STRIPE_PRICES")

def check_provider(key,snapshot,receipt):
    check_live_prices(key,snapshot)
    active={"trialing","active","past_due","unpaid","paused","incomplete"}
    require(not any(x.get("status") in active for x in pages(key,"/v1/subscriptions",{"status":"all"})),
            "LIVE_SUBSCRIPTIONS_CHANGED_REVIEW")
    require(all(x["gateway_checkout_session_id"].startswith("cs_test_") and x["locally_expired"]
                for x in snapshot["open_checkouts"]),"UNRECONCILED_LIVE_CHECKOUT")
    require(len(snapshot["subscriptions"])==len(receipt["read_only_payment_evidence"]["SUBSCRIPTION_RECONCILIATION"]),"SUBSCRIPTION_COUNT_DRIFT")
    for row in snapshot["subscriptions"]:
        ref=row["gateway_subscription_id"]
        require(re.fullmatch(r"sub_[A-Za-z0-9]+",ref),"HISTORICAL_SUBSCRIPTION_REFERENCE")
        try: stripe_call(key,"/v1/subscriptions/"+ref)
        except RuntimeError as e: require(str(e)=="STRIPE_HTTP_404:subscriptions","SUBSCRIPTION_LOOKUP_REVIEW")
        else: raise RuntimeError("HISTORICAL_SUBSCRIPTION_NOW_LIVE_REVIEW")
    emit("LIVE_PRICES_AND_LEGACY_SUBSCRIPTION_GUARD")

def verify_sandbox(path):
    d=readj(path)
    require(d.get("status")=="PASS" and d.get("scope")=="REFUND_RESUME"
        and d.get("candidate_image")==DEV_IMAGE and d.get("sandbox_account")==DEV_ACCOUNT
        and d.get("provider_writes") is False and d.get("production_activation_allowed") is False
        and d.get("delivery")=="AUTHENTIC_PROVIDER_EVENT_LOCAL_SIGNED_REPLAY"
        and "REAL_TEST_REFUND_REVIEW_NO_CREDIT_REVERSAL" in d.get("stages",[])
        and d.get("prior_interactive_stages")=="REPORTED_PASS_IN_PREVIOUS_TERMINAL_LOG","SANDBOX_RECEIPT_DRIFT")
    emit("SANDBOX_REFUND_REPLAY_RECEIPT")

def signed_delivery(key,secret,eid,portal,nonce):
    # First prove invalid/malformed messages cannot enter the durable inbox.
    require(status_http(URL,"Stripe-Signature: t="+str(int(time.time()))+",v1="+("0"*64),b'{}',host="api.desifaces.ai")=="400","WEBHOOK_INVALID_SIGNATURE_REJECTION")
    body=b'{"livemode":true}'
    ts=str(int(time.time()))
    sign=hmac.new(secret.encode(),ts.encode()+b"."+body,hashlib.sha256).hexdigest()
    require(status_http(URL,"Stripe-Signature: t="+ts+",v1="+sign,body,host="api.desifaces.ai")=="400","WEBHOOK_INVALID_EVENT_REJECTION")
    emit("WEBHOOK_NEGATIVE_TESTS")
    start=int(time.time())-5
    before=stripe_call(key,"/v1/billing_portal/configurations/"+portal)
    require(before.get("id")==portal and before.get("livemode") is True
       and before.get("active") is True and before.get("metadata",{}).get("purpose")=="management","PORTAL_METADATA_TARGET")
    after=stripe_call(key,"/v1/billing_portal/configurations/"+portal,
        form=[("metadata["+MARKER+"]",nonce)],idem=nonce+"-event")
    require(after.get("metadata",{}).get(MARKER)==nonce and after.get("features")==before.get("features"),"PORTAL_UNEXPECTED_FEATURE_CHANGE")
    deadline=time.monotonic()+180
    while time.monotonic()<deadline:
        events=pages(key,"/v1/events",{"type":EVENT,"created[gte]":start})
        for e in events:
            obj=(e.get("data") or {}).get("object") or {}
            if e.get("livemode") is not True or obj.get("id")!=portal or (obj.get("metadata") or {}).get(MARKER)!=nonce: continue
            event=e.get("id","")
            require(re.fullmatch(r"evt_[A-Za-z0-9]+",event),"STRIPE_EVENT_ID")
            # Exact provider-issued ID, live mode, destination object and metadata.
            query=f"""SELECT count(*) FROM public.payment_gateway_webhook_events
            WHERE gateway_provider='stripe' AND gateway_event_id='{event}'
            AND event_type='{EVENT}' AND livemode=true AND object_id='{portal}'
            AND process_status='ignored' AND processed_at IS NOT NULL
            AND payload_json #>> '{{data,object,metadata,{MARKER}}}'='{nonce}';"""
            if psql(query)=="1":
                emit("ACTUAL_PUBLIC_STRIPE_SIGNED_DELIVERY")
                return event
        time.sleep(3)
    raise RuntimeError("ACTUAL_PROVIDER_DELIVERY_NOT_OBSERVED")

def self_test():
    original="\n".join(f"location ^~ /{i}/ {{ proxy_pass http://127.0.0.1:{20000+i}/; }}" for i in range(len(ROUTES)-1))
    original+="\nlocation ^~ /pricing/ { proxy_pass http://127.0.0.1:29999/; }"
    maintenance,webhook=make_ingress(original,29999)
    assert "proxy_pass" not in maintenance and webhook.count("proxy_pass")==1
    assert "location = /pricing/api/payments/webhooks/stripe" in webhook
    try: make_ingress(original+"\nproxy_pass http://www.example.com;",29999)
    except RuntimeError: pass
    else: raise AssertionError("unexpected route accepted")
    sample={"Id":"a"*64,"Config":{"Env":["UNCHANGED=value","STRIPE_SECRET_KEY=old"],"Labels":{}},
      "HostConfig":{"NetworkMode":"net","PortBindings":{"8009/tcp":[{"HostIp":"127.0.0.1","HostPort":"29999"}]},"RestartPolicy":{"Name":"unless-stopped"}},
      "NetworkSettings":{"Networks":{"net":{"Aliases":["pricing","a"*12]}}},"Mounts":[]}
    spec,port,restart=clone_spec(sample,"net",{"STRIPE_SECRET_KEY":"replacement"})
    assert port==29999 and restart["Name"]=="unless-stopped" and spec["HostConfig"]["RestartPolicy"]["Name"]=="no"
    assert set(spec["Env"])=={"UNCHANGED=value","STRIPE_SECRET_KEY=replacement"}
    assert spec["NetworkingConfig"]["EndpointsConfig"]["net"]["Aliases"]==["pricing",PRICING]
    assert sample["Config"]["Env"]==["UNCHANGED=value","STRIPE_SECRET_KEY=old"]
    for bad in ["127.0.0.2","0.0.0.0"]:
        test=copy.deepcopy(sample);test["HostConfig"]["PortBindings"]["8009/tcp"][0]["HostIp"]=bad
        try: clone_spec(test,"net",{})
        except RuntimeError: pass
        else: raise AssertionError("unexpected bind accepted")
    # Verify the already-active path's evidence guard independently of Docker/Stripe.
    records={PRICING:{"id":"old-pricing"}, **{"app-"+str(i):{"id":"same-"+str(i)} for i in range(26)}}
    data={"db":"same-db","redis":"same-redis"}
    before={"phase":"ACTIVE","new":records,"data_ids":data}
    journal=copy.deepcopy(before)
    journal["new"][PRICING]["id"]="new-pricing"
    journal["stripe_activation"]={"image":IMAGE,"provider_delivery_verified":True,"previous_pricing_id":"old-pricing"}
    qualification={"image":IMAGE,"source_blobs":SOURCE,"offline_boundary_tests":"PASS",
        "activation_allowed":False,"db_ids":data,"parent_pricing_id":"old-pricing"}
    state={"phase":"ACTIVE","traffic_reopened":True,"previous_pricing_id":"old-pricing",
        "new_id":"new-pricing","image":IMAGE,"source_blobs":SOURCE,"data_ids":data}
    current={"Id":"new-pricing","Image":IMAGE,"State":{"Running":True}}
    live={n:v["id"] for n,v in journal["new"].items()}|data
    valid=(qualification,journal,before,state,current,live)
    completed_activation_identity(*valid)
    for pos,k,v in ((3,"phase","OPENING_TRAFFIC"),(0,"parent_pricing_id","wrong"),
        (4,"Image","wrong"),(5,"db","wrong"),(5,"app-0","wrong")):
        args=copy.deepcopy(list(valid));args[pos][k]=v
        try:completed_activation_identity(*args)
        except RuntimeError:pass
        else:raise AssertionError("unverified active state accepted")
    emit("ALREADY_ACTIVE_IDENTITY_SELF_TEST")
    emit("STRIPE_CUTOVER_SELF_TEST")

def completed_activation_identity(qualification,journal,before,state,current,live):
    # Never interpret an installed image alone as a successful payment launch.
    require(journal.get("phase")=="ACTIVE" and len(journal["new"])==27 and len(journal["data_ids"])==2,"CANONICAL_RELEASE_NOT_ACTIVE")
    ids={n:v["id"] for n,v in journal["new"].items()}|journal["data_ids"]
    old_ids={n:v["id"] for n,v in before["new"].items()}|before["data_ids"]
    require(len(ids)==29 and set(ids)==set(old_ids) and live==ids,"CANONICAL_RUNNING_SET_DRIFT")
    require(journal["data_ids"]==before["data_ids"]==qualification["db_ids"]==state["data_ids"],"DATA_IDENTITY_DRIFT")
    require(all(ids[n]==old_ids[n] for n in ids if n!=PRICING),"UNRELATED_APPLICATION_IDENTITY_DRIFT")
    marker=journal.get("stripe_activation") or {}
    require(qualification.get("image")==IMAGE and qualification.get("source_blobs")==SOURCE
        and qualification.get("offline_boundary_tests")=="PASS" and qualification.get("activation_allowed") is False,
        "QUALIFICATION_RECEIPT_DRIFT")
    require(marker.get("image")==IMAGE and marker.get("provider_delivery_verified") is True
        and marker.get("previous_pricing_id")==qualification["parent_pricing_id"]==old_ids[PRICING]==state["previous_pricing_id"],
        "ACTIVATION_JOURNAL_BINDING_DRIFT")
    require(state.get("phase")=="ACTIVE" and state.get("traffic_reopened") is True,
        "ACTIVATION_RECEIPT_NOT_ACTIVE")
    require(state.get("image")==IMAGE and state.get("source_blobs")==SOURCE
        and state.get("new_id")==current["Id"]==ids[PRICING]
        and current["Image"]==IMAGE and current["State"]["Running"],
        "ACTIVE_PRICING_IDENTITY_DRIFT")
    require(state["new_id"]!=state["previous_pricing_id"],"PRICING_REPLACEMENT_IDENTITY")

def verify_active():
    """Verification only. No backup restoration, Docker create/update, reload, or Stripe writes."""
    require(socket.gethostname().split(".")[0]=="desifaces-clean-os-20261110","WRONG_PRODUCTION_HOST")
    journal=readj(JOURNAL); qualification=readj(QUAL); current=inspect(PRICING)
    marker=journal.get("stripe_activation") or {}
    require(isinstance(marker.get("receipt"),str),"STRIPE_ACTIVATION_JOURNAL_MISSING")
    path=Path(marker["receipt"]).resolve()
    require(path.parent.parent==HOME.resolve() and path.parent.name.startswith("desifaces-stripe-activation-")
        and path.name=="activation-receipt.json","ACTIVATION_RECEIPT_PATH")
    root=path.parent
    state=readj(path)
    emit("ACTIVATION_RECEIPT_PHASE",state.get("phase","MISSING"))
    before=readj(root/"original-release-journal.json")
    completed_activation_identity(qualification,journal,before,state,current,live_set())
    emit("EXACT_QUALIFIED_STRIPE_IMAGE_ALREADY_RUNNING")
    emit("PRODUCTION_RUNNING_CONTAINER_COUNT","29")
    emit("PRODUCTION_DATABASE_REDIS_AND_OTHER_26_APPLICATIONS_UNCHANGED")
    verify_source(current["Id"])
    require(readj(root/"financial-before.json")==readj(root/"financial-after.json"),
        "RECORDED_CUTOVER_FINANCIAL_FINGERPRINT_MISMATCH")
    emit("RECORDED_CUTOVER_FINANCIAL_ROWS_UNCHANGED")
    dump=root/"production-pre-stripe.dump"
    digest=hashlib.sha256()
    with dump.open("rb") as f:
        for chunk in iter(lambda:f.read(1024*1024),b""):digest.update(chunk)
    require(digest.hexdigest()==state.get("backup_sha256"),"PRECUTOVER_BACKUP_HASH_DRIFT")
    emit("PRECUTOVER_BACKUP_SHA256_VERIFIED")
    original=(root/"original.conf").read_bytes()
    require(sha(original)==state.get("ingress_sha256")==journal["active_ingress_sha256"]
        and run("sudo","-n","cat",NGINX)==original,"PRODUCTION_INGRESS_NOT_REOPENED")
    emit("PRODUCTION_INGRESS_RESTORED")
    env=env_of(current)
    require(env.get("DF_PAYMENT_GATEWAY_ENABLED","").lower()=="true"
        and env.get("DF_PAYMENT_GATEWAY_PROVIDER")=="stripe"
        and env.get("STRIPE_API_VERSION")==API_VERSION
        and env.get("STRIPE_BILLING_PORTAL_ENABLED","").lower()=="true",
        "ACTIVE_STRIPE_SWITCH_OR_VERSION_DRIFT")
    require(all(env.get(k,"false").lower() in ("","false","0","no","off") for k in
        ("DF_APPLE_IAP_ENABLE","DF_GOOGLE_PLAY_IAP_ENABLE","DF_SUBSCRIPTION_RECONCILER_ENABLED","DF_SUBSCRIPTION_CREDIT_INTEGRITY_ENABLED")),
        "NATIVE_OR_AUTOMATIC_RECONCILIATION_SWITCH_DRIFT")
    key=env.get("STRIPE_SECRET_KEY","")
    require(key.startswith(("sk_live_","rk_live_")) and env.get("STRIPE_PUBLISHABLE_KEY","").startswith("pk_live_")
        and env.get("STRIPE_WEBHOOK_SECRET","").startswith("whsec_"),"LIVE_CREDENTIAL_MODE_DRIFT")
    acct=stripe_call(key,"/v1/account")
    require(acct.get("id")==ACCOUNT and acct.get("charges_enabled") is True
        and acct.get("payouts_enabled") is True,"LIVE_ACCOUNT_IDENTITY_DRIFT")
    emit("LIVE_STRIPE_ACCOUNT_AND_CHARGE_CAPABILITY")
    q=runpy.run_path(str(HERE/"qualify-production-stripe.py"))
    provider=runpy.run_path(str(HERE/"prepare-stripe-provider-config.py"))
    portals=readj(PORTAL)
    raw=q["command"](*D,"exec","-i",DB,"sh","-ec",
        'psql -X -qAt -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$POSTGRES_DB"',data=q["SQL"].encode())
    snapshot=json.loads(raw)
    check_live_prices(key,snapshot)
    credentials={k:env[k] for k in ("STRIPE_SECRET_KEY","STRIPE_PUBLISHABLE_KEY","STRIPE_WEBHOOK_SECRET")}
    prepared=provider["provider"](credentials,False,{"plan_prices":snapshot["plan_prices"]},True)
    configs=prepared["configurations"];eid=prepared["webhook_endpoint_id"]
    require(configs==portals["configurations"] and eid==portals["webhook_endpoint_id"]==state["endpoint"],
        "PORTAL_OR_ENDPOINT_IDENTITY_DRIFT")
    require(env.get("DF_STRIPE_PORTAL_MANAGEMENT_CONFIG_ID")==configs["management"]
        and env.get("DF_STRIPE_PORTAL_PLAN_CHANGE_CONFIG_ID")==configs["acknowledged_plan_change"]
        and env.get("DF_PAYMENT_SUCCESS_URL_BASE")==provider["RETURN_URL"]
        and env.get("DF_PAYMENT_CANCEL_URL_BASE")==provider["RETURN_URL"],"RUNTIME_PORTAL_OR_RETURN_URL_DRIFT")
    endpoint=stripe_call(key,"/v1/webhook_endpoints/"+eid)
    events=set(endpoint.get("enabled_events",[]))
    require(endpoint.get("url")==URL and endpoint.get("livemode") is True and endpoint.get("status")=="enabled"
        and events==set(state["final_events"]) and (provider["REQUIRED_EVENTS"]|provider["RISK_EVENTS"])<=events,
        "LIVE_WEBHOOK_EVENT_SELECTION_DRIFT")
    emit("LIVE_WEBHOOK_REQUIRED_AND_RISK_EVENTS_VERIFIED")
    event=state.get("actual_provider_event_id","")
    portal=configs["management"]
    require(re.fullmatch(r"evt_[A-Za-z0-9]+",event) and re.fullmatch(r"bpc_[A-Za-z0-9]+",portal),"SIGNED_DELIVERY_IDENTITY")
    nonce=state.get("old_name","").removeprefix("df-stripe-rollback-")
    require(re.fullmatch(r"[a-f0-9]{24}",nonce),"ACTIVATION_NONCE")
    # The original actual Stripe ingress proof is retained in the live inbox.
    # No replay, no new webhook and no new customer/payment is created by verification.
    query=f"""SELECT count(*) FROM public.payment_gateway_webhook_events
      WHERE gateway_provider='stripe' AND gateway_event_id='{event}'
      AND event_type='{EVENT}' AND livemode=true AND object_id='{portal}'
      AND process_status='ignored' AND processed_at IS NOT NULL
      AND payload_json #>> '{{data,object,metadata,{MARKER}}}'='{nonce}';"""
    require(psql(query)=="1","RECORDED_ACTUAL_SIGNED_DELIVERY_MISSING")
    emit("ACTUAL_PUBLIC_STRIPE_SIGNED_DELIVERY","VERIFIED_EXISTING")
    wait_routes()
    require(status_http("https://api.desifaces.ai/pricing/api/payments/overview",host="api.desifaces.ai") in {"401","403"},
        "PUBLIC_AUTH_REJECTION")
    emit("PUBLIC_ROUTES_AND_AUTH_REJECTION")
    require(live_set()==({n:v["id"] for n,v in journal["new"].items()}|journal["data_ids"]),"FINAL_CANONICAL_SET_DRIFT")
    emit("STRIPE_GATEWAY_ACTIVATION","ALREADY_ACTIVE_VERIFIED")
    emit("ACTIVATION_RECEIPT",str(path))
    emit("PRODUCTION_MODIFIED","NO")
    emit("NEW_CONTAINERS_CREATED","0")
    emit("STRIPE_WRITE_OR_PAYMENT","NO")

def activate(sandbox):
    require(socket.gethostname().split(".")[0]=="desifaces-clean-os-20261110","WRONG_PRODUCTION_HOST")
    require(os.environ.get("DF_PROD_STRIPE_ACTIVATION_APPROVED")=="confirmed","ACTIVATION_NOT_APPROVED")
    lockpath=HOME/".desifaces-stripe-cutover.lock"
    with lockpath.open("a") as lock:
        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        activate_locked(sandbox)

def activate_locked(sandbox):
    verify_sandbox(sandbox)
    q=runpy.run_path(str(HERE/"qualify-production-stripe.py"))
    provider=runpy.run_path(str(HERE/"prepare-stripe-provider-config.py"))
    receipt=readj(QUAL); portals=readj(PORTAL); journal=readj(JOURNAL)
    require(journal.get("phase")=="ACTIVE" and len(journal["new"])==27 and len(journal["data_ids"])==2,"CANONICAL_RELEASE_NOT_ACTIVE")
    identities={n:v["id"] for n,v in journal["new"].items()}|journal["data_ids"]
    require(len(identities)==29 and live_set()==identities,"CANONICAL_RUNNING_SET_DRIFT")
    current=inspect(PRICING)
    if current["Image"]==IMAGE:
        emit("REPEATED_ACTIVATION_VERIFICATION_ONLY")
        verify_active();return
    require(receipt.get("image")==IMAGE and receipt.get("source_blobs")==SOURCE
        and receipt.get("offline_boundary_tests")=="PASS" and receipt.get("activation_allowed") is False
        and receipt.get("db_ids")==journal["data_ids"]
        and receipt.get("parent_image")==current["Image"]
        and receipt.get("parent_pricing_id")==current["Id"],"QUALIFIED_IMAGE_OR_PARENT_DRIFT")
    require(json.loads(docker("image","inspect",IMAGE))[0]["Id"]==IMAGE,"CANDIDATE_IMAGE_NOT_PRESENT")
    q["verify_runtime"](D,PRICING,current)
    runtimeenv=env_of(current)
    flags=("DF_PAYMENT_GATEWAY_ENABLED","DF_APPLE_IAP_ENABLE","DF_GOOGLE_PLAY_IAP_ENABLE",
           "DF_SUBSCRIPTION_RECONCILER_ENABLED","DF_SUBSCRIPTION_CREDIT_INTEGRITY_ENABLED")
    require(all(runtimeenv.get(k,"false").lower() in ("","false","0","no","off") for k in flags),"EXISTING_PAYMENT_OR_RECONCILER_SWITCH_DRIFT")
    oldid=current["Id"]
    creds=q["load_secure"](); key=creds["STRIPE_SECRET_KEY"]
    # Credentials never leave the host. Re-verify provider config and every live price before maintenance.
    raw=q["command"](*D,"exec","-i",DB,"sh","-ec",
        'psql -X -qAt -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$POSTGRES_DB"',data=q["SQL"].encode())
    snapshot=json.loads(raw)
    check_provider(key,snapshot,receipt)
    prepared=provider["provider"](creds,False,{"plan_prices":snapshot["plan_prices"]},True)
    require(prepared["configurations"]==portals["configurations"]
        and prepared["webhook_endpoint_id"]==portals["webhook_endpoint_id"],"VERIFIED_PORTAL_OR_ENDPOINT_ID_DRIFT")
    eid=prepared["webhook_endpoint_id"]; configs=prepared["configurations"]
    endpoint=stripe_call(key,"/v1/webhook_endpoints/"+eid)
    require(endpoint.get("url")==URL and endpoint.get("livemode") is True and endpoint.get("status")=="enabled","LIVE_ENDPOINT_DRIFT")
    original_events=set(endpoint.get("enabled_events",[])); require(bool(original_events) and "*" not in original_events,"EXPLICIT_WEBHOOK_EVENT_LIST_REQUIRED")
    final_events=original_events|provider["REQUIRED_EVENTS"]|provider["RISK_EVENTS"]
    proof_events=final_events|{EVENT}
    # No native payment enablement; no background changes to historical entitlements.
    overlay={**creds,"DF_PAYMENT_GATEWAY_ENABLED":"true","DF_PAYMENT_GATEWAY_PROVIDER":"stripe",
        "STRIPE_API_VERSION":API_VERSION,"STRIPE_BILLING_PORTAL_ENABLED":"true",
        "DF_PAYMENT_SUCCESS_URL_BASE":provider["RETURN_URL"],"DF_PAYMENT_CANCEL_URL_BASE":provider["RETURN_URL"],
        "DF_STRIPE_PORTAL_MANAGEMENT_CONFIG_ID":configs["management"],
        "DF_STRIPE_PORTAL_PLAN_CHANGE_CONFIG_ID":configs["acknowledged_plan_change"],
        "DF_SUBSCRIPTION_RECONCILER_ENABLED":"false","DF_SUBSCRIPTION_CREDIT_INTEGRITY_ENABLED":"false"}
    spec,port,restart=clone_spec(current,journal["network"],overlay)
    require(restart.get("Name") in ("unless-stopped","always","no","on-failure"),"RESTART_POLICY")
    target=run("sudo","-n","readlink","-f",NGINX).decode().strip()
    original=run("sudo","-n","cat",NGINX)
    require(target==journal["nginx_real_path"] and target.startswith("/etc/nginx/")
        and sha(original)==journal["active_ingress_sha256"],"ACTIVE_INGRESS_DRIFT")
    maint,webhook=make_ingress(original.decode(),port)
    wait_routes()
    fresh_guard()
    # All preflight checks completed without production writes.
    root=Path(tempfile.mkdtemp(prefix="desifaces-stripe-activation-",dir=HOME))
    emit("STRIPE_ACTIVATION_DIRECTORY",str(root))
    nonce=secrets.token_hex(12)
    newname="df-stripe-next-"+nonce; oldname="df-stripe-rollback-"+nonce
    original_conf=root/"original.conf"; original_conf.write_bytes(original)
    maint_conf=root/"maintenance.conf"; maint_conf.write_text(maint)
    webhook_conf=root/"webhook-only.conf"; webhook_conf.write_text(webhook)
    (root/"original-release-journal.json").write_bytes(JOURNAL.read_bytes())
    (root/"private-original-pricing-inspect.json").write_text(json.dumps(current))
    # Private state is recoverable after terminal disconnect; no secrets in the public output.
    state={"phase":"PREFLIGHT","previous_pricing_id":oldid,"old_name":oldname,"new_name":newname,
           "new_id":None,"image":IMAGE,"ingress_sha256":sha(original),"ingress_target":target,
           "endpoint":eid,"original_events":sorted(original_events),"final_events":sorted(final_events),
           "maintenance_started":False,"events_touched":False,"traffic_reopened":False,
           "data_ids":journal["data_ids"],"source_blobs":SOURCE}
    def save(phase=None):
        if phase: state["phase"]=phase
        writej(root/"activation-receipt.json",state)
    save()
    newcid=None
    try:
        # Backup before the maintenance window. Never use it to overwrite live data.
        state["backup_sha256"]=backup(root);save("BACKED_UP")
        require(live_set()==identities and run("sudo","-n","cat",NGINX)==original,"BASELINE_CHANGED_AFTER_BACKUP")
        fresh_guard()
        # Stage the exact image stopped with the same mounts, command, network, and loopback port.
        newcid=create(newname,spec)
        state["new_id"]=newcid;save("STAGED")
        nextc=inspect(newcid)
        require(nextc["Image"]==IMAGE and not nextc["State"]["Running"] and nextc["Name"]=="/"+newname,"STAGED_IDENTITY")
        require(nextc["HostConfig"]["PortBindings"]==current["HostConfig"]["PortBindings"]
            and nextc["HostConfig"]["NetworkMode"]==current["HostConfig"]["NetworkMode"]
            and env_of(nextc)==dict(x.split("=",1) for x in spec["Env"]),"STAGED_RUNTIME_SPEC_DRIFT")
        emit("EXACT_PRICING_CONTAINER_STAGED")
        pids=nginx_workers()
        state["maintenance_started"]=True;save("ENTERING_MAINTENANCE")
        install_ingress(maint_conf,target,nonce);wait_routes(True);drain(pids)
        wait_routes(True);fresh_guard()
        emit("MAINTENANCE_AND_REQUEST_DRAIN")
        before=fingerprint()
        (root/"financial-before.json").write_text(json.dumps(before))
        require(live_set()==identities,"PRE_STOP_RUNNING_SET_DRIFT")
        docker("stop","--time","25",oldid,timeout=55)
        require(not inspect(oldid)["State"]["Running"],"OLD_PRICING_STOP_FAILED")
        docker("rename",oldid,oldname);docker("rename",newcid,PRICING)
        save("STARTING_PRICING")
        docker("start",newcid)
        wait_pricing(newcid,port);verify_source(newcid)
        cfg=env_of(inspect(newcid))
        require(all(cfg.get(k)==v for k,v in overlay.items()),"NEW_EFFECTIVE_CONFIG_DRIFT")
        runtime_probe=b"""import json
from app.config import settings
from app.services.subscription_reconciler_loop import reconciler_enabled
assert settings.DF_PAYMENT_GATEWAY_ENABLED and settings.DF_PAYMENT_GATEWAY_PROVIDER=='stripe'
assert settings.STRIPE_SECRET_KEY.startswith(('sk_live_','rk_live_'))
assert settings.STRIPE_PUBLISHABLE_KEY.startswith('pk_live_')
assert settings.STRIPE_WEBHOOK_SECRET.startswith('whsec_')
assert not settings.DF_GOOGLE_PLAY_IAP_ENABLE and not getattr(settings,'DF_APPLE_IAP_ENABLE',False)
assert not reconciler_enabled()
print('PASS')
"""
        require(docker("exec","-i",newcid,"python","-",data=runtime_probe).strip().endswith(b"PASS"),"LIVE_SETTINGS_VALIDATION_FAILED")
        require(fingerprint()==before,"PRETRAFFIC_FINANCIAL_STATE_CHANGED")
        emit("FINANCIAL_DATA_UNCHANGED_AFTER_PRICING_STARTUP")
        # Exercise the actual candidate resolvers against the existing DB in a read-only transaction.
        catalog_code=("import asyncio,json\nfrom decimal import Decimal\nfrom app.db import ensure_db_pool\n"
            "from app.api.routes.payments import _resolve_plan_async,_resolve_wallet_topup_pack\n"
            "snapshot="+repr({"plan_prices":snapshot["plan_prices"],"pack_prices":snapshot["pack_prices"]})+"\n"
            "def emit(k,v): print(k+'='+json.dumps(v,sort_keys=True),flush=True)\n"
            +q["PROBE"][q["PROBE"].index("async def check_effective_catalog():"):])
        raw=docker("exec","-i",newcid,"python","-",data=catalog_code.encode(),timeout=90).decode()
        results=[json.loads(l.split("=",1)[1]) for l in raw.splitlines() if l.startswith("EFFECTIVE_CHECKOUT_CATALOG=")]
        require(results==[{"plans":8,"packs":6,"mismatches":[]}],"CANDIDATE_LIVE_CATALOG_DRIFT")
        emit("LIVE_CANDIDATE_ALL_14_CATALOG_MAPPINGS")
        # Only webhook is public; checkout and other routes remain in maintenance.
        install_ingress(webhook_conf,target,nonce);wait_routes(True)
        # Endpoint creation is forbidden. Add only required events to the existing endpoint.
        latest=stripe_call(key,"/v1/webhook_endpoints/"+eid)
        require(set(latest.get("enabled_events",[]))==original_events,"WEBHOOK_EVENTS_CONCURRENT_CHANGE")
        if proof_events!=original_events:
            state["events_touched"]=True;save("CONFIGURING_WEBHOOK")
            change_events(key,eid,proof_events,nonce+"-proof-events")
        emit("STRIPE_ASYNC_AND_RISK_EVENTS_CONFIGURED")
        event=signed_delivery(key,creds["STRIPE_WEBHOOK_SECRET"],eid,configs["management"],nonce)
        state["actual_provider_event_id"]=event;save("SIGNED_DELIVERY_VERIFIED")
        if proof_events!=final_events: change_events(key,eid,final_events,nonce+"-final-events")
        verified=stripe_call(key,"/v1/webhook_endpoints/"+eid)
        require(set(verified.get("enabled_events",[]))==final_events,"FINAL_WEBHOOK_EVENT_DRIFT")
        require(fingerprint()==before,"FINANCIAL_STATE_CHANGED_DURING_WEBHOOK_PROOF")
        (root/"financial-after.json").write_text(json.dumps(fingerprint()))
        emit("ALL_EXISTING_FINANCIAL_ROWS_UNCHANGED")
        expected=dict(identities);expected[PRICING]=newcid
        require(live_set()==expected,"FINAL_CANONICAL_SET_DRIFT")
        # Keep identical restart behavior. Keep old stopped container only as a rollback anchor.
        policy=restart.get("Name") or "no"
        if policy=="on-failure" and restart.get("MaximumRetryCount",0): policy+=":"+str(restart["MaximumRetryCount"])
        docker("update","--restart",policy,newcid)
        journal["new"][PRICING]["id"]=newcid
        journal["stripe_activation"]={"receipt":str(root/"activation-receipt.json"),"image":IMAGE,
            "previous_pricing_id":oldid,"provider_delivery_verified":True}
        writej(JOURNAL,journal)
        state["traffic_reopened"]=True;save("OPENING_TRAFFIC")
        # After this point do not roll back to the disabled handler automatically:
        # real customer payment events may have begun.
        install_ingress(original_conf,target,nonce);wait_routes()
        require(live_set()==expected and run("sudo","-n","cat",NGINX)==original,"POST_TRAFFIC_RUNTIME_DRIFT")
        require(status_http("https://api.desifaces.ai/pricing/api/payments/overview",host="api.desifaces.ai") in {"401","403"},"PUBLIC_AUTH_REJECTION")
        save("ACTIVE")
        emit("PRODUCTION_RUNNING_CONTAINER_COUNT","29")
        emit("PRODUCTION_DATABASE_REDIS_AND_OTHER_26_APPLICATIONS_UNCHANGED")
        emit("STRIPE_GATEWAY_ACTIVATION","ACTIVE")
        emit("LIVE_PAYMENT_OR_CUSTOMER_CREATED_BY_DEPLOYMENT","NO")
        emit("HISTORICAL_SUBSCRIPTIONS_AND_ENTITLEMENTS","PRESERVED")
        emit("OLD_PRICING_CONTAINER","STOPPED_ROLLBACK_ONLY")
        emit("ACTIVATION_RECEIPT",str(root/"activation-receipt.json"))
        emit("AUTHENTICATED_PUBLIC_BROWSER_ACCEPTANCE","REQUIRED")
    except BaseException as e:
        emit("ACTIVATION_FAILURE",str(e) if isinstance(e,RuntimeError) else type(e).__name__)
        # Keep evidence private; do not include exception arguments, which can contain secrets.
        try:
            if newcid:
                p=subprocess.run([*D,"logs","--tail","150",newcid],stdout=subprocess.PIPE,stderr=subprocess.PIPE,timeout=15)
                (root/"private-pricing-runtime.log").write_bytes(p.stdout+b"\n"+p.stderr)
        except Exception: pass
        if state["traffic_reopened"]:
            # The new live handler must remain available after potential customer payments.
            try:
                install_ingress(webhook_conf,target,nonce);wait_routes(True)
                save("LIVE_WEBHOOK_ONLY_REVIEW_REQUIRED")
                emit("CUSTOMER_CHECKOUT_PAUSED_WEBHOOK_RETAINED")
            except Exception:
                save("LIVE_INGRESS_REVIEW_REQUIRED")
                emit("POST_OPEN_INGRESS_REVIEW_REQUIRED")
            raise RuntimeError("POST_OPEN_REVIEW_REQUIRED_NO_AUTOMATIC_PAYMENT_ROLLBACK") from None
        errors=[]
        if state["events_touched"]:
            try:
                change_events(key,eid,original_events,nonce+"-rollback-events")
            except Exception: errors.append("WEBHOOK_EVENTS_ROLLBACK")
        if state["maintenance_started"]:
            try:
                install_ingress(maint_conf,target,nonce);wait_routes(True)
            except Exception: errors.append("MAINTENANCE_ROUTE_RECOVERY")
        try:
            # A failed create response may still have created a stopped container; resolve by exact nonce name.
            if newcid is None:
                p=subprocess.run([*D,"inspect",newname],stdout=subprocess.PIPE,stderr=subprocess.PIPE,timeout=15)
                if p.returncode==0:
                    c=json.loads(p.stdout)[0]
                    require(c["Image"]==IMAGE and c["Config"]["Labels"].get("desifaces.stripe.release")==IMAGE,"ROLLBACK_STAGED_IDENTITY")
                    newcid=c["Id"]
            if newcid:
                c=inspect(newcid)
                require(c["Image"]==IMAGE,"ROLLBACK_CANDIDATE_IDENTITY")
                if c["State"]["Running"]:docker("stop","--time","15",newcid,timeout=40)
                docker("rm",newcid)
            old=inspect(oldid)
            if old["Name"]!="/"+PRICING:docker("rename",oldid,PRICING)
            if not inspect(oldid)["State"]["Running"]:docker("start",oldid)
            wait_pricing(oldid,port)
        except Exception: errors.append("ORIGINAL_PRICING_RECOVERY")
        if state["maintenance_started"]:
            try:
                install_ingress(original_conf,target,nonce);wait_routes()
            except Exception: errors.append("INGRESS_ROLLBACK")
        try:
            require(live_set()==identities,"ROLLBACK_SET_DRIFT")
            writej(JOURNAL,readj(root/"original-release-journal.json"))
        except Exception: errors.append("ORIGINAL_IDENTITY_RECOVERY")
        state["rollback_errors"]=errors
        save("ROLLED_BACK" if not errors else "ROLLBACK_REVIEW_REQUIRED")
        emit("ROLLBACK",errors or "PASS")
        emit("DATABASE_RESTORE_OR_DELETION","NO")
        emit("RECOVERY_RECEIPT",str(root/"activation-receipt.json"))
        raise RuntimeError("ACTIVATION_BLOCKED") from None

def main():
    os.umask(0o077)
    p=argparse.ArgumentParser()
    p.add_argument("--self-test",action="store_true")
    p.add_argument("--apply",action="store_true")
    p.add_argument("--verify-active",action="store_true")
    p.add_argument("--sandbox-receipt",type=Path)
    a=p.parse_args()
    if a.self_test: self_test();return
    if a.verify_active:
        require(not a.apply,"VERIFY_AND_APPLY_MUTUALLY_EXCLUSIVE")
        verify_active();return
    require(a.apply and a.sandbox_receipt is not None,"EXPLICIT_APPLY_AND_SANDBOX_RECEIPT_REQUIRED")
    def interrupted(signum,frame): raise RuntimeError("INTERRUPTED")
    signal.signal(signal.SIGTERM,interrupted);signal.signal(signal.SIGHUP,interrupted)
    activate(a.sandbox_receipt)

if __name__=="__main__":
    try:main()
    except Exception as e:
        emit("STRIPE_DEPLOYMENT_STOPPED",str(e) if isinstance(e,RuntimeError) else type(e).__name__)
        raise SystemExit(1)
