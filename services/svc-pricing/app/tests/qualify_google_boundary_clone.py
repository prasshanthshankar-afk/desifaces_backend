"""Actual pricing handlers and SQL with simulated provider responses, clone only.
No Google calls, no charge, no live database. Real store receipt certification is separate.
"""
import asyncio
import os
from datetime import datetime,timedelta,timezone
from urllib.parse import urlparse
from uuid import uuid4
from unittest.mock import AsyncMock,patch
import asyncpg
from fastapi import HTTPException
from app.db import _init_codecs
from app.services.entitlements.free_signup_bootstrap_service import bootstrap_free_user_pricing
from app.services import google_play_iap_service as svc

def need(x,label):
    if not x: raise RuntimeError(label)
dsn=os.environ["DATABASE_URL"]
u=urlparse(dsn)
need(u.hostname and u.hostname.startswith("df-free-cert-db-") and u.path=="/free_cert","CLONE_DSN_GUARD")
SKU="ai.desifaces.credits.5000"
SUB="ai.desifaces.pro.monthly"
async def user(c):
    uid=uuid4()
    await c.execute("""
      insert into core.users(id,email,password_hash,full_name,tier,is_active,is_email_verified)
      values($1,$2,'disabled-login','Disposable Google test','free',true,true)
    """,uid,f"df-google-cert-{uid}@example.invalid")
    await bootstrap_free_user_pricing(c,user_id=uid,source="svc_core_login",credits=100)
    return uid
async def counts(c,uid,order):
    return await c.fetchrow("""
      select
      (select count(*) from public.payment_wallet_orders where user_id=$1 and id=$2) orders,
      (select count(*) from public.pricing_credit_lots where user_id=$1 and source_type='topup' and source_ref=$2::text) lots,
      (select coalesce(sum(granted_amount),0) from public.pricing_credit_lots where user_id=$1 and source_type='topup' and source_ref=$2::text) granted,
      (select count(*) from public.pricing_credit_ledger_events where user_id=$1 and idempotency_key='wallet_topup_grant:'||$2::text) ledger,
      (select coalesce(sum(credits_delta),0) from public.pricing_credit_ledger_events where user_id=$1 and idempotency_key='wallet_topup_grant:'||$2::text) delta
    """,uid,order)
async def reject(c,call,code):
    try:
        async with c.transaction(): await call()
    except HTTPException as e:
        need(e.status_code==code,"UNEXPECTED_REJECTION_STATUS")
    else: raise RuntimeError("EXPECTED_REJECTION_MISSING")
