#!/usr/bin/env python3
"""Prepare explicit live Stripe portal configurations only.

Requires the exact existing production pricing identity and secure credential
candidate. Does not create customers, sessions, subscriptions or payments, does
not alter database records, webhook endpoints, or the running pricing service.
"""
import argparse
import hashlib
import json
import os
import re
import runpy
import socket
import tempfile
from collections import defaultdict
from pathlib import Path

ACCOUNT = "acct_1TIIxvPA22bn06oY"
API_VERSION = "2025-03-31.basil"
RETURN_URL = "https://web.desifaces.ai/app/billing"
MARKER = "desifaces-web-billing-v1"
CANDIDATE_DIR = Path.home() / "desifaces-stripe-qualification-sgshtfn_"
EXPECTED_PRICES = {
    ("business_monthly_v1","INR"):(990000,"price_1UFIZVPA22bn06oYgpgLBzj7","month"),
    ("business_monthly_v1","USD"):(9999,"price_1UFIZVPA22bn06oYD4huKUam","month"),
    ("business_yearly_v1","INR"):(8390000,"price_1UFIZWPA22bn06oYUqdp0UQ8","year"),
    ("business_yearly_v1","USD"):(98999,"price_1UFIZWPA22bn06oYkIF8XHnf","year"),
    ("pro_monthly_v1","INR"):(299900,"price_1UFIZTPA22bn06oYHbJwX9wS","month"),
    ("pro_monthly_v1","USD"):(2899,"price_1UFIZSPA22bn06oYoBHGn0N5","month"),
    ("pro_yearly_v1","INR"):(2990000,"price_1UFIZUPA22bn06oYe0qd8Iw4","year"),
    ("pro_yearly_v1","USD"):(28999,"price_1UFIZUPA22bn06oYkTlNWpBz","year"),
}
REQUIRED_EVENTS = {
    "checkout.session.completed","checkout.session.async_payment_succeeded",
    "checkout.session.async_payment_failed","checkout.session.expired",
    "customer.subscription.created","customer.subscription.updated",
    "customer.subscription.deleted","invoice.paid","invoice.payment_failed",
    "payment_intent.payment_failed",
}
RISK_EVENTS = {"charge.refunded","charge.dispute.created","radar.early_fraud_warning.created"}

def must(ok, reason):
    if not ok: raise RuntimeError(reason)

def emit(k, v="PASS"):
    print(k+"="+(v if isinstance(v,str) else json.dumps(v,sort_keys=True)),flush=True)

def flatten(data, prefix=""):
    result={}
    if isinstance(data,dict):
        for key,value in data.items():
            result.update(flatten(value, prefix+"["+key+"]" if prefix else key))
    elif isinstance(data,list):
        for i,value in enumerate(data):
            result.update(flatten(value,prefix+"["+str(i)+"]"))
    elif isinstance(data,bool):
        result[prefix]="true" if data else "false"
    else:
        result[prefix]=str(data)
    return result

def config_payload(purpose, products):
    features={
        "customer_update":{"enabled":False},
        "invoice_history":{"enabled":True},
        "payment_method_update":{"enabled":True},
        "subscription_cancel":{"enabled":True,"mode":"at_period_end","proration_behavior":"none"},
        "subscription_update":{"enabled":False},
    }
    if purpose=="acknowledged_plan_change":
        features["subscription_update"]={
            "enabled":True,"default_allowed_updates":["price"],
            "products":products,"proration_behavior":"always_invoice",
        }
    else:
        must(purpose=="management","INVALID_PURPOSE")
    return {"features":features,"default_return_url":RETURN_URL,
        "metadata":{"desifaces_release":MARKER,"purpose":purpose}}

