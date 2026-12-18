#!/usr/bin/env python3
"""New current-contract quote and wallet settlement in a disposable DB only.
The driver supplies the genuine Face resolver result from the exact candidate.
No historical reservation parameters, provider calls, or account mutations.
"""
import asyncio
import json
import os
import re
import sys
import urllib.error
import urllib.request
from decimal import Decimal
from urllib.parse import urlsplit
from uuid import uuid4
import asyncpg

ACCOUNT="user_apple_iap_test1@desifaces.ai"
ENDPOINT="/api/pricing/reservations/"
SCENARIOS=(("US","web"),("US","mobile"),("IN","web"),("IN","mobile"))

def say(message):print(message,flush=True)
def integer(value):
    n=Decimal(str(value))
    if not n.is_finite() or n!=n.to_integral_value():raise ValueError("NONINTEGER_CREDIT_VALUE")
    return int(n)

def case_from_contract(resolved, country, channel):
    assert (country,channel) in SCENARIOS
    assert resolved["service_action"]=="face.creator.generate.t2i"
    assert re.fullmatch(r"[A-Za-z0-9_.:-]{1,100}",resolved["sku_code"])
    assert resolved["estimated_units"]=="1"
    assert resolved["unit_type"]=="image"
    assert resolved["meta"]["requested_variants"]==1
    assert resolved["meta"]["mode"]=="t2i" and resolved["meta"]["has_reference_image"] is False
    # Metadata is from the frozen, actual resolver. Only the explicitly authored
    # one-image scenario and channel are introduced; no copied historical values.
    meta=dict(resolved["meta"])
    meta.update(channel=channel,aspect_ratio="1:1",omit_studio_job_id=True)
    return {"service_name":"svc-face","service_action":resolved["service_action"],
            "sku_code":resolved["sku_code"],"units":"1","external_ref_type":"release_certification",
            "external_ref_id":str(uuid4()),"meta":meta}

