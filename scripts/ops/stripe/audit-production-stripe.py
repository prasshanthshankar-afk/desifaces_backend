#!/usr/bin/env python3
"""Read-only Stripe launch evidence for the active desifaces production set."""
import hashlib
import json
import re
import socket
import subprocess
import sys
from pathlib import Path

JOURNAL = Path("/home/azureuser/desifaces-production-activation-y998arw3/journal.json")
DB = "df-pg-recovery-stage"
PRICING = "df-svc-pricing"
DOCKER = ["sudo", "-n", "docker"]


def run(args, stdin=None, timeout=90):
    p = subprocess.run(args, input=stdin, text=True, capture_output=True, timeout=timeout)
    if p.returncode:
        raise RuntimeError("COMMAND_FAILED:" + args[0] + ":" + str(p.returncode))
    return p.stdout


def inspect(name):
    return json.loads(run(DOCKER + ["inspect", name]))[0]


SQL = """
BEGIN READ ONLY;
SELECT json_build_object(
 'plans', (SELECT coalesce(json_agg(q),'[]'::json) FROM (
   SELECT plan_code AS code, upper(currency) AS currency, country_code,
     interval_code AS interval, price_money::text AS amount,
     coalesce(nullif(trim(stripe_price_id),''), metadata_json->>'stripe_price_id') AS price_id
   FROM public.pricing_plan_prices
   WHERE is_active AND is_public AND self_serve AND NOT contact_sales AND price_money>0
   ORDER BY plan_code,currency,country_code,interval_code
 ) q),
 'packs', (SELECT coalesce(json_agg(q),'[]'::json) FROM (
   SELECT code, upper(currency) AS currency, country_code, credits,
     price_money::text AS amount, metadata_json->>'stripe_price_id' AS price_id
   FROM public.pricing_credit_packs WHERE is_active
   ORDER BY code,currency,country_code
 ) q),
 'subscription_counts', (SELECT coalesce(json_agg(q),'[]'::json) FROM (
   SELECT gateway_provider,subscription_state,entitlement_state,count(*) AS count
   FROM public.payment_plan_subscriptions GROUP BY 1,2,3 ORDER BY 1,2,3
 ) q),
 'stripe_customers', (SELECT coalesce(json_agg(DISTINCT gateway_customer_id),'[]'::json)
   FROM public.payment_gateway_customers
   WHERE gateway_provider='stripe' AND is_default AND gateway_customer_id IS NOT NULL),
 'stripe_subscriptions', (SELECT coalesce(json_agg(DISTINCT gateway_subscription_id),'[]'::json)
   FROM public.payment_plan_subscriptions WHERE gateway_provider='stripe'
     AND subscription_state IN ('trialing','active','past_due','unpaid','paused')
     AND gateway_subscription_id IS NOT NULL),
 'open_stripe_checkouts', (SELECT count(*) FROM public.payment_gateway_checkout_sessions
   WHERE gateway_provider='stripe' AND status IN ('created','open')),
 'financial_counts', json_build_object(
   'accounts',(SELECT count(*) FROM public.pricing_credit_accounts),
   'ledger',(SELECT count(*) FROM public.pricing_credit_ledger_events),
   'lots',(SELECT count(*) FROM public.pricing_credit_lots),
   'entitlements',(SELECT count(*) FROM public.billing_entitlements),
   'subscriptions',(SELECT count(*) FROM public.payment_plan_subscriptions),
   'wallet_orders',(SELECT count(*) FROM public.payment_wallet_orders))
);
ROLLBACK;
"""

