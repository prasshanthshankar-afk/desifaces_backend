"""Backend-only integration; provider success is simulated in process in a disposable clone."""
import asyncio, os
from datetime import datetime,timedelta,timezone
from types import SimpleNamespace
from urllib.parse import urlparse
from uuid import uuid4
from unittest.mock import AsyncMock,patch
import asyncpg
from fastapi import HTTPException
from app.db import _init_codecs
from app.services.entitlements.free_signup_bootstrap_service import bootstrap_free_user_pricing
from app.services import apple_iap_service as apple, google_play_iap_service as google
from app.api.routes import payments
from app.schemas.apple_iap import AppleSubscriptionConfirmIn,AppleCreditsConfirmIn,AppleNotificationIn

class Block(Exception): pass
def need(ok,label):
    if not ok: raise Block(label)
dsn=os.environ["DATABASE_URL"]
url=urlparse(dsn)
need(url.hostname and url.hostname.startswith("df-free-cert-db-") and url.path=="/free_cert","CLONE_DSN_GUARD")
SUB="ai.desifaces.pro.monthly"
PACK="ai.desifaces.credits.5000"
BASELINE=os.getenv("DF_APPLE_CLONE_BASELINE")=="1"
def ident(): return str(uuid4().int)[:18]
def epoch(d): return int(d.timestamp()*1000)
async def new_user(c):
    uid=uuid4()
    await c.execute("""insert into core.users(id,email,password_hash,full_name,tier,is_active,is_email_verified)
      values($1,$2,'disabled-login','Disposable Apple test','free',true,true)""",uid,f"df-apple-cert-{uid}@example.invalid")
    await bootstrap_free_user_pricing(c,user_id=uid,source="svc_core_login",credits=100)
    return uid

async def check_wallet(c,uid,*,plan="pro_monthly_v1",included=500,purchased=5000,cap=500,grants=1):
    row=await c.fetchrow("""select e.plan_code,e.included_credits_total,e.included_credits_remaining,
        a.balance_credits,a.reserved_credits,
        (select coalesce(sum(remaining_amount),0) from public.pricing_credit_lots where user_id=$1
             and bucket_type='included' and status='active' and (expires_at is null or expires_at>now())) included,
        (select coalesce(sum(remaining_amount),0) from public.pricing_credit_lots where user_id=$1
             and bucket_type='purchased' and status='active' and (expires_at is null or expires_at>now())) purchased,
        (select count(*) from public.pricing_credit_lots where user_id=$1 and status='active'
             and (expires_at is null or expires_at>now()) and billing_account_id is distinct from a.billing_account_id) unlinked,
        (select count(*) from public.pricing_credit_ledger_events where user_id=$1
             and event_type='plan_credit_trueup_grant' and metadata_json->>'source' in ('apple_iap','apple_iap_notification')) paid_grants
       from public.billing_entitlements e join public.pricing_credit_accounts a on a.user_id=e.user_id where e.user_id=$1""",uid)
    print("APPLE_CLONE_ACCOUNTING", {k:str(v) for k,v in dict(row).items()},flush=True)
    need(tuple(row.values())==(plan,cap,included,included+purchased,0,included,purchased,0,grants),"APPLE_CANONICAL_SUBSCRIPTION_ACCOUNTING")

async def check_topup(c,uid,order):
    row=await c.fetchrow("""select
       (select count(*) from public.payment_wallet_orders where user_id=$1 and id=$2 and payment_state='succeeded' and fulfillment_state='granted' and credits_to_grant=5000) orders,
       (select count(*) from public.pricing_credit_lots where user_id=$1 and source_type='topup' and source_ref=$2::text) lots,
       (select coalesce(sum(granted_amount),0) from public.pricing_credit_lots where user_id=$1 and source_type='topup' and source_ref=$2::text) credits,
       (select count(*) from public.pricing_credit_ledger_events where user_id=$1 and idempotency_key='wallet_topup_grant:'||$2::text) ledger,
       (select coalesce(sum(credits_delta),0) from public.pricing_credit_ledger_events where user_id=$1 and idempotency_key='wallet_topup_grant:'||$2::text) delta""",uid,order)
    need(tuple(row.values())==(1,1,5000,1,5000),"APPLE_TOPUP_EXACTLY_ONCE")

