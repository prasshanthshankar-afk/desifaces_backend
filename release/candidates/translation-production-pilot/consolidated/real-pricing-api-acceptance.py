#!/usr/bin/env python3
"""Run inside a disposable candidate pricing API container, never on live DB."""
import asyncio
import json
import os
import re
import urllib.error
import urllib.request
from decimal import Decimal
from urllib.parse import urlsplit
from uuid import uuid4
import asyncpg

ACCOUNT="user_apple_iap_test1@desifaces.ai"
def say(x):print(x,flush=True)
def obj(value):
    if isinstance(value,str):value=json.loads(value)
    return value if isinstance(value,dict) else {}
def safe_meta(params):
    allowed={}
    for k,v in params.items():
        if not re.fullmatch(r"(?:variant_count|variants|count|quantity|duration(?:_seconds|_sec|_s)?|seconds|characters|char_count|text_length|width|height|fps|resolution|quality|mode|model|provider|tier|aspect_ratio|is_[a-z_]+|[a-z_]+_count|[a-z_]+_seconds)",k):continue
        if isinstance(v,bool) or isinstance(v,(float,int)) and 0<=v<=1000000:allowed[k]=v
        elif isinstance(v,str) and re.fullmatch(r"[A-Za-z0-9_.:/-]{1,64}",v):allowed[k]=v
    return allowed

