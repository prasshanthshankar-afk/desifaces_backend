"""PostgreSQL clone-only integration test; simulated Google, no live payments.

Requires disposable schema/catalog clone and isolated network, as used by
qualify_google_boundary_clone.py; never run against an existing app database.
"""
import asyncio
import base64
import json
import importlib.util
import os
from datetime import datetime, timezone
from urllib.parse import urlparse
from uuid import UUID, uuid4
from unittest.mock import AsyncMock, patch
import asyncpg
from fastapi import HTTPException
from app.db import _init_codecs
from app.services.entitlements.free_signup_bootstrap_service import bootstrap_free_user_pricing
from app.services.payments.wallet_fulfillment_service import sync_credit_account_from_lots
from app.services import google_play_iap_service as svc

PACKAGE="ai.desifaces.app"
SKU="ai.desifaces.credits.5000"
def need(ok,label):
    if not ok: raise RuntimeError(label)
dsn=os.environ["DATABASE_URL"]
u=urlparse(dsn)
need(u.hostname and u.hostname.startswith("df-free-cert-db-") and u.path=="/free_cert","CLONE_DSN_GUARD")
need(os.environ.get("DF_GOOGLE_PLAY_IAP_DEPLOYMENT_ENV")=="development","CLONE_GOOGLE_ENV_GUARD")

def event(token,order,message_id):
    body={"packageName":PACKAGE,"voidedPurchaseNotification":{
        "purchaseToken":token,"orderId":order,"productType":2,"refundType":1}}
    return svc.GoogleNotificationIn(subscription="projects/clone/subscriptions/clone",
        message={"messageId":message_id,"data":base64.b64encode(json.dumps(body).encode()).decode()})

async def reject(c,call,detail):
    try:
        async with c.transaction(): await call()
    except HTTPException as exc: need(exc.detail==detail,"WRONG_REJECTION")
    else: raise RuntimeError("EXPECTED_REJECTION_MISSING")

async def create_clone_user(c):
    uid=uuid4()
    await c.execute("""insert into core.users(id,email,password_hash,full_name,tier,is_active,is_email_verified)
      values($1,$2,'disabled-login','Disposable refund test','free',true,true)""",
      uid,f"df-refund-cert-{uid}@example.invalid")
    return uid

async def signup_state(c,uid):
    return tuple((await c.fetchrow("""select a.balance_credits,a.reserved_credits,
        (select count(*) from public.pricing_credit_lots where user_id=$1) lot_count,
        (select coalesce(sum(remaining_amount),0) from public.pricing_credit_lots where user_id=$1
          and status='active' and (expires_at is null or expires_at>now())) canonical_balance,
        (select count(*) from public.pricing_credit_ledger_events where user_id=$1) event_count
        from public.pricing_credit_accounts a where a.user_id=$1""",uid)).values())

async def qualify_existing_signup_repair(c):
    # The previous production implementation is mounted read-only from the exact
    # verified production image, not imported from the candidate or customer rows.
    spec=importlib.util.spec_from_file_location("baseline_free_signup","/baseline-free-signup.py")
    old=importlib.util.module_from_spec(spec)
    spec.loader.exec_module(old)
    uid=await create_clone_user(c)
    earlier=await old.bootstrap_free_user_pricing(c,user_id=uid,source="svc_core_login",credits=100)
    old_state=await signup_state(c,uid)
    print("LEGACY_SYNTHETIC_SHAPE",bool(earlier.get("bootstrapped")),*old_state,flush=True)
    need(earlier.get("bootstrapped") and old_state==(100,0,0,0,0),"LEGACY_SYNTHETIC_SHAPE_NOT_REPRODUCED")
    result=await bootstrap_free_user_pricing(c,user_id=uid,source="svc_core_login",credits=100)
    repaired=await signup_state(c,uid)
    print("LINKED_SIGNUP_REPAIRED",bool(result.get("bootstrapped")),*repaired,flush=True)
    need(result.get("bootstrapped") and repaired==(100,0,1,100,1),"LEGACY_LINKED_WALLET_REPAIR_FAILED")
    for _ in range(2):
        await bootstrap_free_user_pricing(c,user_id=uid,source="svc_core_login",credits=100)
        need(await signup_state(c,uid)==repaired,"FREE_REPAIR_REPLAY_GRANT")
    print("LEGACY_LINKED_WALLET_REPAIR=PASS",flush=True)

    # A Google purchase audit may exist before any successful wallet fulfillment.
    # That alone must block an initial/free grant; the actual schema table name
    # is google_play_iap_purchases, not google_play_iap_transactions.
    pending_uid=await create_clone_user(c)
    old_pending=await old.bootstrap_free_user_pricing(c,user_id=pending_uid,source="svc_core_login",credits=100)
    pending_state=await signup_state(c,pending_uid)
    need(old_pending.get("bootstrapped") and pending_state==(100,0,0,0,0),"GOOGLE_PENDING_FIXTURE_INVALID")
    await svc.upsert_google_purchase_audit(
        c,user_id=pending_uid,google_product_id=SKU,base_plan_id="",
        product_type="consumable",package_name=PACKAGE,
        purchase_token_hash=svc.sha256_hex(str(uuid4())),order_id=None,
        linked_purchase_token_hash=None,purchase_state="2",
        acknowledgement_state="0",consumption_state="0",subscription_state=None,
        internal_pack_code=None,internal_plan_code=None,
        raw_purchase_json={"synthetic_fixture":True},fulfillment_state="pending")
    result=await bootstrap_free_user_pricing(c,user_id=pending_uid,source="svc_core_login",credits=100)
    need(not result.get("bootstrapped") and result.get("reason")=="existing_linked_wallet_history_preserved","GOOGLE_AUDIT_ONLY_NOT_PRESERVED")
    need(await signup_state(c,pending_uid)==pending_state,"GOOGLE_AUDIT_ONLY_WALLET_CHANGED")
    print("GOOGLE_AUDIT_ONLY_HISTORY_GUARD=PASS",flush=True)

