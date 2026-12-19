#!/usr/bin/env python3
"""Freeze and qualify Stripe payment boundary, without enabling charges.

No live writes to PostgreSQL, Stripe, or the running pricing service.
The candidate uses the existing immutable application image as its base.
Only an ephemeral network-none test container is created and removed.
"""
import ast
import hashlib
import json
import os
import re
import runpy
import socket
import stat
import subprocess
import sys
import tempfile
from pathlib import Path

ACCOUNT = "acct_1TIIxvPA22bn06oY"
CANDIDATE = Path("/home/azureuser/.desifaces-secrets/stripe-live-candidate-lz_fbu1y.json")
BASE = {
    "api/routes/payments.py": "a776ca75e261cabd089d8296396cf56d0f6c473e",
    "api/routes/payment_webhooks.py": "1c099a58b701bc1c2bfc1cfde48d923b81992e9f",
    "services/gateways/stripe_gateway.py": "c445ecc274ac90037027c5379633cf6ffc523b28",
    "services/payments/wallet_fulfillment_service.py": "b8c742dcba42ecbd3beb0d4834780fe3304b9b1f",
}
SQL = """
BEGIN READ ONLY;
SELECT json_build_object(
  'customers',(SELECT coalesce(json_agg(q),'[]'::json) FROM (
     SELECT user_id,gateway_customer_id FROM payment_gateway_customers
     WHERE gateway_provider='stripe' AND is_default
  ) q),
  'subscriptions',(SELECT coalesce(json_agg(q),'[]'::json) FROM (
     SELECT user_id,gateway_customer_id,gateway_subscription_id,plan_code,subscription_state,
       entitlement_state,metadata_json->>'livemode' AS recorded_livemode,
       (current_period_end<now()) AS period_ended
     FROM payment_plan_subscriptions WHERE gateway_provider='stripe'
       AND (subscription_state IN ('trialing','active','past_due','unpaid','paused','incomplete')
          OR entitlement_state IN ('active','grace'))
  ) q),
  'open_checkouts',(SELECT coalesce(json_agg(q),'[]'::json) FROM (
     SELECT user_id,gateway_checkout_session_id,mode,purpose,status,
       expires_at<now() AS locally_expired
     FROM payment_gateway_checkout_sessions WHERE gateway_provider='stripe' AND status IN ('created','open')
  ) q),
  'plan_prices',(SELECT coalesce(json_agg(q),'[]'::json) FROM (
     SELECT plan_code AS code,upper(currency) AS currency,country_code,
       price_money::text AS amount,
       coalesce(nullif(trim(stripe_price_id),''),metadata_json->>'stripe_price_id') AS price_id
     FROM pricing_plan_prices WHERE is_active AND is_public AND self_serve
       AND NOT contact_sales AND price_money>0
  ) q),
  'pack_prices',(SELECT coalesce(json_agg(q),'[]'::json) FROM (
     SELECT code,upper(currency) AS currency,country_code,price_money::text AS amount,
       credits, metadata_json->>'stripe_price_id' AS price_id
     FROM pricing_credit_packs WHERE is_active
  ) q)
);
ROLLBACK;
"""
# Executed via stdin by the existing pricing container. Never prints key material,
# Stripe object IDs, customer emails, checkout URLs or complete Stripe responses.
PROBE = r'''
import asyncio
import json
import re
import urllib.parse
import urllib.request
import urllib.error
from collections import Counter
from decimal import Decimal
from app.config import settings
from app.db import ensure_db_pool
from app.api.routes.payments import _resolve_plan_async, _resolve_wallet_topup_pack

def emit(k,v): print(k+"="+json.dumps(v,sort_keys=True),flush=True)
def read(endpoint, params=None):
    if not endpoint.startswith("/v1/"): raise RuntimeError("INVALID_STRIPE_ENDPOINT")
    url="https://api.stripe.com"+endpoint
    if params:url+="?"+urllib.parse.urlencode(params,doseq=True)
    r=urllib.request.Request(url,headers={"Authorization":"Bearer "+credentials["STRIPE_SECRET_KEY"],
        "Stripe-Version":settings.STRIPE_API_VERSION},method="GET")
    try:
        with urllib.request.urlopen(r,timeout=15) as h:return json.load(h),"OK"
    except urllib.error.HTTPError as exc:return None,"HTTP_"+str(exc.code)
    except Exception as exc:return None,type(exc).__name__
def get_ref(kind, ref, prefix):
    if not isinstance(ref,str) or not re.fullmatch(prefix+r"[A-Za-z0-9_]+",ref):return None,"INVALID_REF"
    obj,status=read("/v1/"+kind+"/"+ref)
    if obj and obj.get("livemode") is not True:return None,"NOT_LIVE"
    if obj and obj.get("deleted"):return None,"DELETED"
    return obj,status
def pages(endpoint, params=None):
    rows=[]; params=dict(params or {},limit=100)
    while True:
        page,status=read(endpoint,params)
        if status!="OK":return [],status
        chunk=page.get("data")
        if not isinstance(chunk,list):return [],"INVALID_RESPONSE"
        rows.extend(chunk)
        if not page.get("has_more"):return rows,"OK"
        if not chunk or len(rows)>=1000:return [],"PAGINATION_REVIEW"
        params["starting_after"]=chunk[-1]["id"]
account,status=read("/v1/account")
if status!="OK" or account.get("id")!=expected_account or account.get("charges_enabled") is not True:
    raise RuntimeError("LIVE_ACCOUNT_REVALIDATION_FAILED")
emit("LIVE_ACCOUNT_REVALIDATED",True)
if settings.DF_PAYMENT_GATEWAY_ENABLED or getattr(settings,"DF_APPLE_IAP_ENABLE",False) or getattr(settings,"DF_GOOGLE_PLAY_IAP_ENABLE",False):
    raise RuntimeError("UNEXPECTED_PAYMENT_SWITCH_CHANGE")

customer_results=[]; customers={}
for i,r in enumerate(snapshot["customers"],1):
    obj,status=get_ref("customers",r["gateway_customer_id"],"cus_")
    if obj and (obj.get("metadata") or {}).get("df_user_id") not in (None,"",str(r["user_id"])):
        status="OWNER_MISMATCH"
    if obj and status=="OK":customers[r["gateway_customer_id"]]=str(r["user_id"])
    customer_results.append({"record":i,"status":status})
emit("CUSTOMER_REFERENCES",customer_results)
remote,status=pages("/v1/subscriptions",{"status":"all"})
emit("ACCOUNT_SUBSCRIPTION_LIST_STATUS",status)
active=[x for x in remote if x.get("status") in ("trialing","active","past_due","unpaid","paused","incomplete")]
emit("LIVE_SUBSCRIPTION_STATUS_COUNTS",dict(Counter(x.get("status") for x in active)))
local_refs={r["gateway_subscription_id"] for r in snapshot["subscriptions"]}
subresults=[]
for i,r in enumerate(snapshot["subscriptions"],1):
    obj,lookup=get_ref("subscriptions",r["gateway_subscription_id"],"sub_")
    owner=str(r["user_id"])
    matches=[x for x in active if (x.get("metadata") or {}).get("df_user_id")==owner
           or (x.get("customer")==r["gateway_customer_id"] and customers.get(x.get("customer"))==owner)]
    status=lookup
    if obj and (obj.get("customer")!=r["gateway_customer_id"] or
         (obj.get("metadata") or {}).get("df_user_id") not in (None,"",owner)):
        status="OWNER_OR_CUSTOMER_MISMATCH"
    subresults.append({"record":i,"local_state":r["subscription_state"],"local_plan":r["plan_code"],
        "recorded_mode":r["recorded_livemode"] if r["recorded_livemode"] in ("true","false") else "unknown",
        "period_ended":r["period_ended"],"reference_status":status,
        "candidate_live_matches":len(matches),
        "exact_reference_present":any(x.get("id")==r["gateway_subscription_id"] for x in matches)})
emit("SUBSCRIPTION_RECONCILIATION",subresults)
emit("UNLINKED_LIVE_ACTIVE_SUBSCRIPTIONS",sum(x.get("id") not in local_refs for x in active))
checkout=[]
for i,r in enumerate(snapshot["open_checkouts"],1):
    obj,status=get_ref("checkout/sessions",r["gateway_checkout_session_id"],"cs_")
    checkout.append({"record":i,"mode":r["mode"],"purpose":r["purpose"],"locally_expired":r["locally_expired"],
      "remote_status":obj.get("status") if obj else status,
      "payment_status":obj.get("payment_status") if obj else None,
      "reference_mode":"test" if str(r["gateway_checkout_session_id"]).startswith("cs_test_") else "live_or_unknown"})
emit("OPEN_CHECKOUT_RECONCILIATION",checkout)
plans={r["price_id"] for r in snapshot["plan_prices"]}
configs,status=pages("/v1/billing_portal/configurations",{"active":"true","is_default":"true"})
coverage=[]
for item in configs:
    if item.get("livemode") is not True:continue
    f=(item.get("features") or {}).get("subscription_update") or {}
    allowed={p for x in f.get("products",[]) for p in x.get("prices",[])}
    coverage.append({"default":item.get("is_default"),"active":item.get("active"),
        "price_updates_enabled":bool(f.get("enabled") and "price" in f.get("default_allowed_updates",[])),
        "catalog_plan_prices_supported":len(allowed & plans),"catalog_total":len(plans),
        "proration_behavior":f.get("proration_behavior")})
emit("LIVE_PORTAL_CONFIGURATION",{"status":status,"configurations":coverage})
endpoints,status=pages("/v1/webhook_endpoints")
need={"checkout.session.completed","checkout.session.async_payment_succeeded","checkout.session.async_payment_failed",
      "checkout.session.expired","customer.subscription.created","customer.subscription.updated",
      "customer.subscription.deleted","invoice.paid","invoice.payment_failed","payment_intent.payment_failed"}
expected="https://api.desifaces.ai/pricing/api/payments/webhooks/stripe"
matches=[x for x in endpoints if x.get("url")==expected and x.get("livemode") is True and x.get("status")=="enabled"]
emit("WEBHOOK_REQUIRED_EVENTS",{"status":status,"active_exact_endpoint_count":len(matches),
    "missing":[sorted(need-set(x.get("enabled_events") or [])) if "*" not in (x.get("enabled_events") or []) else [] for x in matches]})
async def check_effective_catalog():
    pool=await ensure_db_pool()
    bad=[]
    async with pool.acquire() as conn:
        async with conn.transaction(readonly=True):
            for r in snapshot["plan_prices"]:
                try:
                    result=await _resolve_plan_async(conn,r["code"],country_code=r["country_code"] or "US")
                    if result["price_id"]!=r["price_id"] or result["currency"]!=r["currency"]:
                        bad.append(r["code"]+":"+r["currency"])
                except Exception as e:bad.append(r["code"]+":"+r["currency"]+":"+type(e).__name__)
            for r in snapshot["pack_prices"]:
                try:
                    result=await _resolve_wallet_topup_pack(conn,pack_code=r["code"],currency=r["currency"],
                        country_code=r["country_code"] or "US",amount_minor=int(Decimal(r["amount"])*100),
                        credits_to_grant=str(r["credits"]))
                    if result["stripe_price_id"]!=r["price_id"]:bad.append(r["code"]+":"+r["currency"])
                except Exception as e:bad.append(r["code"]+":"+r["currency"]+":"+type(e).__name__)
    emit("EFFECTIVE_CHECKOUT_CATALOG",{"plans":len(snapshot["plan_prices"]),"packs":len(snapshot["pack_prices"]),"mismatches":bad})
    await pool.close()
asyncio.run(check_effective_catalog())
'''
def need(ok,msg):
    if not ok:raise RuntimeError(msg)
