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
def quantity(value):
    """Only replay bounded numeric quantities; never arbitrary historical metadata."""
    if isinstance(value,bool):return None
    try:
        raw=str(value)
        if not re.fullmatch(r"[0-9]+(?:\.[0-9]+)?",raw):return None
        n=Decimal(raw)
        return format(n,"f") if n.is_finite() and 0<=n<=1000000 else None
    except Exception:return None

def meter_payload(history,definitions):
    quote=obj(history["quote_json"])
    old=obj(quote.get("params"))
    # Exact configured qty_param keys, including keys omitted by the old regex.
    # Historical quote lines give a legitimate scalar fallback if the original
    # quantity parameter was not persisted, but only when unambiguous.
    keys={}
    for line in definitions:
        if str(line["qty_mode"]).lower()!="param":continue
        key=str(line["qty_param"] or "")
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,79}",key):raise RuntimeError("INVALID_CATALOG_QTY_PARAM")
        keys.setdefault(key,set()).add(str(line["sku_code"]))
    meta={}
    for key,skus in keys.items():
        value=quantity(old.get(key))
        if value is None:
            matches={quantity(x.get("qty")) for x in quote.get("lines",[]) if isinstance(x,dict) and x.get("sku_code") in skus}
            matches.discard(None)
            if len(matches)==1:value=matches.pop()
        if value is None:raise RuntimeError("HISTORICAL_METER_PARAMETER_MISSING:"+key)
        meta[key]=value
    units=next((n for v in (old.get("requested_units"),old.get("units"),old.get("variant_count"),meta.get("requested_units"),meta.get("units"),meta.get("variant_count"),quote.get("requested_units")) if (n:=quantity(v)) is not None and Decimal(n)>0),None)
    if units is None:
        if keys.keys() & {"requested_units","units","variant_count"}:raise RuntimeError("HISTORICAL_UNITS_MISSING")
        units="1" # fixed or independently metered catalog lines; not a charge override
    if "variant_count" in keys and Decimal(units)!=Decimal(meta["variant_count"]):
        raise RuntimeError("HISTORICAL_VARIANT_COUNT_CONFLICT")
    for key in ("requested_units","units"):
        if key in keys and Decimal(units)!=Decimal(meta[key]):raise RuntimeError("HISTORICAL_UNITS_CONFLICT:"+key)
    channel=str(history["channel"] or quote.get("channel") or old.get("channel") or "").strip().lower()
    if channel not in ("web","mobile","api","service"):raise RuntimeError("HISTORICAL_CHANNEL_UNRESOLVED")
    old_country=str(history["country_code"] or quote.get("country_code") or "").strip().upper()
    currency=str(history["currency"] or quote.get("currency") or "").strip().upper()
    if not re.fullmatch(r"[A-Z]{2}",old_country) or currency not in ("USD","INR"):raise RuntimeError("HISTORICAL_BILLING_GEOGRAPHY_UNRESOLVED")
    meta.update(channel=channel,country_code=old_country,currency=currency,omit_studio_job_id=True)
    return units,meta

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
                           channel,country_code,currency,reserved_credits
                           FROM public.pricing_credit_reservations
                           WHERE user_id=$1 AND status='committed' AND reserved_credits>0
                           AND settlement_mode='prepaid' AND service_name IN
                           ('svc-face','svc-audio','svc-fusion','svc-fusion-extension','svc-commerce','svc-music','svc-marketing')
                           AND service_action IS NOT NULL AND sku_code IS NOT NULL
                           ORDER BY reserved_credits ASC LIMIT 100""",row["id"])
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
                    if isinstance(v,str) and re.fullmatch(r"(?:PRICING_[A-Z0-9_]+(?::[A-Za-z0-9_.-]{1,80})?|ENTITLEMENT_[A-Z0-9_]+|FREE_USER_BOOTSTRAP_UNAVAILABLE|user_mismatch|unauthorized|service_not_allowed|missing_x_user_id|invalid_x_user_id)",v):detail=v
                except Exception:pass
                raise RuntimeError("HTTP_"+str(e.code)+":"+detail)
        endpoint="/api/pricing/reservations/"
        selected=None
        tested=set()
        for i,r in enumerate(rows):
            service=r["service_name"]
            if not re.fullmatch(r"[a-z0-9-]{3,64}",service) or not re.fullmatch(r"[A-Za-z0-9_.:-]{1,100}",r["sku_code"]) or not re.fullmatch(r"[A-Za-z0-9_.:-]{1,100}",r["service_action"]):continue
            definition=await c.fetch("""SELECT qty_mode,qty_param,sku_code FROM public.pricing_variant_lines WHERE variant_code=$1 ORDER BY sku_code""",r["sku_code"])
            if not definition:continue
            try:units,meta=meter_payload(r,definition)
            except RuntimeError as exc:
                say("CANDIDATE_METER_REPLAY_REJECTED="+str(exc));continue
            signature=json.dumps([service,r["service_action"],r["sku_code"],units,meta],sort_keys=True)
            if signature in tested:continue
            tested.add(signature)
            ref=str(uuid4())
            base={"user_id":u,"service_name":service,"service_action":r["service_action"],"sku_code":r["sku_code"],"units":units,
                  "external_ref_type":"release_certification","external_ref_id":ref,"meta":meta}
            preview_body={**base,"idempotency_key":prefix+"-preview-"+str(i)}
            say("PRICEBOOK_REPLAY_CASE="+json.dumps({"service":service,"sku":r["sku_code"],"channel":meta["channel"],"country":meta["country_code"],"currency":meta["currency"],"meter_keys":sorted(k for k in meta if k not in ("country_code","channel","currency","omit_studio_job_id"))}))
            try:pr=call(endpoint+"preview",service,preview_body)
            except RuntimeError as exc:
                say("PRICEBOOK_PREVIEW_CANDIDATE_REJECTED="+str(exc));continue
            try:
                raw=Decimal(str(pr["quote_breakdown"]["total_credits"]))
                if not raw.is_finite() or raw!=raw.to_integral_value():raise ValueError("nonintegral credits")
                cost=int(raw)
                available=int(Decimal(str(pr["before_credits"])))
                after=int(Decimal(str(pr["after_estimated_credits"])))
            except Exception:
                say("PRICEBOOK_INVALID_PREVIEW_RESPONSE");continue
            if pr.get("status")=="quoted" and pr.get("settlement_mode")=="prepaid" and 0<cost<=available and after==available-cost and pr.get("quote_id") and pr.get("preview_fingerprint"):
                selected=(service,base,pr,cost);break
            say("PRICEBOOK_PREVIEW_NOT_AFFORDABLE_OR_BILLABLE")
        if selected is None:
            # Fingerprint the configured pricebook availability at the actual
            # rehearsal time. This distinguishes missing catalog configuration
            # from malformed requests without exposing customer data.
            books=await c.fetch("""SELECT currency,channel,count(*) AS configured,
                count(*) FILTER (WHERE is_active AND effective_from<=now()
                AND (effective_to IS NULL OR effective_to>now())) AS effective
                FROM public.pricing_pricebooks GROUP BY currency,channel ORDER BY currency,channel""")
            values=await c.fetch("""SELECT currency,count(*) AS configured,
                count(*) FILTER (WHERE effective_from<=now() AND (effective_to IS NULL OR effective_to>now())) AS effective
                FROM public.pricing_credit_value GROUP BY currency ORDER BY currency""")
            say("PRICEBOOK_EFFECTIVE_INVENTORY="+json.dumps([dict(x) for x in books]))
            say("CREDIT_VALUE_EFFECTIVE_INVENTORY="+json.dumps([dict(x) for x in values]))
            raise RuntimeError("NO_ACTIVE_AFFORDABLE_BILLABLE_QUOTE")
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
        second={**base,"external_ref_id":str(uuid4())}
        p2=call(endpoint+"preview",service,{**second,"idempotency_key":prefix+"-preview-release"})
        r2=reserve(second,p2,prefix+"-reserve-release");rid2=r2["reservation_id"]
        assert rid2 and r2["status"]=="reserved"
        assert int(Decimal(str(p2["quote_breakdown"]["total_credits"])))==cost
        assert tuplebal(bal())==(before[0],before[1]+cost,before[2]-cost)
        release={"meta":second["meta"],"user_id":u,"reservation_id":rid2,"reason":"offline_certification_failure",
            "external_ref_type":second["external_ref_type"],"external_ref_id":second["external_ref_id"],"idempotency_key":prefix+"-release"}
        assert call(endpoint+"release",service,release)["status"]=="released"
        assert call(endpoint+"release",service,release)["status"]=="released"
        assert tuplebal(bal())==before
        call(endpoint+"commit",service,{"user_id":u,"reservation_id":rid2,"actual_units":second["units"],"external_ref_type":second["external_ref_type"],"external_ref_id":second["external_ref_id"],"idempotency_key":prefix+"-commit-released","meta":second["meta"]},expect={400,409})
        assert tuplebal(bal())==before
        assert await c.fetchval("SELECT count(*) FROM public.pricing_credit_ledger_events WHERE user_id=$1 AND reservation_id=$2::uuid AND credits_delta<0",row["id"],rid2)==0
        say("FAILED_GENERATION_RELEASE_AND_REJECT_COMMIT=PASS")
        preview=call(endpoint+"preview",service,{**base,"idempotency_key":prefix+"-preview-commit"})
        assert int(Decimal(str(preview["quote_breakdown"]["total_credits"])))==cost
        res=reserve(base,preview,prefix+"-reserve")
        rid=res["reservation_id"]
        assert res["status"]=="reserved" and rid and rid!=rid2
        replay=reserve(base,preview,prefix+"-reserve")
        assert replay["reservation_id"]==rid
        held=tuplebal(bal())
        assert held==(before[0],before[1]+cost,before[2]-cost)
        say("REAL_CREDIT_RESERVE_AND_IDEMPOTENCY=PASS")
        commit={"user_id":u,"reservation_id":rid,"actual_units":base["units"],"external_ref_type":base["external_ref_type"],
                "external_ref_id":base["external_ref_id"],"idempotency_key":prefix+"-commit","meta":base["meta"]}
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
        say("REAL_PRICEBOOK_RESERVATION_LEDGER_API_ACCEPTANCE=PASS")
    finally:await c.close()

if __name__=="__main__":asyncio.run(main())
