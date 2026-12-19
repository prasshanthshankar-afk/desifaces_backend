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
CANDIDATE_DIR = Path.home() / "desifaces-stripe-qualification-86vyy0_d"
QUALIFIED_IMAGE = "sha256:3249d1b44255be1855c7bc8d29e23d999c14b1083a88913b70db4a637d6d2359"
QUALIFIED_SOURCE_BLOBS = {
    "api/routes/payment_webhooks.py":"996deb4af69bc33c8b98dc0cea76a2eb55de5281",
    "api/routes/payments.py":"18932ebc44f9da7a346e54819a47f881c184770b",
    "services/gateways/stripe_gateway.py":"ac8975d5367b95e23bdba8cfdc6b8fcaf54cb250",
}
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
    # Preserve the existing payload and idempotency key so a retry cannot
    # duplicate a portal from a partially successful earlier request.
    return {"features":features,"default_return_url":RETURN_URL,
        "metadata":{"desifaces_release":MARKER,"purpose":purpose}}

def portal_flags(obj, purpose):
    return {"purpose":purpose, **{k:obj.get(k) if type(obj.get(k)) is bool else None
            for k in ("livemode","active","is_default")}}

def price_pairs(rows):
    must(isinstance(rows,list),"PORTAL_PRICE_SET_NOT_RETURNED")
    seen_products=set()
    pairs=set()
    for row in rows:
        must(isinstance(row,dict),"PORTAL_PRICE_SET_SHAPE")
        product=row.get("product")
        prices=row.get("prices")
        must(isinstance(product,str) and re.fullmatch(r"prod_[A-Za-z0-9]+",product) and
             product not in seen_products and isinstance(prices,list) and prices,
             "PORTAL_PRICE_SET_SHAPE")
        seen_products.add(product)
        for price in prices:
            must(isinstance(price,str) and re.fullmatch(r"price_[A-Za-z0-9]+",price) and
                 (product,price) not in pairs,"PORTAL_PRICE_SET_SHAPE")
            pairs.add((product,price))
    return pairs

def verify_price_set(actual,target):
    rows=actual.get("products")
    expected=price_pairs(target["products"])
    if not isinstance(rows,list):
        emit("PORTAL_PRICE_SET_EVIDENCE",{
            "returned": "absent" if "products" not in actual else
                        "null" if rows is None else type(rows).__name__,
            "expected_pairs":len(expected)})
        raise RuntimeError("PORTAL_PRICE_SET_NOT_RETURNED")
    got=price_pairs(rows)
    evidence={"expected_pairs":len(expected),"returned_pairs":len(got),
              "missing_pairs":sorted(expected-got),"extra_pairs":sorted(got-expected)}
    emit("PORTAL_PRICE_SET_EVIDENCE",evidence)
    must(got==expected,"PORTAL_PRICE_SET_MISMATCH")

def verify_config(obj, wanted):
    purpose=wanted["metadata"]["purpose"]
    must(obj.get("object")=="billing_portal.configuration","PORTAL_OBJECT_TYPE_MISMATCH")
    must(obj.get("livemode") is True,"PORTAL_NOT_LIVE:"+purpose)
    must(obj.get("active") is True,"PORTAL_NOT_ACTIVE:"+purpose)
    must(type(obj.get("is_default")) is bool,"PORTAL_DEFAULT_FLAG_MISSING:"+purpose)
    # A first management configuration can be the account default. It is
    # safe only when all features below match (particularly subscription_update
    # disabled). The focused upgrade config must NEVER be the default.
    must(purpose=="management" or obj["is_default"] is False,
         "UPGRADE_PORTAL_MUST_NOT_BE_DEFAULT")
    meta=obj.get("metadata") or {}
    must(meta.get("desifaces_release")==MARKER and
         meta.get("purpose")==purpose,"PORTAL_AUTHORITY_MISMATCH")
    must((obj.get("login_page") or {}).get("enabled") is False,
         "PORTAL_PUBLIC_LOGIN_MUST_BE_DISABLED:"+purpose)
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
            verify_price_set(actual,target)
            scheduling=actual.get("schedule_at_period_end") or {}
            must(not scheduling.get("conditions"),"PORTAL_UPGRADE_MUST_BE_IMMEDIATE")
    must(re.fullmatch(r"bpc_[A-Za-z0-9]+",str(obj.get("id",""))) is not None,"PORTAL_ID_INVALID")
    return obj["id"]