async def main():
    c=await asyncpg.connect(dsn); await _init_codecs(c)
    try:
        uid=await user(c); other=await user(c)
        now=datetime.now(timezone.utc)
        product=dict(purchaseType=0,purchaseState=0,quantity=1,productId=SKU,regionCode="US",
                     orderId="GPA.0000-0000-0000-00000",purchaseTimeMillis=str(int(now.timestamp()*1000)),
                     acknowledgementState=0,consumptionState=0,obfuscatedExternalAccountId=str(uid))
        inp=svc.GoogleCreditsConfirmIn(product_id=SKU,purchase_token=f"disposable-{uuid4()}")
        async def credit(who=uid):
            return await svc.confirm_credit_purchase(c,user_id=who,auth_country_code="US",payload=inp)
        with patch.object(svc,"_google_json_request",new=AsyncMock(side_effect=AssertionError("NETWORK_FORBIDDEN"))),              patch.object(svc,"fetch_product_from_google_api",new=AsyncMock(return_value=product)):
            async with c.transaction(): first=await credit()
            async with c.transaction(): second=await credit()
            from uuid import UUID
            need(first.granted_credits==second.granted_credits==5000 and first.wallet_order_id==second.wallet_order_id,"TOPUP_REPLAY")
            row=await counts(c,uid,UUID(first.wallet_order_id))
            need(tuple(row.values())==(1,1,5000,1,5000),"EXACTLY_ONCE_TOPUP")
            await reject(c,lambda:credit(other),403)
            # Even a provider response hypothetically re-bound to another user cannot transfer ownership.
            product["obfuscatedExternalAccountId"]=str(other)
            await reject(c,lambda:credit(other),409)
            product["obfuscatedExternalAccountId"]=str(uid)
            product.pop("purchaseType")
            await reject(c,credit,422)
            need(tuple((await counts(c,uid,UUID(first.wallet_order_id))).values())==(1,1,5000,1,5000),"REJECTION_CHANGED_WALLET")
        print("GOOGLE_CLONE_TOPUP_DOUBLE_REPLAY_AND_WRONG_OWNER=PASS",flush=True)
        person=uid  # preserve the verified 5000-credit top-up through subscription transitions.
        sub=dict(testPurchase={},externalAccountIdentifiers={"obfuscatedExternalAccountId":str(person)},
                 subscriptionState="SUBSCRIPTION_STATE_ACTIVE",regionCode="US",
                 startTime=(now-timedelta(seconds=10)).isoformat(),acknowledgementState="ACKNOWLEDGEMENT_STATE_PENDING",
                 lineItems=[dict(productId=SUB,offerDetails={"basePlanId":"monthly"},
                                 expiryTime=(now+timedelta(days=30)).isoformat(),autoRenewingPlan={"autoRenewEnabled":True})])
        req=svc.GoogleSubscriptionConfirmIn(product_id=SUB,base_plan_id="monthly",purchase_token=f"disposable-{uuid4()}")
        async def confirm():
            return await svc.confirm_subscription_purchase(c,user_id=person,auth_country_code="US",payload=req)
        with patch.object(svc,"_google_json_request",new=AsyncMock(side_effect=AssertionError("NETWORK_FORBIDDEN"))),              patch.object(svc,"fetch_subscription_from_google_api",new=AsyncMock(return_value=sub)):
            async with c.transaction(): a=await confirm()
            async with c.transaction(): b=await confirm()
            need(a.plan_code==b.plan_code=="pro_monthly_v1" and b.entitlement_state=="active","PRO_SETTLEMENT")
            async def check_wallet(*,plan="pro_monthly_v1",cap=500,included=500,grants=1):
                # All rows are disposable test data. Only amounts/counts are printed.
                row=await c.fetchrow("""
                    select e.plan_code,e.included_credits_total,e.included_credits_remaining,
                           a.balance_credits,a.reserved_credits,
                           (select coalesce(sum(remaining_amount),0) from public.pricing_credit_lots
                            where user_id=$1 and bucket_type='included' and status='active'
                              and (expires_at is null or expires_at>now())) included,
                           (select coalesce(sum(remaining_amount),0) from public.pricing_credit_lots
                            where user_id=$1 and bucket_type='purchased' and status='active'
                              and (expires_at is null or expires_at>now())) purchased,
                           (select count(*) from public.pricing_credit_lots where user_id=$1
                              and bucket_type='included' and status='active' and (expires_at is null or expires_at>now())
                              and billing_account_id is distinct from a.billing_account_id) unlinked,
                           (select count(*) from public.pricing_credit_ledger_events
                            where user_id=$1 and event_type='plan_credit_trueup_grant'
                              and metadata_json->>'source'='google_play') paid_plan_grants
                    from public.billing_entitlements e
                    join public.pricing_credit_accounts a on a.user_id=e.user_id
                    where e.user_id=$1
                """,person)
                print("GOOGLE_CLONE_ACCOUNTING", {k:str(v) for k,v in dict(row).items()},flush=True)
                need(tuple(row.values())==(plan,cap,included,5000+included,0,included,5000,0,grants),
                     "SUBSCRIPTION_CANONICAL_REPLAY")
                # Existing top-up must remain exactly once.
                need(tuple((await counts(c,uid,UUID(first.wallet_order_id))).values())==(1,1,5000,1,5000),
                     "SUBSCRIPTION_TOUCHED_PURCHASED_CREDITS")

            await check_wallet()
            print("GOOGLE_SUBSCRIPTION_INITIAL_AND_DOUBLE_REPLAY=PASS",flush=True)
            # Simulate already-spent included credits in the disposable DB.
            await c.execute("""update public.pricing_credit_lots set remaining_amount=400
                            where user_id=$1 and bucket_type='included' and status='active'""",person)
            await c.execute("update public.pricing_credit_accounts set balance_credits=5400 where user_id=$1",person)
            await c.execute("update public.billing_entitlements set included_credits_remaining=400 where user_id=$1",person)
            async with c.transaction(): await confirm()
            await check_wallet(included=400)
            print("GOOGLE_SAME_PERIOD_REPLAY_DOES_NOT_RESTORE_SPENT_CREDITS=PASS",flush=True)
            # Reproduce an old service-level month-keyed lot with the same
            # authenticated token and exact provider period. Adopt without regranting.
            await c.execute("""update public.pricing_credit_lots
                set metadata_json=jsonb_set(metadata_json,'{cycle_key}',to_jsonb('legacy-month'::text))
                where user_id=$1 and bucket_type='included' and status='active'""",person)
            async with c.transaction(): await confirm()
            await check_wallet(included=400)
            print("GOOGLE_LEGACY_CURRENT_PERIOD_ADOPTION_PRESERVES_SPEND=PASS",flush=True)
            sub["subscriptionState"]="SUBSCRIPTION_STATE_CANCELED"
            async with c.transaction(): cancel=await confirm()
            need(cancel.entitlement_state=="active","CANCEL_BEFORE_EXPIRY")
            await check_wallet(included=400)
            old_expiry=sub["lineItems"][0]["expiryTime"]
            # Renew with the same token and original start, but a later expiry.
            sub["subscriptionState"]="SUBSCRIPTION_STATE_ACTIVE"
            sub["lineItems"][0]["expiryTime"]=(now+timedelta(days=60)).isoformat()
            async with c.transaction(): await confirm()
            async with c.transaction(): await confirm()
            await check_wallet(grants=2)
            print("GOOGLE_ADVANCED_EXPIRY_RENEWAL_EXACTLY_ONCE=PASS",flush=True)
            sub["lineItems"][0]["expiryTime"]=old_expiry
            await reject(c,confirm,409)
            await check_wallet(grants=2)
            print("GOOGLE_STALE_PERIOD_REJECTED_WITHOUT_CREDIT_CHANGE=PASS",flush=True)
            sub["lineItems"][0]["expiryTime"]=(now+timedelta(days=60)).isoformat()
            sub.pop("testPurchase")
            await reject(c,confirm,422)
            await check_wallet(grants=2)
        print("GOOGLE_CLONE_SUBSCRIPTION_REPLAY_CANCEL_AND_LIVE_REJECTION=PASS",flush=True)
        print("GOOGLE_SIMULATED_PROVIDER_REAL_DB_QUALIFICATION=PASS",flush=True)
    finally: await c.close()
if __name__=="__main__":
    try: asyncio.run(main())
    except Exception as exc:
        print("GOOGLE_CLONE_QUALIFICATION_BLOCKED="+(str(exc) if type(exc) is RuntimeError and str(exc).replace("_","").isalnum() else type(exc).__name__))
        raise SystemExit(1)