def verify_config(obj, wanted):
    must(obj.get("livemode") is True and obj.get("active") is True and not obj.get("is_default"),
         "PORTAL_MODE_OR_DEFAULT_MISMATCH")
    must(obj.get("metadata",{}).get("desifaces_release")==MARKER and
         obj.get("metadata",{}).get("purpose")==wanted["metadata"]["purpose"],"PORTAL_AUTHORITY_MISMATCH")
    must(obj.get("default_return_url")==RETURN_URL,"PORTAL_RETURN_URL_MISMATCH")
    current=obj.get("features",{})
    for key, target in wanted["features"].items():
        actual=current.get(key,{})
        must(actual.get("enabled")==target["enabled"],"PORTAL_FEATURE_MISMATCH:"+key)
        if key=="subscription_cancel":
            must(actual.get("mode")=="at_period_end" and actual.get("proration_behavior")=="none",
                 "PORTAL_CANCELLATION_POLICY_MISMATCH")
        if key=="subscription_update" and target["enabled"]:
            must(actual.get("proration_behavior")=="always_invoice" and
                 actual.get("default_allowed_updates")==["price"],"PORTAL_PRORATION_POLICY_MISMATCH")
            norm=lambda x:{p["product"]:set(p["prices"]) for p in x}
            must(norm(actual.get("products",[]))==norm(target["products"]),"PORTAL_PRICE_SET_MISMATCH")
            conditions=lambda x:{r["type"] for r in x.get("schedule_at_period_end",{}).get("conditions",[])}
            must(not conditions(actual),"PORTAL_UPGRADE_MUST_BE_IMMEDIATE")
    must(re.fullmatch(r"bpc_[A-Za-z0-9]+",str(obj.get("id",""))) is not None,"PORTAL_ID_INVALID")
    return obj["id"]