async def main():
    if not __debug__ or os.getenv("DF_OFFLINE_PRICING_ACCEPTANCE")!="1":raise RuntimeError("OFFLINE_ACCEPTANCE_REQUIRED")
    dsn=os.environ["DATABASE_URL"]
    assert urlsplit(dsn).hostname=="desifaces-db"
    assert os.environ.get("DF_PAYMENT_GATEWAY_ENABLED")=="false"
    assert os.environ.get("DF_GOOGLE_PLAY_IAP_ENABLE")=="false"
    secret=os.environ["DF_PRICING_INTERNAL_BEARER"]
    assert secret==os.environ["SVC_TO_SVC_BEARER"]
    port=int(os.environ.get("PORT","8009"))
    c=await asyncpg.connect(dsn,command_timeout=15)
    try:
        row=await c.fetchrow("SELECT id,country_code FROM core.users WHERE lower(email)=lower($1)",ACCOUNT)
        if not row:raise RuntimeError("CONTROLLED_TEST_ACCOUNT_NOT_FOUND_IN_RESTORE")
        u=str(row["id"]);country=row["country_code"] or "US"
        prefix="offline-cert-"+uuid4().hex
        # Select only this account's committed, previously charged reservation
        # shape. Reuse safe scalar metering fields, never prompts, media, tokens,
        # original job references, or another account's identifiers.
        rows=await c.fetch("""SELECT service_name,service_action,sku_code,quote_json,
                           country_code,currency,reserved_credits
                           FROM public.pricing_credit_reservations
                           WHERE user_id=$1 AND status='committed' AND reserved_credits>0
                           AND settlement_mode='prepaid' AND service_name IN
                           ('svc-face','svc-audio','svc-fusion','svc-fusion-extension','svc-commerce','svc-music','svc-marketing')
                           AND service_action IS NOT NULL AND sku_code IS NOT NULL
                           ORDER BY reserved_credits ASC LIMIT 12""",row["id"])
        if not rows:raise RuntimeError("NO_HISTORICAL_BILLABLE_TEST_ACCOUNT_RESERVATION")
        def call(path,service,body=None,expect=None,auth=True):
            h={"Authorization":"Bearer "+secret,"X-User-Id":u,"X-Service-Name":service,"X-Country-Code":country}
            if not auth:h["Authorization"]="Bearer invalid-isolated"
            if body is not None:h["Content-Type"]="application/json"
            req=urllib.request.Request("http://127.0.0.1:"+str(port)+path,data=json.dumps(body).encode() if body is not None else None,headers=h)
            try:
                with urllib.request.urlopen(req,timeout=20) as r:
                    if expect is not None:raise RuntimeError("INVALID_REQUEST_NOT_REJECTED")
                    return json.load(r)
            except urllib.error.HTTPError as e:
                if expect is not None and e.code in expect:return {"status_code":e.code}
                # Return only status/known error identifier, never response data
                # that could contain copied customer data.
                raw=e.read(20000)
                detail=""
                try:
                    v=json.loads(raw).get("detail")
                    if isinstance(v,str) and re.fullmatch(r"[A-Za-z0-9_:. -]{1,120}",v):detail=v
                except Exception:pass
                raise RuntimeError("HTTP_"+str(e.code)+":"+detail)
        endpoint="/api/pricing/reservations/"
        selected=None
        for i,r in enumerate(rows):
            service=r["service_name"]
            if not re.fullmatch(r"[a-z0-9-]{3,64}",service) or not re.fullmatch(r"[A-Za-z0-9_.:-]{1,100}",r["sku_code"]) or not re.fullmatch(r"[A-Za-z0-9_.:-]{1,100}",r["service_action"]):continue
            p=obj(obj(r["quote_json"]).get("params"))
            units=str(p.get("requested_units") or p.get("units") or "1")
            if not re.fullmatch(r"[0-9]+(?:\.[0-9]+)?",units) or not 0<Decimal(units)<=1000000:continue
            meta=safe_meta(p);meta.update(channel="service",country_code=r["country_code"] or country,currency=r["currency"] or "USD",omit_studio_job_id=True)
            ref=str(uuid4())
            base={"user_id":u,"service_name":service,"service_action":r["service_action"],"sku_code":r["sku_code"],"units":units,
                  "external_ref_type":"release_certification","external_ref_id":ref,"meta":meta}
            preview_body={**base,"idempotency_key":prefix+"-preview-"+str(i)}
            try:pr=call(endpoint+"preview",service,preview_body)
            except RuntimeError as exc:
                say("PRICEBOOK_PREVIEW_CANDIDATE_REJECTED="+str(exc).split(":")[0]);continue
            try:cost=int(Decimal(str(pr["before_credits"]))-Decimal(str(pr["after_estimated_credits"])))
            except Exception:continue
            if pr.get("status")=="quoted" and pr.get("settlement_mode")=="prepaid" and 0<cost<=int(Decimal(str(pr["before_credits"]))):
                selected=(service,base,pr,cost);break
        if selected is None:raise RuntimeError("NO_ACTIVE_AFFORDABLE_BILLABLE_QUOTE")
        service,base,preview,cost=selected
        def bal():return call("/api/credits/balance",service)
        def tuplebal(b):return tuple(int(b[k]) for k in ("balance_credits","reserved_credits","available_credits"))
        before=tuplebal(bal())
        say("REAL_PRICEBOOK_PREVIEW=PASS")
        say("CONTROLLED_ACCOUNT_BALANCE_API=PASS")
        # Internal financial API must reject incorrect service bearer and user mismatch.
        call(endpoint+"preview",service,{**base,"idempotency_key":prefix+"-invalid"},expect={401},auth=False)
        call(endpoint+"preview",service,{**base,"user_id":str(uuid4()),"idempotency_key":prefix+"-mismatch"},expect={403})
        say("INTERNAL_PRICING_AUTHORIZATION=PASS")
        def reserve(base,pr,key):
            body={**base,"idempotency_key":key,"quote_id":pr.get("quote_id"),"preview_fingerprint":pr.get("preview_fingerprint")}
            return call(endpoint+"reserve",service,body)
        res=reserve(base,preview,prefix+"-reserve")
        rid=res["reservation_id"]
        assert res["status"]=="reserved" and rid
        replay=reserve(base,preview,prefix+"-reserve")
        assert replay["reservation_id"]==rid
        held=tuplebal(bal())
        assert held==(before[0],before[1]+cost,before[2]-cost)
        say("REAL_CREDIT_RESERVE_AND_IDEMPOTENCY=PASS")
        commit={"user_id":u,"reservation_id":rid,"actual_units":base["units"],"external_ref_type":base["external_ref_type"],
                "external_ref_id":base["external_ref_id"],"idempotency_key":prefix+"-commit","meta":{"omit_studio_job_id":True}}
        one=call(endpoint+"commit",service,commit);two=call(endpoint+"commit",service,commit)
        assert one["status"]==two["status"]=="committed"
        after=tuplebal(bal())
        assert after==(before[0]-cost,before[1],before[2]-cost)
        ledger=await c.fetchrow("""SELECT count(*) FILTER (WHERE credits_delta<0) AS debits,
                              COALESCE(sum(credits_delta) FILTER (WHERE credits_delta<0),0) AS spent
                              FROM public.pricing_credit_ledger_events
                              WHERE user_id=$1 AND reservation_id=$2::uuid""",row["id"],rid)
        assert int(ledger["debits"])==1 and int(ledger["spent"])==-cost
        say("REAL_CREDIT_COMMIT_EXACTLY_ONCE=PASS")
        say("CREDIT_DEDUCTION_AND_LEDGER_PARITY=PASS")
        if after[2]<cost:raise RuntimeError("TEST_ACCOUNT_INSUFFICIENT_FOR_FAILURE_RELEASE_CASE")
        second={**base,"external_ref_id":str(uuid4())}
        p2=call(endpoint+"preview",service,{**second,"idempotency_key":prefix+"-preview-release"})
        r2=reserve(second,p2,prefix+"-reserve-release");rid2=r2["reservation_id"]
        assert rid2!=rid and r2["status"]=="reserved"
        assert tuplebal(bal())==(after[0],after[1]+cost,after[2]-cost)
        release={"user_id":u,"reservation_id":rid2,"reason":"offline_certification_failure",
            "external_ref_type":second["external_ref_type"],"external_ref_id":second["external_ref_id"],"idempotency_key":prefix+"-release"}
        assert call(endpoint+"release",service,release)["status"]=="released"
        assert call(endpoint+"release",service,release)["status"]=="released"
        assert tuplebal(bal())==after
        call(endpoint+"commit",service,{**commit,"reservation_id":rid2,"external_ref_id":second["external_ref_id"],"idempotency_key":prefix+"-commit-released"},expect={400,409})
        say("FAILED_GENERATION_RELEASE_AND_REJECT_COMMIT=PASS")
        say("REAL_PRICEBOOK_RESERVATION_LEDGER_API_ACCEPTANCE=PASS")
    finally:await c.close()

if __name__=="__main__":asyncio.run(main())