async def reject(call,code,label):
    try: await call()
    except HTTPException as e: need(e.status_code==code,label+"_STATUS_"+str(e.status_code))
    else: raise Block(label+"_UNEXPECTEDLY_ACCEPTED")
    print(label+"=PASS",flush=True)

async def main():
    pool=await asyncpg.create_pool(dsn,min_size=1,max_size=3,init=_init_codecs)
    try:
        async with pool.acquire() as c:
            uid=await new_user(c); other=await new_user(c)
        auth=SimpleNamespace(user_id=uid,country_code="US")
        other_auth=SimpleNamespace(user_id=other,country_code="US")
        # Future periods within the same month deliberately exercise native
        # accelerated renewal semantics rather than a calendar-month reset.
        now=datetime.now(timezone.utc).replace(microsecond=0)
        chain=ident()
        top=dict(transactionId=ident(),originalTransactionId=ident(),appAccountToken=str(uid),
                 productId=PACK,type="Consumable",quantity=1,bundleId="ai.desifaces.app",
                 environment="Sandbox",currency="USD",storefront="USA",purchaseDate=epoch(now))
        sub=dict(transactionId=chain,originalTransactionId=chain,appAccountToken=str(uid),
                 productId=SUB,type="Auto-Renewable Subscription",bundleId="ai.desifaces.app",
                 environment="Sandbox",currency="USD",storefront="USA",purchaseDate=epoch(now),
                 expiresDate=epoch(now+timedelta(minutes=10)))
        notification={"notificationUUID":str(uuid4()),"notificationType":"DID_RENEW",
                      "data":{"signedTransactionInfo":"clone-subscription"}}
        async def fake_verify(token,kind):
            if kind=="transaction" and token=="clone-topup": return dict(top)
            if kind=="transaction" and token=="clone-subscription": return dict(sub)
            if kind=="notification" and token=="clone-notification": return dict(notification)
            raise HTTPException(422,"clone_invalid_fixture")
        top_req=AppleCreditsConfirmIn(apple_product_id=PACK,signed_transaction_info="clone-topup",country_code="US",currency="USD",environment="Sandbox")
        sub_req=AppleSubscriptionConfirmIn(apple_product_id=SUB,signed_transaction_info="clone-subscription",country_code="US",currency="USD",environment="Sandbox")
        async def buy(who=auth): return await payments.confirm_apple_credits(top_req,auth=who,pool=pool)
        async def subscribe(who=auth): return await payments.confirm_apple_subscription(sub_req,auth=who,pool=pool)
        async def notify(): return await payments.handle_apple_notification(AppleNotificationIn(signedPayload="clone-notification"),pool=pool)
        with patch.object(apple,"verified_apple_payload",new=AsyncMock(side_effect=fake_verify)):
            from uuid import UUID
            a=await buy();b=await buy()
            need(a.wallet_order_id==b.wallet_order_id and a.granted_credits==b.granted_credits==5000,"APPLE_TOPUP_REPLAY")
            order=UUID(a.wallet_order_id)
            await reject(lambda:buy(other_auth),403,"APPLE_TOPUP_WRONG_ACCOUNT")
            async with pool.acquire() as c: await check_topup(c,uid,order)
            print("APPLE_CLONE_TOPUP_DOUBLE_REPLAY=PASS",flush=True)
            a=await subscribe();b=await subscribe()
            need(a.plan_code==b.plan_code=="pro_monthly_v1" and b.entitlement_state=="active","APPLE_SUBSCRIPTION_ROUTE_RESPONSE")
            async with pool.acquire() as c:
                await check_wallet(c,uid); await check_topup(c,uid,order)
            print("APPLE_CLONE_SUBSCRIPTION_ROUTE_DOUBLE_REPLAY=PASS",flush=True)
            if BASELINE:
                # Baseline is informational; candidate tests cover the full matrix.
                return
            await reject(lambda:subscribe(other_auth),403,"APPLE_SUBSCRIPTION_WRONG_ACCOUNT")
            async with pool.acquire() as c:
                await c.execute("update public.pricing_credit_lots set remaining_amount=400 where user_id=$1 and bucket_type='included' and status='active'",uid)
                await c.execute("update public.pricing_credit_accounts set balance_credits=5400 where user_id=$1",uid)
                await c.execute("update public.billing_entitlements set included_credits_remaining=400 where user_id=$1",uid)
            await subscribe()
            async with pool.acquire() as c: await check_wallet(c,uid,included=400)
            print("APPLE_REPLAY_PRESERVES_SPENT_CREDITS=PASS")
            old=dict(sub)
            sub.update(transactionId=ident(),purchaseDate=epoch(now+timedelta(minutes=10)),
                       expiresDate=epoch(now+timedelta(minutes=20)))
            await subscribe();await subscribe()
            async with pool.acquire() as c:
                await check_wallet(c,uid,grants=2);await check_topup(c,uid,order)
            print("APPLE_ACCELERATED_RENEWAL_EXACTLY_ONCE=PASS")
            current=dict(sub);sub.clear();sub.update(old)
            await reject(subscribe,409,"APPLE_STALE_PERIOD_REJECTED")
            sub.clear();sub.update(current)
            # A duplicate renewal notification for the same paid cycle must not regrant.
            await notify();await notify()
            async with pool.acquire() as c: await check_wallet(c,uid,grants=2)
            print("APPLE_DUPLICATE_RENEWAL_NOTIFICATION=PASS")
            # A fresh competing verified Google subscription cannot be overwritten.
            gs=dict(testPurchase={},externalAccountIdentifiers={"obfuscatedExternalAccountId":str(other)},
                subscriptionState="SUBSCRIPTION_STATE_ACTIVE",regionCode="US",
                startTime=now.isoformat(),acknowledgementState="ACKNOWLEDGEMENT_STATE_PENDING",
                lineItems=[dict(productId=SUB,offerDetails={"basePlanId":"monthly"},
                                expiryTime=(now+timedelta(days=30)).isoformat(),autoRenewingPlan={"autoRenewEnabled":True})])
            req=google.GoogleSubscriptionConfirmIn(product_id=SUB,base_plan_id="monthly",purchase_token="clone-"+str(uuid4()))
            with patch.object(google,"fetch_subscription_from_google_api",new=AsyncMock(return_value=gs)):
                await payments.confirm_google_subscription(req,auth=other_auth,pool=pool)
            sub.update(transactionId=ident(),originalTransactionId=ident(),appAccountToken=str(other))
            await reject(lambda:subscribe(other_auth),409,"APPLE_CANNOT_OVERWRITE_GOOGLE_AUTHORITY")
            sub.clear();sub.update(current)
            # Signed refund notification simulated at the verified-provider boundary.
            notification.update(notificationUUID=str(uuid4()),notificationType="REFUND")
            sub["revocationDate"]=epoch(now)
            await notify();await notify()
            async with pool.acquire() as c:
                await check_wallet(c,uid,plan="free",cap=100,included=100,grants=2)
                await check_topup(c,uid,order)
                state=await c.fetchval("select entitlement_state from public.payment_plan_subscriptions where user_id=$1 and gateway_provider='apple_iap'",uid)
                need(state=="inactive","APPLE_REFUND_SUBSCRIPTION_NOT_INACTIVE")
            print("APPLE_REFUND_REVERTS_TO_FREE_PRESERVES_PURCHASED=PASS")
            sub.clear();sub.update(current)
            await reject(subscribe,409,"APPLE_REFUNDED_PERIOD_CANNOT_REACTIVATE_BY_REPLAY")
        print("APPLE_SIMULATED_PROVIDER_REAL_DB_ROUTE_QUALIFICATION=PASS",flush=True)
    finally: await pool.close()
try: asyncio.run(main())
except Block as e:
    print("APPLE_CLONE_BLOCKED="+str(e),flush=True);raise SystemExit(1)
except HTTPException as e:
    print("APPLE_CLONE_BLOCKED_HTTP="+str(e.status_code),flush=True);raise SystemExit(1)
except Exception as e:
    print("APPLE_CLONE_BLOCKED_TYPE="+type(e).__name__,flush=True);raise SystemExit(1)