async def main():
    if not __debug__ or os.getenv("DF_OFFLINE_PRICING_ACCEPTANCE")!="1":raise RuntimeError("OFFLINE_ACCEPTANCE_REQUIRED")
    assert len(sys.argv)==2
    resolved=json.loads(sys.argv[1])
    dsn=os.environ["DATABASE_URL"]
    assert urlsplit(dsn).hostname=="desifaces-db"
    assert os.environ.get("DF_PAYMENT_GATEWAY_ENABLED")=="false"
    assert os.environ.get("DF_GOOGLE_PLAY_IAP_ENABLE")=="false"
    secret=os.environ["DF_PRICING_INTERNAL_BEARER"]
    assert secret==os.environ["SVC_TO_SVC_BEARER"]
    port=int(os.environ.get("PORT","8009"))
    opener=urllib.request.build_opener(urllib.request.ProxyHandler({}))
    c=await asyncpg.connect(dsn,command_timeout=15)
    try:
        row=await c.fetchrow("SELECT id,country_code FROM core.users WHERE lower(email)=lower($1)",ACCOUNT)
        if not row:raise RuntimeError("CONTROLLED_TEST_ACCOUNT_NOT_FOUND_IN_RESTORE")
        u=str(row["id"])
        profile_country=str(row["country_code"] or "").strip().upper()
        prefix="offline-cert-"+uuid4().hex

        def call(path,country,body=None,expect=None,auth=True):
            # Match the current shared client contract. Pricing country is
            # explicitly synthetic for this isolated scenario, not a profile
            # country change or an assertion about a customer's real location.
            headers={"Authorization":"Bearer "+(secret if auth else "invalid-isolated"),
                "X-User-Id":u,"X-Service-Name":"svc-face","X-Pricing-Country-Code":country}
            if body is not None:headers["Content-Type"]="application/json"
            req=urllib.request.Request("http://127.0.0.1:"+str(port)+path,
                data=json.dumps(body).encode() if body is not None else None,headers=headers)
            try:
                with opener.open(req,timeout=20) as response:
                    if expect is not None:raise RuntimeError("INVALID_REQUEST_NOT_REJECTED")
                    return json.load(response)
            except urllib.error.HTTPError as exc:
                if expect is not None and exc.code in expect:return {"status_code":exc.code}
                detail=""
                try:
                    v=json.loads(exc.read(20000)).get("detail")
                    if isinstance(v,str) and re.fullmatch(r"(?:PRICING_[A-Z0-9_]+(?::[A-Za-z0-9_.-]{1,80})?|ENTITLEMENT_[A-Z0-9_]+|FREE_USER_BOOTSTRAP_UNAVAILABLE|user_mismatch|unauthorized|service_not_allowed|missing_x_user_id|invalid_x_user_id)",v):detail=v
                except Exception:pass
                raise RuntimeError("HTTP_"+str(exc.code)+":"+detail) from None

        sku=resolved["sku_code"]
        definitions=await c.fetch("""SELECT vl.qty_mode,vl.qty_param,vl.sku_code,s.status
            FROM public.pricing_variant_lines vl JOIN public.pricing_skus s ON s.code=vl.sku_code
            WHERE vl.variant_code=$1 ORDER BY vl.sku_code""",sku)
        assert await c.fetchval("SELECT is_active FROM public.pricing_variants WHERE code=$1",sku) is True
        if not definitions or not all(x["status"]=="active" for x in definitions):raise RuntimeError("FACE_VARIANT_LINES_NOT_ACTIVE")
        actual_keys=set(case_from_contract(resolved,"US","web")["meta"])|{"requested_units","variant_count","units","service_name","service_action","external_ref_type","external_ref_id","caller_service_name"}
        missing=sorted({str(x["qty_param"]) for x in definitions if str(x["qty_mode"]).lower()=="param" and str(x["qty_param"]) not in actual_keys})
        if missing:
            say("CURRENT_CATALOG_UNRESOLVED_METER_KEYS="+json.dumps(missing))
            raise RuntimeError("CURRENT_FACE_CONTRACT_METER_MISMATCH")
        say("CURRENT_FACE_CATALOG_CONTRACT=PASS")
        say("CURRENT_FACE_SKU="+sku)

        def quote(case,country,key):
            p=call(ENDPOINT+"preview",country,{**case,"idempotency_key":key})
            if p.get("status")!="quoted":
                say("CURRENT_QUOTE_BLOCKED="+str(p.get("status") or "missing"))
                raise RuntimeError("CURRENT_QUOTE_NOT_BILLABLE")
            expected="INR" if country=="IN" else "USD"
            breakdown=p["quote_breakdown"]
            assert p["currency"]==expected and breakdown["currency"]==expected
            assert breakdown["country_code"]==country and breakdown["channel"]==case["meta"]["channel"]
            assert p.get("quote_id") and p.get("preview_fingerprint")
            cost=integer(breakdown["total_credits"])
            before=integer(p["before_credits"]);after=integer(p["after_estimated_credits"])
            assert cost>0 and after==max(0,before-cost)
            assert str(p.get("settlement_mode"))=="prepaid"
            return p,cost,before

        cases={}
        errors=[]
        for country,channel in SCENARIOS:
            label=country+"_"+channel.upper()
            case={**case_from_contract(resolved,country,channel),"user_id":u}
            try:
                p,cost,available=quote(case,country,prefix+"-preview-"+label)
                cases[(country,channel)]=(case,p,cost,available)
                say("CURRENT_PRICING_QUOTE_"+label+"=PASS")
            except Exception as exc:
                desc=str(exc) if isinstance(exc,RuntimeError) else type(exc).__name__
                say("CURRENT_PRICING_QUOTE_"+label+"=FAIL:"+desc)
                errors.append(label)
        if errors:
            books=await c.fetch("""SELECT currency,channel,coalesce(country_code,'') as country_code,
                coalesce(tier_code,'') as tier_code,count(*) AS configured,
                count(*) FILTER (WHERE is_active AND effective_from<=now()
                AND (effective_to IS NULL OR effective_to>now())) AS effective
                FROM public.pricing_pricebooks GROUP BY 1,2,3,4 ORDER BY 1,2,3,4""")
            # Per-row catalog diagnostics; no user identifiers or credentials.
            for book in books:say("CURRENT_PRICEBOOK_INVENTORY="+json.dumps(dict(book)))
            raise RuntimeError("CURRENT_PRICING_MATRIX_FAILED:"+",".join(errors))

        # One full paid API lifecycle for the controlled account. Choose the
        # explicitly defined US or India web scenario from the canonical
        # profile when known; otherwise use the authored US test scenario.
        country="IN" if profile_country=="IN" else "US"
        base,preview,cost,available=cases[(country,"web")]
        if available<cost:raise RuntimeError("CONTROLLED_ACCOUNT_INSUFFICIENT_CREDITS")
        def bal():
            b=call("/api/credits/balance",country)
            return tuple(integer(b[k]) for k in ("balance_credits","reserved_credits","available_credits"))
        before=bal()
        assert before[2]==available
        say("REAL_PRICEBOOK_PREVIEW=PASS")
        say("CONTROLLED_ACCOUNT_BALANCE_API=PASS")
        call(ENDPOINT+"preview",country,{**base,"idempotency_key":prefix+"-invalid"},expect={401},auth=False)
        call(ENDPOINT+"preview",country,{**base,"user_id":str(uuid4()),"idempotency_key":prefix+"-mismatch"},expect={403})
        say("INTERNAL_PRICING_AUTHORIZATION=PASS")

        def reserve(case,pr,key):
            return call(ENDPOINT+"reserve",country,{**case,"idempotency_key":key,
                "quote_id":pr["quote_id"],"preview_fingerprint":pr["preview_fingerprint"]})
        def settlement(case,rid,key):
            return {"user_id":u,"reservation_id":rid,"actual_units":case["units"],
                "external_ref_type":case["external_ref_type"],"external_ref_id":case["external_ref_id"],
                "idempotency_key":key,"meta":case["meta"]}
        async def ledger(rid):
            rec=await c.fetchrow("""SELECT count(*) FILTER (WHERE credits_delta<0) AS debits,
                COALESCE(sum(credits_delta) FILTER (WHERE credits_delta<0),0) AS spent
                FROM public.pricing_credit_ledger_events WHERE user_id=$1 AND reservation_id=$2::uuid""",row["id"],rid)
            return int(rec["debits"]),int(rec["spent"])

        # Release first, then commit. Only one quote worth of spendable credits is needed.
        second={**base,"external_ref_id":str(uuid4())}
        p2,cost2,_=quote(second,country,prefix+"-preview-release")
        assert cost2==cost
        r2=reserve(second,p2,prefix+"-reserve-release");rid2=r2["reservation_id"]
        assert rid2 and r2["status"]=="reserved"
        assert bal()==(before[0],before[1]+cost,before[2]-cost)
        release={**settlement(second,rid2,prefix+"-release"),"reason":"offline_certification_failure"}
        release.pop("actual_units")
        assert call(ENDPOINT+"release",country,release)["status"]=="released"
        assert call(ENDPOINT+"release",country,release)["status"]=="released"
        assert bal()==before
        call(ENDPOINT+"commit",country,settlement(second,rid2,prefix+"-commit-released"),expect={400,409})
        assert bal()==before and await ledger(rid2)==(0,0)
        say("FAILED_GENERATION_RELEASE_AND_REJECT_COMMIT=PASS")

        base={**base,"external_ref_id":str(uuid4())}
        preview,cost2,_=quote(base,country,prefix+"-preview-commit")
        assert cost2==cost
        res=reserve(base,preview,prefix+"-reserve");rid=res["reservation_id"]
        assert res["status"]=="reserved" and rid and rid!=rid2
        replay=reserve(base,preview,prefix+"-reserve")
        assert replay["reservation_id"]==rid
        assert bal()==(before[0],before[1]+cost,before[2]-cost)
        say("REAL_CREDIT_RESERVE_AND_IDEMPOTENCY=PASS")
        commit=settlement(base,rid,prefix+"-commit")
        one=call(ENDPOINT+"commit",country,commit)
        two=call(ENDPOINT+"commit",country,commit)
        assert one["status"]==two["status"]=="committed"
        assert bal()==(before[0]-cost,before[1],before[2]-cost)
        assert await ledger(rid)==(1,-cost)
        assert await c.fetchval("SELECT country_code FROM core.users WHERE id=$1",row["id"])==row["country_code"]
        say("REAL_CREDIT_COMMIT_EXACTLY_ONCE=PASS")
        say("CREDIT_DEDUCTION_AND_LEDGER_PARITY=PASS")
        say("ACCOUNT_COUNTRY_UNCHANGED=PASS")
        say("REAL_PRICEBOOK_RESERVATION_LEDGER_API_ACCEPTANCE=PASS")
    finally:await c.close()

if __name__=="__main__":asyncio.run(main())