def provider(credentials, apply, snapshot, require_prepared=False):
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
    def retrieve_config(cid,purpose):
        path="/v1/billing_portal/configurations/"+cid
        obj=call(path)
        # Some response properties may be omitted until requested explicitly.
        # This is a GET-only fallback; never infer the price set from our POST.
        if purpose=="acknowledged_plan_change":
            update=(obj.get("features") or {}).get("subscription_update") or {}
            rows=update.get("products")
            if rows is None or rows==[]:
                emit("PORTAL_PRICE_SET_STANDARD_RESPONSE",
                     "absent" if "products" not in update else "null" if rows is None else "empty")
                try:
                    expanded=call(path,params={"expand[]":"features.subscription_update.products"})
                except StripeRequestError as exc:
                    # A rejected expansion is not proof of config drift.
                    if not str(exc).startswith("STRIPE_HTTP_400:"):raise
                    emit("PORTAL_PRICE_SET_EXPANSION","UNSUPPORTED_HTTP_400")
                else:
                    must(expanded.get("id")==cid,"PORTAL_EXPANDED_ID_MISMATCH")
                    obj=expanded
                    emit("PORTAL_PRICE_SET_EXPANSION","RETRIEVED")
        must(obj.get("id")==cid,"PORTAL_RETRIEVAL_ID_MISMATCH")
        return obj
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
        # Reuse an already-created tagged configuration, even after a prior
        # verifier failure. Never create a replacement for a disabled config,
        # and never mutate/delete existing configurations.
        found=[x for x in configs if
               (x.get("metadata") or {}).get("desifaces_release")==MARKER and
               (x.get("metadata") or {}).get("purpose")==purpose]
        must(len(found)<=1,"PORTAL_CONFIG_DUPLICATES_REVIEW:"+purpose)
        if found:
            obj=retrieve_config(found[0]["id"],purpose)
            emit("PORTAL_CONFIG_REUSED",purpose)
        elif apply:
            if purpose=="acknowledged_plan_change":
                must("management" in ids,"MANAGEMENT_PORTAL_MUST_BE_VERIFIED_FIRST")
                # A verified management configuration must exist before the
                # upgrade-only configuration is created.
            key=MARKER+":"+purpose+":"+hashlib.sha256(json.dumps(wanted,sort_keys=True).encode()).hexdigest()
            obj=call("/v1/billing_portal/configurations",mutation=wanted,key=key)
            obj=retrieve_config(obj["id"],purpose)
            emit("PORTAL_CONFIG_CREATED",purpose)
        else:
            emit("PORTAL_CONFIG_NOT_PRESENT",purpose)
            continue
        emit("PORTAL_CONFIG_FLAGS",portal_flags(obj,purpose))
        ids[purpose]=verify_config(obj,wanted)
        emit("PORTAL_CONFIG_VERIFIED",purpose)
    if apply or require_prepared:must(len(ids)==2 and len(set(ids.values()))==2,"PORTAL_CONFIG_INCOMPLETE")
    return {"configurations":ids,"webhook_endpoint_id":endpoint[0]["id"],"missing_webhook_events":missing,
            "paid_downgrade_requires_manual_review":True,"provider_config_prepared":len(ids)==2}

def self_test():
    products=[{"product":"prod_fixture","prices":["price_fixture"]}]
    f=config_payload("management",products)
    assert not f["features"]["subscription_update"]["enabled"]
    g=config_payload("acknowledged_plan_change",products)
    assert g["features"]["subscription_update"]["proration_behavior"]=="always_invoice"
    assert flatten(g)["features[subscription_update][products][0][prices][0]"]=="price_fixture"
    def rejects(obj,p,reason):
        try:verify_config(obj,p)
        except RuntimeError as exc:assert str(exc).startswith(reason),str(exc)
        else:raise AssertionError("unexpected portal accepted:"+reason)
    for i,p in enumerate((f,g)):
        obj={**p,"object":"billing_portal.configuration","id":"bpc_fixture"+str(i),
             "livemode":True,"active":True,"is_default":False,"login_page":{"enabled":False}}
        assert verify_config(obj,p)==obj["id"]
        rejects({**obj,"livemode":False},p,"PORTAL_NOT_LIVE")
        rejects({**obj,"active":False},p,"PORTAL_NOT_ACTIVE")
        rejects({**obj,"is_default":None},p,"PORTAL_DEFAULT_FLAG_MISSING")
        rejects({**obj,"login_page":{"enabled":True}},p,"PORTAL_PUBLIC_LOGIN_MUST_BE_DISABLED")
        if i==0:
            assert verify_config({**obj,"is_default":True},p)==obj["id"]
            rejects({**obj,"is_default":True,"features":{**p["features"],"subscription_update":{"enabled":True}}},
                    p,"PORTAL_FEATURE_MISMATCH:subscription_update")
        else:
            rejects({**obj,"is_default":True},p,"UPGRADE_PORTAL_MUST_NOT_BE_DEFAULT")
            rejects({**obj,"features":{**p["features"],"subscription_update":{
                **p["features"]["subscription_update"],"proration_behavior":"none"}}},
                p,"PORTAL_PRORATION_POLICY_MISMATCH")
    self_test_provider_flow()
    emit("PORTAL_CONFIG_SELF_TEST")