def blob(data):return hashlib.sha1(b"blob "+str(len(data)).encode()+b"\0"+data).hexdigest()
def emit(k,v="PASS"):print(k+"="+(v if isinstance(v,str) else json.dumps(v,sort_keys=True)),flush=True)
def command(*args,data=None,timeout=120):
    p=subprocess.run(args,input=data,stdout=subprocess.PIPE,stderr=subprocess.PIPE,timeout=timeout)
    if p.returncode:raise RuntimeError("COMMAND_FAILED:"+str(args[0])+":"+str(p.returncode))
    return p.stdout
def load_secure():
    st=CANDIDATE.lstat()
    need(stat.S_ISREG(st.st_mode) and st.st_uid==os.getuid() and st.st_mode&0o077==0,"CANDIDATE_SECRET_PERMISSIONS")
    doc=json.loads(CANDIDATE.read_text())
    need(doc["account_id"]==ACCOUNT and doc["activation_allowed"] is False,"CREDENTIAL_CANDIDATE_IDENTITY")
    env=doc["environment"]
    need(set(env)=={"STRIPE_SECRET_KEY","STRIPE_PUBLISHABLE_KEY","STRIPE_WEBHOOK_SECRET"},"CREDENTIAL_KEYS")
    need(re.fullmatch(r"(sk|rk)_live_[A-Za-z0-9_]+",env["STRIPE_SECRET_KEY"]) and
         re.fullmatch(r"pk_live_[A-Za-z0-9_]+",env["STRIPE_PUBLISHABLE_KEY"]) and
         re.fullmatch(r"whsec_[A-Za-z0-9_]+",env["STRIPE_WEBHOOK_SECRET"]),"CREDENTIAL_MODES")
    return env