def provider(credentials, apply, snapshot):
    import urllib.parse
    import urllib.request
    import urllib.error
    from decimal import Decimal
    class StripeRequestError(RuntimeError): pass
    def call(path, params=None, mutation=None, key=None):
        must(re.fullmatch(r"/v1/[A-Za-z0-9_/]+",path) is not None,"STRIPE_PATH_INVALID")
        headers={"Authorization":"Bearer "+credentials["STRIPE_SECRET_KEY"],"Stripe-Version":API_VERSION}
        url="https://api.stripe.com"+path
        body=None
        if params:url+="?"+urllib.parse.urlencode(params)
        if mutation is not None:
            # The only permitted write is creation of an isolated portal config.
            must(apply and path=="/v1/billing_portal/configurations","UNAPPROVED_STRIPE_WRITE")
            body=urllib.parse.urlencode(flatten(mutation)).encode()
            headers["Idempotency-Key"]=key
            headers["Content-Type"]="application/x-www-form-urlencoded"
        try:
            with urllib.request.urlopen(urllib.request.Request(url,data=body,headers=headers),timeout=25) as response:
                return json.load(response)
        except urllib.error.HTTPError as exc:
            # Do not log Stripe response bodies (could contain confidential data).
            raise StripeRequestError("STRIPE_HTTP_"+str(exc.code)+":"+path.split("/")[2]) from None
    def page(path, params=None):
        params=dict(params or {},limit=100)
        rows=[]
        for _ in range(20):
            response=call(path,params=params)
            chunk=response.get("data")
            must(isinstance(chunk,list),"STRIPE_LIST_SHAPE")
            rows.extend(chunk)
            if not response.get("has_more"):return rows
            must(chunk,"STRIPE_PAGINATION_EMPTY")
            params["starting_after"]=chunk[-1]["id"]
        raise RuntimeError("STRIPE_PAGINATION_LIMIT")
    acct=call("/v1/account")
    must(acct.get("id")==ACCOUNT and acct.get("charges_enabled") is True and acct.get("payouts_enabled") is True,
         "LIVE_ACCOUNT_NOT_VERIFIED")
    emit("LIVE_ACCOUNT_IDENTITY")
    actual={(p["code"],p["currency"]):(int(Decimal(p["amount"])*100),p["price_id"]) for p in snapshot["plan_prices"]}
    must(len(snapshot["plan_prices"])==8 and actual=={k:v[:2] for k,v in EXPECTED_PRICES.items()},
         "PRODUCTION_PLAN_CATALOG_DRIFT")
    prod_prices=defaultdict(list)
    for _,(amount,price_id,interval) in EXPECTED_PRICES.items():
        remote=call("/v1/prices/"+price_id)
        ccy=next(k[1] for k,v in EXPECTED_PRICES.items() if v[1]==price_id)
        must(remote.get("id")==price_id and remote.get("livemode") is True and remote.get("active") is True and
             remote.get("unit_amount")==amount and remote.get("currency","").upper()==ccy and
             remote.get("type")=="recurring" and remote.get("recurring",{}).get("interval")==interval and
             remote.get("recurring",{}).get("interval_count")==1,"LIVE_PLAN_PRICE_DRIFT")
        product=remote.get("product")
        must(isinstance(product,str) and re.fullmatch(r"prod_[A-Za-z0-9]+",product),"LIVE_PRODUCT_ID_INVALID")
        prod_prices[product].append(price_id)
    products=[{"product":p,"prices":sorted(ids)} for p,ids in sorted(prod_prices.items())]
    must(1<=len(products)<=10,"PORTAL_PRODUCT_LIMIT")
    emit("LIVE_PORTAL_CATALOG",{"plans":8,"products":len(products)})
    # Verify webhook endpoint but DO NOT modify it while the old handler is running.
    endpoint=[x for x in page("/v1/webhook_endpoints") if
        x.get("url")=="https://api.desifaces.ai/pricing/api/payments/webhooks/stripe" and
        x.get("livemode") is True and x.get("status")=="enabled"]
    must(len(endpoint)==1 and endpoint[0].get("api_version")==API_VERSION,"WEBHOOK_IDENTITY_DRIFT")
    events=set(endpoint[0].get("enabled_events",[]))
    missing=sorted(REQUIRED_EVENTS-events) if "*" not in events else []
    emit("WEBHOOK_REQUIRED_EVENTS_MISSING",missing)
    emit("WEBHOOK_RISK_EVENTS_MISSING",sorted(RISK_EVENTS-events) if "*" not in events else [])
    configs=page("/v1/billing_portal/configurations")
    ids={}
    for purpose in ("management","acknowledged_plan_change"):
        wanted=config_payload(purpose,products)
        found=[x for x in configs if x.get("active") and
               x.get("metadata",{}).get("desifaces_release")==MARKER and
               x.get("metadata",{}).get("purpose")==purpose]
        must(len(found)<=1,"PORTAL_CONFIG_DUPLICATES_REVIEW")
        if found:
            obj=call("/v1/billing_portal/configurations/"+found[0]["id"])
        elif apply:
            key=MARKER+":"+purpose+":"+hashlib.sha256(json.dumps(wanted,sort_keys=True).encode()).hexdigest()
            obj=call("/v1/billing_portal/configurations",mutation=wanted,key=key)
            obj=call("/v1/billing_portal/configurations/"+obj["id"])
        else:
            emit("PORTAL_CONFIG_NOT_PRESENT",purpose)
            continue
        ids[purpose]=verify_config(obj,wanted)
        emit("PORTAL_CONFIG_VERIFIED",purpose)
    if apply:must(len(ids)==2 and len(set(ids.values()))==2,"PORTAL_CONFIG_INCOMPLETE")
    return {"configurations":ids,"webhook_endpoint_id":endpoint[0]["id"],"missing_webhook_events":missing,
            "paid_downgrade_requires_manual_review":True,"provider_config_prepared":len(ids)==2}

def self_test():
    products=[{"product":"prod_fixture","prices":["price_fixture"]}]
    f=config_payload("management",products)
    assert not f["features"]["subscription_update"]["enabled"]
    g=config_payload("acknowledged_plan_change",products)
    assert g["features"]["subscription_update"]["proration_behavior"]=="always_invoice"
    assert flatten(g)["features[subscription_update][products][0][prices][0]"]=="price_fixture"
    for i,p in enumerate((f,g)):
        obj={**p,"id":"bpc_fixture"+str(i),"livemode":True,"active":True,"is_default":False}
        assert verify_config(obj,p)==obj["id"]
        try:verify_config({**obj,"livemode":False},p)
        except RuntimeError:pass
        else:raise AssertionError("allowed test portal")
        try:verify_config({**obj,"is_default":True},p)
        except RuntimeError:pass
        else:raise AssertionError("allowed default portal")
    emit("PORTAL_CONFIG_SELF_TEST")