async def main():
    c=await asyncpg.connect(dsn); await _init_codecs(c)
    try:
        need(await c.fetchval("select current_database()")=="free_cert","CLONE_DB_GUARD")
        need(await c.fetchval("select count(*) from core.users")==0,"CLONE_NOT_EMPTY")
        await qualify_existing_signup_repair(c)
        uid=await create_clone_user(c)
        bootstrap=await bootstrap_free_user_pricing(c,user_id=uid,source="svc_core_login",credits=100)
        fresh=await signup_state(c,uid)
        print("FRESH_LINKED_SIGNUP",bool(bootstrap.get("bootstrapped")),*fresh,flush=True)
        need(bootstrap.get("bootstrapped") and fresh==(100,0,1,100,1),"FRESH_LINKED_WALLET_INIT_FAILED")
        await bootstrap_free_user_pricing(c,user_id=uid,source="svc_core_login",credits=100)
        need(await signup_state(c,uid)==fresh,"FRESH_SIGNUP_REPLAY_GRANT")
        # Synthetic paid-provider lots predate Google payment. No provider requests
        # or actual transaction identifiers; the total models a consistent paid wallet.
        for provider,amount in (("apple_iap",8000),("stripe",5451)):
            await c.execute("""insert into public.pricing_credit_lots
                (user_id,bucket_type,source_type,source_ref,plan_code_at_grant,
                granted_amount,remaining_amount,reserved_amount,granted_at,status,metadata_json,created_at,updated_at)
                values($1,'purchased','topup',$2,'free',$3,$3,0,now(),'active',$4::jsonb,now(),now())""",
                uid,str(uuid4()),amount,json.dumps({"provider":provider,"synthetic_fixture":True}))
        await sync_credit_account_from_lots(c,user_id=uid)
        async def balances():
            canonical=await c.fetchrow("""select coalesce(sum(remaining_amount),0),coalesce(sum(reserved_amount),0)
                from public.pricing_credit_lots where user_id=$1 and status='active'
                and (expires_at is null or expires_at>now())""",uid)
            cached=await c.fetchrow("""select balance_credits,reserved_credits
                from public.pricing_credit_accounts where user_id=$1""",uid)
            return tuple(canonical.values()),tuple(cached.values()) if cached else None
        base_lot_ids=[row["id"] for row in await c.fetch("select id from public.pricing_credit_lots where user_id=$1 order by id",uid)]
        async def initial_lots():
            return [tuple(row.values()) for row in await c.fetch("""select id,bucket_type,source_type,source_ref,
                granted_amount,remaining_amount,reserved_amount,status,expires_at,metadata_json
                from public.pricing_credit_lots where user_id=$1 and id=any($2::uuid[])
                order by id""",uid,base_lot_ids)]
        base_lots=await initial_lots()
        base_canonical,base_cache=await balances()
        print("FREE_AND_PAID_REFERENCE_BASELINE",len(base_lots),
              "canonical",*base_canonical,"cache",*(base_cache or ("missing",)),flush=True)
        need(len(base_lots)==3 and base_canonical==(13551,0) and base_cache==base_canonical,"SYNTHETIC_REFERENCE_BASELINE_INVALID")
        products={}
        async def fetch(*,package_name,product_id,purchase_token):
            need(package_name==PACKAGE and product_id==SKU,"WRONG_PROVIDER_REQUEST")
            return dict(products[purchase_token])
        async def buy():
            token=f"disposable-{uuid4()}"
            order=f"GPA.synthetic.{uuid4()}"
            products[token]=dict(purchaseType=0,purchaseState=0,quantity=1,productId=SKU,
                regionCode="US",orderId=order,purchaseTimeMillis=str(int(datetime.now(timezone.utc).timestamp()*1000)),
                acknowledgementState=0,consumptionState=0,obfuscatedExternalAccountId=str(uid))
            req=svc.GoogleCreditsConfirmIn(product_id=SKU,purchase_token=token)
            async with c.transaction():
                receipt=await svc.confirm_credit_purchase(c,user_id=uid,auth_country_code="US",payload=req)
            need(receipt.granted_credits==5000,"GRANT_NOT_5000")
            return token,order,req,UUID(receipt.wallet_order_id)
        async def notify(token,order,message_id):
            return await svc.process_notification(c,payload=event(token,order,message_id),authorization="Bearer mock-only")
        async def snapshot(order):
            row=await c.fetchrow("""select w.payment_state,w.fulfillment_state,
                  l.remaining_amount,l.reserved_amount,
                  (select count(*) from public.pricing_credit_ledger_events e
                    where e.user_id=w.user_id and e.idempotency_key='google_wallet_refund:'||w.id::text) reversals,
                  (select coalesce(sum(credits_delta),0) from public.pricing_credit_ledger_events e
                    where e.user_id=w.user_id and e.idempotency_key='google_wallet_refund:'||w.id::text) delta
                from public.payment_wallet_orders w join public.pricing_credit_lots l
                  on l.user_id=w.user_id and l.source_ref=w.id::text and l.bucket_type='purchased' and l.source_type='topup'
                where w.id=$1 and w.user_id=$2""",order,uid)
            return tuple(row.values())
        with patch.object(svc,"_google_json_request",new=AsyncMock(side_effect=AssertionError("NETWORK_FORBIDDEN"))), \
             patch.object(svc,"fetch_product_from_google_api",side_effect=fetch), \
             patch.object(svc,"verify_google_pubsub_push",new=AsyncMock()):
            token,order,req,wallet=await buy()
            unt,uno,unr,unwallet=await buy()
            need(await snapshot(unwallet)==("succeeded","granted",5000,0,0,0),"UNRELATED_BEFORE")
            # Disposable fixture simulates prior consumption plus an existing hold.
            await c.execute("""update public.pricing_credit_lots set remaining_amount=3700,reserved_amount=1200
                where user_id=$1 and source_ref=$2 and bucket_type='purchased' and source_type='topup'""",uid,str(wallet))
            await sync_credit_account_from_lots(c,user_id=uid)
            products[token]["purchaseState"]=1
            msg="synthetic-refund-"+str(uuid4())
            await reject(c,lambda:notify(token,order,msg),"google_refund_active_reservation_retry")
            need(await snapshot(wallet)==("succeeded","granted",3700,1200,0,0),"RESERVATION_CHANGED")
            # Simulate release of the synthetic hold, then exercise the real reconciler.
            await c.execute("""update public.pricing_credit_lots set reserved_amount=0
                where user_id=$1 and source_ref=$2 and bucket_type='purchased' and source_type='topup'""",uid,str(wallet))
            await sync_credit_account_from_lots(c,user_id=uid)
            async with c.transaction(): await notify(token,order,msg)
            async with c.transaction(): await notify(token,order,msg)
            async with c.transaction(): await notify(token,order,msg+"-redelivery")
            need(await snapshot(wallet)==("refunded","reversed",0,0,1,-3700),"REFUND_REPLAY")
            need(await snapshot(unwallet)==("succeeded","granted",5000,0,0,0),"UNRELATED_CHANGED")
            actual_canonical,actual_cache=await balances()
            expected=(base_canonical[0]+5000,base_canonical[1])
            print("REFUND_BALANCE_CHECK expected",*expected,"canonical",*actual_canonical,
                  "cache",*(actual_cache or ("missing",)),flush=True)
            need(await initial_lots()==base_lots,"UNRELATED_INITIAL_LOT_CHANGED")
            need(actual_canonical==expected,"CANONICAL_LOT_DELTA_MISMATCH")
            need(actual_cache==actual_canonical,"CACHE_MISMATCH")
            products[token]["purchaseState"]=0 # even a stale paid provider answer cannot regrant a reversed order.
            await reject(c,lambda:svc.confirm_credit_purchase(c,user_id=uid,auth_country_code="US",payload=req),"google_purchase_already_reversed")
            need(await snapshot(wallet)==("refunded","reversed",0,0,1,-3700),"REGRANT_AFTER_REVERSE")
            need(await balances()==(actual_canonical,actual_cache),"REPLAY_BALANCE_CHANGED")
            need(await initial_lots()==base_lots,"REPLAY_INITIAL_LOT_CHANGED")
            need(base_cache==base_canonical,"PREEXISTING_BOOTSTRAP_CACHE_MISMATCH")
            need(bootstrap.get("bootstrapped") and base_canonical==(13551,0),"FREE_AND_PAID_REFERENCE_BASELINE_MISMATCH")
            # A login after purchase/refund history cannot recreate initial grant.
            await bootstrap_free_user_pricing(c,user_id=uid,source="svc_core_login",credits=100)
            need(await balances()==(actual_canonical,actual_cache),"POST_PAYMENT_LOGIN_CHANGED_WALLET")
            need(await initial_lots()==base_lots,"POST_PAYMENT_LOGIN_CHANGED_PROVIDER_LOTS")
            print("FREE_SIGNUP_AND_UNRELATED_PROVIDER_LOTS=PASS",flush=True)
        print("GOOGLE_REFUND_CLONE=PASS; NO_PROVIDER_NETWORK; SYNTHETIC_DATA_ONLY",flush=True)
    finally:
        await c.close()
if __name__=="__main__": asyncio.run(main())