# This program runs INSIDE the existing pricing container, reading effective settings.
# Only GET calls to api.stripe.com are made; credentials remain in that process.
PROBE = r'''
import hashlib
import importlib.util
import json
import re
import urllib.error
import urllib.parse
import urllib.request
from decimal import Decimal
from pathlib import Path
from app.config import settings

def emit(key, val):
    print(key+"="+json.dumps(val,sort_keys=True), flush=True)

def mode(key):
    if key.startswith(("sk_live_","rk_live_","pk_live_")): return "live"
    if key.startswith(("sk_test_","rk_test_","pk_test_")): return "test"
    return "missing" if not key else "unrecognized"

secret = str(settings.STRIPE_SECRET_KEY or "").strip()
pub = str(settings.STRIPE_PUBLISHABLE_KEY or "").strip()
wh = str(settings.STRIPE_WEBHOOK_SECRET or "").strip()
envmode = mode(secret)
emit("EFFECTIVE_PAYMENT_CONFIG", {
    "enabled": bool(settings.DF_PAYMENT_GATEWAY_ENABLED),
    "provider": settings.DF_PAYMENT_GATEWAY_PROVIDER,
    "secret_mode": envmode, "publishable_mode": mode(pub),
    "webhook_secret_present": wh.startswith("whsec_"),
    "api_version": settings.STRIPE_API_VERSION,
    "portal_enabled": bool(settings.STRIPE_BILLING_PORTAL_ENABLED),
    "apple_enabled": bool(getattr(settings,"DF_APPLE_IAP_ENABLE",False)),
    "google_enabled": bool(getattr(settings,"DF_GOOGLE_PLAY_IAP_ENABLE",False)),
    "success_url_production_https": urllib.parse.urlsplit(settings.DF_PAYMENT_SUCCESS_URL_BASE or "").hostname == "web.desifaces.ai" and str(settings.DF_PAYMENT_SUCCESS_URL_BASE).startswith("https://"),
    "cancel_url_production_https": urllib.parse.urlsplit(settings.DF_PAYMENT_CANCEL_URL_BASE or "").hostname == "web.desifaces.ai" and str(settings.DF_PAYMENT_CANCEL_URL_BASE).startswith("https://"),
})
for module in ("app.api.routes.payments","app.api.routes.payment_webhooks","app.services.gateways.stripe_gateway","app.services.payments.wallet_fulfillment_service"):
    path = importlib.util.find_spec(module).origin
    data = Path(path).read_bytes()
    blob = hashlib.sha1(b"blob "+str(len(data)).encode()+b"\0"+data).hexdigest()
    emit("RUNTIME_GIT_BLOB",{"module":module,"sha":blob})

def get(path, params=None):
    assert path.startswith("/v1/")
    if envmode not in ("live","test"):
        return None, "NO_VALID_KEY"
    url="https://api.stripe.com"+path
    if params: url+="?"+urllib.parse.urlencode(params,doseq=True)
    req=urllib.request.Request(url,headers={"Authorization":"Bearer "+secret,"Stripe-Version":settings.STRIPE_API_VERSION},method="GET")
    try:
        with urllib.request.urlopen(req,timeout=20) as resp:
            return json.load(resp),"OK"
    except urllib.error.HTTPError as exc:
        return None, "HTTP_"+str(exc.code)
    except Exception as exc:
        return None, type(exc).__name__

account, status = get("/v1/account")
emit("STRIPE_ACCOUNT",{"status":status,
    "id":account.get("id") if account else None,
    "charges_enabled":account.get("charges_enabled") if account else None,
    "details_submitted":account.get("details_submitted") if account else None,
    "payouts_enabled":account.get("payouts_enabled") if account else None})

known_test={
  "price_1TkRbe2eFT0FzYomY4KOdpD5","price_1TkRbf2eFT0FzYomjNvaJ1EN",
  "price_1TkRbf2eFT0FzYomAwQiIHsw","price_1TkRbg2eFT0FzYomCTsQc7h6",
  "price_1TdwQk2eFT0FzYomldUauNXe","price_1TdwQk2eFT0FzYomerXDZZ8X",
  "price_1TdwQk2eFT0FzYomVSzcDNP2"}
for kind,rows in (("plan",snapshot["plans"]),("pack",snapshot["packs"])):
    for row in rows:
        pid=str(row.get("price_id") or "").strip()
        amount=Decimal(row["amount"])*100
        interval={"monthly":"month","yearly":"year"}.get(row.get("interval"))
        price,status=get("/v1/prices/"+pid,{"expand[]":"product"}) if re.fullmatch(r"price_[A-Za-z0-9]+",pid) else (None,"MISSING_OR_INVALID_ID")
        recurring=(price or {}).get("recurring") or {}
        product=(price or {}).get("product") or {}
        emit("CATALOG_PRICE",{"kind":kind,"code":row["code"],"country":row.get("country_code"),
          "currency":row["currency"],"amount_minor":str(amount),"credits":row.get("credits"),
          "price_id":pid if re.fullmatch(r"price_[A-Za-z0-9]+",pid) else None,
          "known_test_seed":pid in known_test,"stripe_status":status,
          "stripe_live":(price or {}).get("livemode"),
          "match_live":bool(price and price.get("active") and price.get("livemode") is True
            and price.get("unit_amount")==amount and price.get("currency","").upper()==row["currency"]
            and recurring.get("interval")==interval and (not interval or recurring.get("interval_count")==1)
            and isinstance(product,dict) and product.get("active") is True)})

# Verify existing references without printing customer or subscription IDs.
for key, prefix, endpoint in (("stripe_customers","cus_","customers"),("stripe_subscriptions","sub_","subscriptions")):
    counts={}
    for oid in snapshot[key]:
        if not isinstance(oid,str) or not re.fullmatch(prefix+r"[A-Za-z0-9]+",oid):
            status="INVALID_REFERENCE"
        else:
            obj,status=get("/v1/"+endpoint+"/"+oid)
            if obj and obj.get("livemode") is not True: status="NOT_LIVE"
            if obj and obj.get("deleted"): status="DELETED"
        counts[status]=counts.get(status,0)+1
    emit("EXISTING_"+key.upper(),counts)

events={"checkout.session.completed","checkout.session.async_payment_succeeded",
    "checkout.session.async_payment_failed","checkout.session.expired",
    "customer.subscription.created","customer.subscription.updated","customer.subscription.deleted",
    "invoice.paid","invoice.payment_failed","payment_intent.payment_failed",
    "charge.refunded","charge.dispute.created","radar.early_fraud_warning.created"}
matches=[]; after=None; visited=0
while True:
    params={"limit":100}
    if after: params["starting_after"]=after
    page,status=get("/v1/webhook_endpoints",params)
    if not page: break
    rows=page.get("data") or []
    for e in rows:
        url=urllib.parse.urlsplit(e.get("url") or "")
        if url.scheme=="https" and url.hostname in ("api.desifaces.ai","web.desifaces.ai") and url.path.endswith("/api/payments/webhooks/stripe"):
            subscribed=set(e.get("enabled_events") or [])
            matches.append({"host":url.hostname,"path":url.path,"enabled":e.get("status")=="enabled",
                "livemode":e.get("livemode"),"api_version":e.get("api_version"),
                "missing_events":sorted(events-subscribed) if "*" not in subscribed else []})
    visited+=1
    if not page.get("has_more") or not rows or visited>=20: break
    after=rows[-1]["id"]
emit("PRODUCTION_STRIPE_WEBHOOK_ENDPOINTS",{"request_status":status,"matches":matches})
emit("WEBHOOK_SIGNING_SECRET_MATCH","REQUIRES_SANDBOX_AND_SIGNED_DELIVERY_TEST")
'''