def self_test_provider_flow():
    # Exercise the same provider orchestration against an entirely local
    # mocked Stripe API. A prior first/default management portal is reused,
    # exactly one non-default upgrade portal is created, and reruns write nothing.
    import contextlib
    import io
    import urllib.parse
    from decimal import Decimal
    from unittest.mock import patch
    prices={}
    products=[]
    snapshot={"plan_prices":[]}
    for i,((code,currency),(amount,pid,interval)) in enumerate(EXPECTED_PRICES.items()):
        product="prod_fixture"+str(i)
        prices[pid]={"id":pid,"livemode":True,"active":True,"unit_amount":amount,
                     "currency":currency.lower(),"type":"recurring","product":product,
                     "recurring":{"interval":interval,"interval_count":1}}
        products.append({"product":product,"prices":[pid]})
        snapshot["plan_prices"].append({"code":code,"currency":currency,
             "amount":str(Decimal(amount)/100),"price_id":pid})
    def fixture(purpose,default,active=True):
        return {**config_payload(purpose,products),"object":"billing_portal.configuration",
                "id":"bpc_fixture"+("Management" if purpose=="management" else "Upgrade"),
                "livemode":True,"active":active,"is_default":default,"login_page":{"enabled":False}}
    management=fixture("management",True)
    upgrade=fixture("acknowledged_plan_change",False)
    configs=[management]
    posts=[]
    expanded_gets=[]
    endpoint={"id":"we_fixture","url":"https://api.desifaces.ai/pricing/api/payments/webhooks/stripe",
              "livemode":True,"status":"enabled","api_version":API_VERSION,
              "enabled_events":sorted(REQUIRED_EVENTS)}
    def fake_urlopen(request,timeout):
        parsed=urllib.parse.urlsplit(request.full_url)
        assert parsed.scheme=="https" and parsed.netloc=="api.stripe.com"
        path=parsed.path
        if request.data is not None:
            assert path=="/v1/billing_portal/configurations"
            body=urllib.parse.parse_qs(request.data.decode())
            assert body["metadata[purpose]"]==["acknowledged_plan_change"]
            assert body["features[subscription_update][enabled]"]==["true"]
            assert body["features[subscription_update][proration_behavior]"]==["always_invoice"]
            assert "Idempotency-key" in request.headers
            posts.append(path)
            configs.append(upgrade)
            data=upgrade
        elif path=="/v1/account":
            data={"id":ACCOUNT,"charges_enabled":True,"payouts_enabled":True}
        elif path.startswith("/v1/prices/"):
            data=prices[path.rsplit("/",1)[1]]
        elif path=="/v1/webhook_endpoints":
            data={"data":[endpoint],"has_more":False}
        elif path=="/v1/billing_portal/configurations":
            data={"data":configs,"has_more":False}
        elif path.startswith("/v1/billing_portal/configurations/"):
            cid=path.rsplit("/",1)[1]
            data=next(x for x in configs if x["id"]==cid)
            if cid==upgrade["id"]:
                # Simulate omitted products in an ordinary GET.
                if urllib.parse.parse_qs(parsed.query).get("expand[]")==["features.subscription_update.products"]:
                    expanded_gets.append(cid)
                else:
                    data=json.loads(json.dumps(data))
                    data["features"]["subscription_update"].pop("products",None)
        else:raise AssertionError("unexpected provider path")
        return io.BytesIO(json.dumps(data).encode())
    with patch("urllib.request.urlopen",side_effect=fake_urlopen),contextlib.redirect_stdout(io.StringIO()):
        result=provider({"STRIPE_SECRET_KEY":"local_fixture_only"},True,snapshot)
        assert result["provider_config_prepared"] and len(posts)==1
        assert result["configurations"]["management"]==management["id"]
        assert result["configurations"]["acknowledged_plan_change"]==upgrade["id"]
        assert provider({"STRIPE_SECRET_KEY":"local_fixture_only"},True,snapshot)==result
        assert len(posts)==1 and len(expanded_gets)==2
        assert provider({"STRIPE_SECRET_KEY":"local_fixture_only"},False,snapshot,True)==result
        assert len(posts)==1 and len(expanded_gets)==3
        # Wrong price under a real product is not accepted, and read-only
        # verification cannot repair/create a portal.
        original=upgrade["features"]["subscription_update"]["products"]
        upgrade["features"]["subscription_update"]["products"]=[{"product":"prod_wrong","prices":["price_wrong"]}]
        try:provider({"STRIPE_SECRET_KEY":"local_fixture_only"},False,snapshot,True)
        except RuntimeError as exc:assert str(exc)=="PORTAL_PRICE_SET_MISMATCH"
        else:raise AssertionError("wrong allowlist accepted")
        upgrade["features"]["subscription_update"]["products"]=original
        configs.remove(upgrade)
        try:provider({"STRIPE_SECRET_KEY":"local_fixture_only"},False,snapshot,True)
        except RuntimeError as exc:assert str(exc)=="PORTAL_CONFIG_INCOMPLETE"
        else:raise AssertionError("missing upgrade portal accepted")
        configs.append(upgrade)
        assert len(posts)==1
        management["active"]=False
        try:provider({"STRIPE_SECRET_KEY":"local_fixture_only"},True,snapshot)
        except RuntimeError as exc:assert str(exc)=="PORTAL_NOT_ACTIVE:management"
        else:raise AssertionError("inactive management config was accepted")
        assert len(posts)==1
        management["active"]=True
        upgrade["is_default"]=True
        try:provider({"STRIPE_SECRET_KEY":"local_fixture_only"},True,snapshot)
        except RuntimeError as exc:assert str(exc)=="UPGRADE_PORTAL_MUST_NOT_BE_DEFAULT"
        else:raise AssertionError("default upgrade config was accepted")
        assert len(posts)==1
    emit("PORTAL_PROVIDER_RESUME_AND_IDEMPOTENCY_TEST")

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