def verify_runtime(d,pricing,current):
    # Validate runtime source before doing any build; no code-replacing mounts.
    modules=["app."+key.removesuffix(".py").replace("/",".") for key in BASE]
    code="import importlib.util,json,pathlib,hashlib\nmods="+repr(modules)+"\n"
    code+="out={}\nfor m in mods:\n p=pathlib.Path(importlib.util.find_spec(m).origin); b=p.read_bytes(); out[m]=[str(p),hashlib.sha1(b'blob '+str(len(b)).encode()+b'\\0'+b).hexdigest()]\nprint(json.dumps(out))\n"
    result=json.loads(command(*d,"exec","-i",pricing,"python","-",data=code.encode()))
    for path,expected in BASE.items():
        runtime,sha=result["app."+path.removesuffix(".py").replace("/",".")]
        need(runtime=="/app/app/"+path and sha==expected,"BASELINE_SOURCE_DRIFT:"+path)
        for mount in current.get("Mounts",[]):
            target=mount["Destination"].rstrip("/")
            need(not(runtime==target or runtime.startswith(target+"/")),"CODE_MOUNT_SHADOW:"+path)
    emit("EXACT_GIT_RUNTIME_BASELINE")

def build_and_test(d,current,source,root,test):
    # Build one immutable candidate (no secrets in Docker context).
    context=root/"build";context.mkdir()
    hashes={}
    base_tag="df-pricing-stripe-base:"+current["Image"].removeprefix("sha256:")[:24]
    command(*d,"image","tag",current["Image"],base_tag)
    need(json.loads(command(*d,"image","inspect",base_tag))[0]["Id"]==current["Image"],"BASE_IMAGE_IDENTITY")
    dockerfile=["FROM "+base_tag]
    for rel in BASE:
        if rel=="services/payments/wallet_fulfillment_service.py":continue
        f=source/"services/svc-pricing/app/app"/rel
        data=f.read_bytes();ast.parse(data)
        name=rel.replace("/","_")
        (context/name).write_bytes(data)
        hashes[rel]=blob(data)
        dockerfile.append("COPY "+name+" /app/app/"+rel)
    (context/"test_stripe_boundary.py").write_bytes(test.read_bytes())
    dockerfile.append("COPY test_stripe_boundary.py /opt/desifaces/test_stripe_boundary.py")
    digest=hashlib.sha256(json.dumps(hashes,sort_keys=True).encode()).hexdigest()[:16]
    tag="df-pricing-stripe-candidate:"+digest
    dockerfile.append('LABEL desifaces.stripe_candidate="'+digest+'"')
    (context/"Dockerfile").write_text("\n".join(dockerfile)+"\n")
    # --pull=false; local exact parent ID, no registry downloads.
    command(*d,"build","--pull=false","--network","none","-t",tag,str(context),timeout=300)
    im=json.loads(command(*d,"image","inspect",tag))[0]["Id"]
    emit("CANDIDATE_IMAGE_ID",im)
    # No live DB/network/config mounted. Actual candidate imports, mocked calls.
    paths=[x.split("=",1)[1] for x in current["Config"].get("Env",[]) if x.startswith("PYTHONPATH=")]
    pythonpath=paths[0] if paths else "/app"
    need(len(paths)<=1 and len(pythonpath)<1000 and all(
        re.fullmatch(r"/[A-Za-z0-9_/.-]+",p) for p in pythonpath.split(":") if p
    ),"PYTHONPATH_REVIEW")
    pythonpath=pythonpath.rstrip(":")+":/app"
    tests=subprocess.run([*d,"run","--rm","--network","none","--entrypoint","python",
            "-e","PYTHONPATH="+pythonpath,im,"/opt/desifaces/test_stripe_boundary.py","-v"],
            stdout=subprocess.PIPE,stderr=subprocess.PIPE,timeout=120)
    (root/"private-offline-test.log").write_bytes(tests.stdout+b"\n"+tests.stderr)
    if tests.returncode:
        emit("ACTUAL_IMAGE_PAYMENT_BOUNDARY_TESTS","FAIL")
        emit("PRIVATE_TEST_LOG",str(root/"private-offline-test.log"))
        raise RuntimeError("CANDIDATE_TESTS_FAILED")
    for line in tests.stderr.decode(errors="replace").splitlines():
        if re.fullmatch(r"Ran [0-9]+ tests? in [0-9.]+s",line):emit("TEST_COUNT",line)

    emit("ACTUAL_IMAGE_PAYMENT_BOUNDARY_TESTS")
    return im,hashes