def dev_sandbox_readiness():
    import subprocess
    must(socket.gethostname().split(".")[0]=="desifaces-dev","WRONG_DEV_HOST")
    probe='''from app.config import settings
import json
def mode(s):
    if not s:return "missing"
    if s.startswith(("sk_test_","rk_test_","pk_test_")):return "test"
    if s.startswith(("sk_live_","rk_live_","pk_live_")):return "live"
    return "unrecognized"
print(json.dumps({"secret_mode":mode(settings.STRIPE_SECRET_KEY),
  "publishable_mode":mode(settings.STRIPE_PUBLISHABLE_KEY),
  "webhook_secret_present":bool(settings.STRIPE_WEBHOOK_SECRET),
  "gateway_enabled":bool(settings.DF_PAYMENT_GATEWAY_ENABLED)}))
'''
    p=subprocess.run(["docker","exec","df-svc-pricing","python","-c",probe],
                     capture_output=True,text=True,timeout=30)
    must(p.returncode==0,"DEV_SANDBOX_CONFIG_PROBE_FAILED")
    status=json.loads(p.stdout.strip().splitlines()[-1])
    must(set(status)=={"secret_mode","publishable_mode","webhook_secret_present","gateway_enabled"},
         "DEV_SANDBOX_PROBE_SHAPE")
    emit("DEV_STRIPE_SANDBOX_CONFIGURATION",status)
    emit("DEV_STRIPE_SANDBOX_END_TO_END","NOT_CERTIFIED")
    emit("DEV_LIVE_PRICING_MODIFIED","NO")

def main(apply):
    os.umask(0o077)
    must(socket.gethostname().split(".")[0]=="desifaces-clean-os-20261110","WRONG_PRODUCTION_HOST")
    q=runpy.run_path(str(Path(__file__).with_name("qualify-production-stripe.py")))
    a=runpy.run_path(str(Path(__file__).with_name("audit-production-stripe.py")))
    receipt=json.loads((CANDIDATE_DIR/"stripe-candidate-receipt.json").read_text())
    current=a["inspect"](a["PRICING"])
    must(current["Id"]==receipt["parent_pricing_id"] and current["Image"]==receipt["parent_image"] and
         current["State"]["Running"],"CURRENT_PRICING_IDENTITY_DRIFT")
    for name,cid in receipt["db_ids"].items():
        must(a["inspect"](name)["Id"]==cid,"PRODUCTION_DATA_IDENTITY_DRIFT")
    env=q["load_secure"]()
    raw=q["command"](*a["DOCKER"],"exec","-i",a["DB"],"sh","-ec",
            'psql -X -qAt -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$POSTGRES_DB"',data=q["SQL"].encode())
    snapshot=json.loads(raw)
    # Run on the verified production host; credentials are read from the existing mode-0600 file.
    # Only the catalog portion is passed to the provider code.
    result=provider(env,apply,{"plan_prices":snapshot["plan_prices"]})
    dest=Path(tempfile.mkdtemp(prefix="desifaces-stripe-provider-config-",dir=Path.home()))
    (dest/"provider-config-receipt.json").write_text(json.dumps(result,indent=2))
    emit("PROVIDER_CONFIG_RECEIPT",str(dest/"provider-config-receipt.json"))
    emit("LIVE_GATEWAY_ACTIVATION","NOT_PERFORMED")
    emit("LIVE_DATABASE_MODIFIED","NO")
    emit("LIVE_PRICING_REPLACED","NO")
    emit("CUSTOMERS_SUBSCRIPTIONS_CHECKOUTS_OR_PAYMENTS_CREATED","NO")

if __name__=="__main__":
    p=argparse.ArgumentParser()
    p.add_argument("--self-test",action="store_true")
    p.add_argument("--dev-sandbox-readiness",action="store_true")
    p.add_argument("--prepare-approved-portal-configs",action="store_true")
    args=p.parse_args()
    if args.self_test:self_test()
    elif args.dev_sandbox_readiness:dev_sandbox_readiness()
    else:
        try:main(args.prepare_approved_portal_configs)
        except Exception as exc:
            # RuntimeError messages are controlled; never print remote bodies or secrets.
            emit("PROVIDER_CONFIG_FAILED",str(exc) if type(exc) is RuntimeError else type(exc).__name__)
            raise SystemExit(1)