def main():
    if socket.gethostname().split(".")[0] != "desifaces-clean-os-20261110":
        raise RuntimeError("WRONG_HOST")
    journal = json.loads(JOURNAL.read_text())
    assert journal["phase"] == "ACTIVE", "ACTIVATION_NOT_ACTIVE"
    current = inspect(PRICING)
    assert current["Id"] == journal["new"][PRICING]["id"], "PRICING_ID_DRIFT"
    assert current["State"]["Running"], "PRICING_NOT_RUNNING"
    for name, expected in journal["data_ids"].items():
        assert inspect(name)["Id"] == expected, "DATA_ID_DRIFT:" + name
    assert DB in journal["data_ids"], "DB_AUTHORITY_DRIFT"
    print("PRODUCTION_ACTIVATION_AND_DATA_IDENTITIES=PASS", flush=True)
    result = run(DOCKER + ["exec","-i",DB,"sh","-ec",
        'psql -X -qAt -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$POSTGRES_DB"'], SQL)
    snapshot = json.loads(result.strip())
    for key in ("subscription_counts","open_stripe_checkouts","financial_counts"):
        print(key.upper()+"="+json.dumps(snapshot[key]),flush=True)
    assert len(snapshot["stripe_customers"])+len(snapshot["stripe_subscriptions"])<1000, "REFERENCE_COUNT_REVIEW"
    assert snapshot["plans"] and snapshot["packs"], "EMPTY_CATALOG"
    code="snapshot = json.loads("+repr(json.dumps(snapshot))+")\n"
    output=run(DOCKER+["exec","-i",PRICING,"python","-"],"import json\n"+code+PROBE,timeout=900)
    print(output,end="",flush=True)
    print("STRIPE_READONLY_AUDIT=COMPLETE")
    print("GATEWAY_ENABLEMENT=NOT_PERFORMED")
    print("PRODUCTION_DATABASE_MODIFIED=NO")
    print("PRODUCTION_CONTAINERS_REPLACED=NO")
    print("PAYMENT_CREATED=NO")


if __name__ == "__main__":
    if sys.argv[1:] == ["--self-test"]:
        compile(PROBE,"<runtime-probe>","exec")
        assert "BEGIN READ ONLY;" in SQL and "ROLLBACK;" in SQL
        assert 'method="GET"' in PROBE
        print("AUDIT_SELF_TEST=PASS")
    else:
        try:
            main()
        except Exception as exc:
            print("AUDIT_FAILED="+type(exc).__name__, file=sys.stderr)
            if isinstance(exc, (RuntimeError,AssertionError)):
                print(str(exc),file=sys.stderr)
            sys.exit(1)