def dev(source):
    need(socket.gethostname().split(".")[0]=="desifaces-dev","WRONG_DEV_HOST")
    d=["docker"];pricing="df-svc-pricing"
    current=json.loads(command(*d,"inspect",pricing))[0]
    need(current["State"]["Running"],"DEV_PRICING_NOT_RUNNING")
    verify_runtime(d,pricing,current)
    root=Path(tempfile.mkdtemp(prefix="desifaces-dev-stripe-qualification-",dir=Path.home()))
    emit("DEV_QUALIFICATION_DIRECTORY",str(root))
    im,hashes=build_and_test(d,current,source.resolve(),root,Path(__file__).with_name("test_stripe_boundary.py"))
    need(json.loads(command(*d,"inspect",pricing))[0]["Id"]==current["Id"],"DEV_PRICING_IDENTITY_CHANGED")
    emit("DEV_CANDIDATE_SOURCE_BLOBS",hashes)
    emit("DEV_PAYMENT_BOUNDARY_IMAGE_TESTS")
    emit("DEV_LIVE_PRICING_MODIFIED","NO")

def main(source):
    need(socket.gethostname().split(".")[0]=="desifaces-clean-os-20261110","WRONG_HOST")
    a=runpy.run_path(str(Path(__file__).with_name("audit-production-stripe.py")))
    j=json.loads(a["JOURNAL"].read_text());d=a["DOCKER"]
    ins=a["inspect"];pricing=a["PRICING"]
    current=ins(pricing)
    need(j["phase"]=="ACTIVE" and current["Id"]==j["new"][pricing]["id"] and current["State"]["Running"],"PRICING_IDENTITY_DRIFT")
    for n,cid in j["data_ids"].items():need(ins(n)["Id"]==cid,"DATA_IDENTITY_DRIFT")
    emit("PRODUCTION_APPLICATION_AND_DATA_IDENTITIES")
    env=load_secure()
    emit("PRIVATE_LIVE_CREDENTIAL_CANDIDATE")
    verify_runtime(d,pricing,current)
    source=source.resolve()
    need((source/"services/svc-pricing/app/app/api/routes/payments.py").is_file(),"SOURCE_NOT_FOUND")
    test=Path(__file__).with_name("test_stripe_boundary.py")
    root=Path(tempfile.mkdtemp(prefix="desifaces-stripe-qualification-",dir=Path.home()))
    emit("QUALIFICATION_DIRECTORY",str(root))
    # Read-only live reconciliation, with credentials passed to an isolated one-shot
    # Python process over stdin; not stored in a log or passed as env/CLI arguments.
    raw=command(*d,"exec","-i",a["DB"],"sh","-ec",
                'psql -X -qAt -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$POSTGRES_DB"',data=SQL.encode())
    snapshot=json.loads(raw)
    need(len(snapshot["plan_prices"])==8 and len(snapshot["pack_prices"])==6,"CATALOG_COUNT_DRIFT")
    code="credentials="+repr(env)+"\nsnapshot="+repr(snapshot)+"\nexpected_account="+repr(ACCOUNT)+"\n"+PROBE
    output=command(*d,"exec","-i",pricing,"python","-",data=code.encode(),timeout=600).decode()
    for val in env.values():need(val not in output,"UNEXPECTED_SECRET_IN_PROBE")
    # Only allow structured result lines to be persisted or displayed.
    allowed={"LIVE_ACCOUNT_REVALIDATED","CUSTOMER_REFERENCES","ACCOUNT_SUBSCRIPTION_LIST_STATUS",
        "LIVE_SUBSCRIPTION_STATUS_COUNTS","SUBSCRIPTION_RECONCILIATION","UNLINKED_LIVE_ACTIVE_SUBSCRIPTIONS",
        "OPEN_CHECKOUT_RECONCILIATION","LIVE_PORTAL_CONFIGURATION","WEBHOOK_REQUIRED_EVENTS","EFFECTIVE_CHECKOUT_CATALOG"}
    evidence={}
    for line in output.splitlines():
        key,sep,val=line.partition("=")
        if sep and key in allowed:
            evidence[key]=json.loads(val)
            emit(key,evidence[key])
    need(set(evidence)==allowed,"INCOMPLETE_LIVE_EVIDENCE")
    (root/"read-only-payment-evidence.json").write_text(json.dumps(evidence,indent=2))
    im,hashes=build_and_test(d,current,source,root,test)
    need(ins(pricing)["Id"]==current["Id"],"LIVE_PRICING_IDENTITY_CHANGED")
    for n,cid in j["data_ids"].items():need(ins(n)["Id"]==cid,"DATA_IDENTITY_CHANGED")
    receipt={"image":im,"source_blobs":hashes,"parent_image":current["Image"],"parent_pricing_id":current["Id"],
        "db_ids":j["data_ids"],"read_only_payment_evidence":evidence,"offline_boundary_tests":"PASS",
        "activation_allowed":False}
    (root/"stripe-candidate-receipt.json").write_text(json.dumps(receipt,indent=2))
    emit("STRIPE_CANDIDATE_RECEIPT",str(root/"stripe-candidate-receipt.json"))
    emit("LIVE_GATEWAY_ACTIVATION","NOT_PERFORMED")
    emit("LIVE_DATABASE_MODIFIED","NO")
    emit("LIVE_PRICING_REPLACED","NO")
    emit("STRIPE_WRITE_OR_PAYMENT","NO")
if __name__=="__main__":
    os.umask(0o077)
    try:
        if sys.argv[1:]==["--self-test"]:
            compile(PROBE,"<stripe-readonly-probe>","exec")
            need("BEGIN READ ONLY" in SQL and "ROLLBACK" in SQL,"SQL_READONLY")
            need(set(BASE)=={"api/routes/payments.py","api/routes/payment_webhooks.py","services/gateways/stripe_gateway.py","services/payments/wallet_fulfillment_service.py"},"BASELINE")
            emit("QUALIFICATION_SELF_TEST")
        elif len(sys.argv)==3 and sys.argv[1]=="--dev":dev(Path(sys.argv[2]))
        else:main(Path(sys.argv[1]))
    except Exception as e:
        # Do not print arbitrary exception bodies; possible secret-bearing settings.
        emit("QUALIFICATION_BLOCKED",str(e) if isinstance(e,RuntimeError) else type(e).__name__)
        sys.exit(1)