def main(apply,require_prepared=False):
    os.umask(0o077)
    must(socket.gethostname().split(".")[0]=="desifaces-clean-os-20261110","WRONG_PRODUCTION_HOST")
    q=runpy.run_path(str(Path(__file__).with_name("qualify-production-stripe.py")))
    a=runpy.run_path(str(Path(__file__).with_name("audit-production-stripe.py")))
    receipt=json.loads((CANDIDATE_DIR/"stripe-candidate-receipt.json").read_text())
    must(receipt["image"]==QUALIFIED_IMAGE and receipt["source_blobs"]==QUALIFIED_SOURCE_BLOBS and
         receipt["offline_boundary_tests"]=="PASS" and receipt["activation_allowed"] is False,
         "QUALIFIED_CANDIDATE_RECEIPT_MISMATCH")
    img=json.loads(q["command"](*a["DOCKER"],"image","inspect",QUALIFIED_IMAGE))[0]
    must(img["Id"]==QUALIFIED_IMAGE,"QUALIFIED_IMAGE_IDENTITY_DRIFT")
    emit("QUALIFIED_PRODUCTION_IMAGE_REUSED",QUALIFIED_IMAGE)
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
    result=provider(env,apply,{"plan_prices":snapshot["plan_prices"]},require_prepared)
    dest=Path(tempfile.mkdtemp(prefix="desifaces-stripe-provider-config-",dir=Path.home()))
    result["qualified_image"]=QUALIFIED_IMAGE
    result["qualified_source_blobs"]=QUALIFIED_SOURCE_BLOBS
    result["qualification_receipt"]=str(CANDIDATE_DIR/"stripe-candidate-receipt.json")
    (dest/"provider-config-receipt.json").write_text(json.dumps(result,indent=2))
    emit("PROVIDER_CONFIG_RECEIPT",str(dest/"provider-config-receipt.json"))
    emit("EXISTING_PORTAL_VERIFICATION","PASS" if result["provider_config_prepared"] else "INCOMPLETE")
    if not apply:emit("STRIPE_PROVIDER_WRITES","NO")
    emit("LIVE_GATEWAY_ACTIVATION","NOT_PERFORMED")
    emit("LIVE_DATABASE_MODIFIED","NO")
    emit("LIVE_PRICING_REPLACED","NO")
    emit("CUSTOMERS_SUBSCRIPTIONS_CHECKOUTS_OR_PAYMENTS_CREATED","NO")

if __name__=="__main__":
    p=argparse.ArgumentParser()
    p.add_argument("--self-test",action="store_true")
    p.add_argument("--dev-sandbox-readiness",action="store_true")
    modes=p.add_mutually_exclusive_group()
    modes.add_argument("--prepare-approved-portal-configs",action="store_true")
    modes.add_argument("--verify-existing-portal-configs",action="store_true")
    args=p.parse_args()
    if args.self_test:self_test()
    elif args.dev_sandbox_readiness:dev_sandbox_readiness()
    else:
        try:main(args.prepare_approved_portal_configs,args.verify_existing_portal_configs)
        except Exception as exc:
            # RuntimeError messages are controlled; never print remote bodies or secrets.
            message=str(exc)
            # The HTTP wrapper emits only an allowlisted resource name/status.
            safe_http=re.fullmatch(r"STRIPE_HTTP_[0-9]{3}:[A-Za-z0-9_]+",message)
            emit("PROVIDER_CONFIG_FAILED",message if type(exc) is RuntimeError or safe_http else type(exc).__name__)
            raise SystemExit(1)
