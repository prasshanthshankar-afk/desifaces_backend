"""Runs only against a disposable DEV clone. Never calls a payment provider."""
import asyncio
import os
from urllib.parse import urlparse
from uuid import uuid4

import asyncpg

from app.db import _init_codecs
from app.repo.billing_entitlements_repo import BillingEntitlementsRepo
from app.services.entitlements.free_signup_bootstrap_service import bootstrap_free_user_pricing


def need(ok, label):
    if not ok:
        raise RuntimeError(label)


DSN = os.environ["DATABASE_URL"]
U = urlparse(DSN)
need(U.hostname and U.hostname.startswith("df-free-cert-db-")
     and U.path == "/free_cert", "CLONE_DSN_GUARD")


async def connect():
    conn = await asyncpg.connect(DSN)
    await _init_codecs(conn)
    return conn


async def new_user(conn):
    uid = uuid4()
    await conn.execute("""
        insert into core.users(id,email,password_hash,full_name,tier,is_active,is_email_verified)
        values($1,$2,'disabled-test-login','Disposable qualification','free',true,true)
    """, uid, f"df-free-wallet-cert-{uid}@example.invalid")
    return uid


async def snapshot(conn, uid):
    result = {}
    for table in (
        "pricing_credit_accounts", "billing_entitlements", "pricing_credit_lots",
        "pricing_credit_ledger_events", "pricing_credit_reservations",
        "payment_plan_subscriptions", "payment_wallet_orders", "apple_iap_transactions",
    ):
        rows = await conn.fetch(
            f"select row_to_json(t)::text as row_data from public.{table} t where user_id=$1 order by row_to_json(t)::text",
            uid,
        )
        result[table] = tuple(r["row_data"] for r in rows)
    return result


async def verify_wallet(conn, uid):
    a = await conn.fetchrow("""
        select balance_credits,reserved_credits,billing_account_id from public.pricing_credit_accounts where user_id=$1
    """,uid)
    l = await conn.fetch("""
        select billing_account_id,bucket_type,source_type,plan_code_at_grant,granted_amount,
               remaining_amount,reserved_amount,status,source_ref from public.pricing_credit_lots where user_id=$1
    """,uid)
    g = await conn.fetch("""
        select event_type,credits_delta,idempotency_key from public.pricing_credit_ledger_events where user_id=$1
    """,uid)
    e = await conn.fetchrow("""
        select plan_code,included_credits_total,included_credits_remaining
        from public.billing_entitlements where user_id=$1
    """,uid)
    need(a and a["balance_credits"]==100 and a["reserved_credits"]==0 and a["billing_account_id"],
         "CANONICAL_ACCOUNT")
    need(len(l)==1 and l[0]["billing_account_id"]==a["billing_account_id"] and
         l[0]["bucket_type"]=="included" and l[0]["source_type"]=="plan_grant" and
         l[0]["plan_code_at_grant"]=="free" and l[0]["status"]=="active" and
         l[0]["granted_amount"]==l[0]["remaining_amount"]==100 and l[0]["reserved_amount"]==0,"CANONICAL_LOT")
    need(len(g)==1 and g[0]["event_type"]=="plan_credit_trueup_grant" and
         g[0]["credits_delta"]==100 and g[0]["idempotency_key"]==l[0]["source_ref"],"CANONICAL_LEDGER")
    need(e and e["plan_code"]=="free" and e["included_credits_total"]==e["included_credits_remaining"]==100,
         "CANONICAL_FREE_ENTITLEMENT")


async def boot(conn,uid,source="svc_core_register"):
    return await bootstrap_free_user_pricing(conn,user_id=uid,source=source,credits=100)


async def main():
    c=await connect()
    other=await connect()
    try:
        # This invokes the real core.users V3 account-context trigger.
        fresh=await new_user(c)
        context=await c.fetchval("""
            select ba.id from public.pricing_billing_accounts ba
            join public.pricing_billing_account_members bm on bm.billing_account_id=ba.id
            where bm.user_id=$1 and ba.account_code='user:'||$1::uuid::text and bm.status='active'
        """,fresh)
        need(context is not None,"NEW_USER_PERSONAL_CONTEXT")
        # Concurrent register/login must create exactly one lot and ledger grant.
        # Both calls use real connections and the transaction advisory lock.
        results=await asyncio.gather(boot(c,fresh),boot(other,fresh,"svc_core_login"))
        need(sum(bool(r.get("bootstrapped")) for r in results)==1,"CONCURRENT_INITIALIZATION_COUNT")
        need(any(r.get("reason")=="existing_linked_wallet_history_preserved" for r in results),"CONCURRENT_REPLAY_NOT_PRESERVED")
        await verify_wallet(c,fresh)
        prior=await snapshot(c,fresh)
        for _ in range(3):
            result=await boot(c,fresh,"svc_core_login")
            need(result.get("reason")=="existing_linked_wallet_history_preserved","LOGIN_REPLAY")
        need(await snapshot(c,fresh)==prior,"LOGIN_CHANGED_CANONICAL_STATE")
        print("FRESH_V3_SIGNUP_CONCURRENT_LOGIN_EXACTLY_ONCE=PASS")

        # Reproduce user7's original condition in the clone without a payment.
        cached=await new_user(c)
        await c.execute("""
            insert into public.pricing_credit_accounts(user_id,balance_credits,reserved_credits,settlement_mode,updated_at)
            values($1,100,0,'prepaid',now())
            on conflict(user_id) do update set balance_credits=100,reserved_credits=0
        """,cached)
        await BillingEntitlementsRepo().upsert_billing_entitlement(
            c,user_id=cached,tier_code="free",plan_code="free",billing_mode="free",settlement_mode="credits",
            included_credits_total=100,included_credits_remaining=100,overage_allowed=False,
            wallet_topup_allowed=True,hard_stop_on_insufficient_balance=True,
            source="svc_core_login",metadata_json={"bootstrap_kind":"free_signup"},
        )
        need(await c.fetchval("select count(*) from public.pricing_credit_lots where user_id=$1",cached)==0,
             "CACHED_ONLY_BASELINE")
        need((await boot(c,cached,"svc_core_login")).get("bootstrapped"),"CACHED_ONLY_REPAIR")
        await verify_wallet(c,cached)
        print("EXISTING_CACHED_100_MATERIALIZED_WITHOUT_EXTRA_CREDITS=PASS")

        # A user who has consumed credits must not be reset by later login.
        await c.execute("update public.pricing_credit_lots set remaining_amount=70 where user_id=$1",fresh)
        await c.execute("update public.pricing_credit_accounts set balance_credits=70 where user_id=$1",fresh)
        await c.execute("update public.billing_entitlements set included_credits_remaining=70 where user_id=$1",fresh)
        spent=await snapshot(c,fresh)
        need((await boot(c,fresh,"svc_core_login")).get("reason")=="existing_linked_wallet_history_preserved","SPENT_SKIP")
        need(await snapshot(c,fresh)==spent,"SPENT_WALLET_CHANGED")
        print("SPENT_FREE_WALLET_PRESERVED=PASS")

        # A shared wallet must not be initialized as this user's Free wallet.
        shared=await new_user(c)
        member=await new_user(c)
        aid=await c.fetchval("select id from public.pricing_billing_accounts where account_code='user:'||$1::uuid::text",shared)
        await c.execute("""
            insert into public.pricing_billing_account_members(billing_account_id,user_id,role,is_default,status,meta_json)
            values($1,$2,'member',false,'active','{}'::jsonb)
        """,aid,member)
        prior=await snapshot(c,shared)
        need((await boot(c,shared)).get("reason")=="linked_wallet_not_personal_prepaid","SHARED_SKIP")
        need(await snapshot(c,shared)==prior,"SHARED_WALLET_CHANGED")
        print("SHARED_ORGANIZATIONAL_WALLET_PRESERVED=PASS")

        paid=await c.fetchval("select id from core.users where lower(email)='user_apple_iap_test1@desifaces.ai'")
        need(paid and str(paid).startswith("9749d12a"),"EXISTING_STRIPE_TEST_ACCOUNT")
        before=await snapshot(c,paid)
        result=await boot(c,paid,"svc_core_login")
        need(result.get("reason")=="existing_active_non_free_subscription","PAID_SKIP")
        need(await snapshot(c,paid)==before,"PAID_ACCOUNT_CHANGED")
        print("EXISTING_STRIPE_AND_PURCHASED_CREDITS_PRESERVED=PASS")

        repaired=await c.fetchval("select id from core.users where lower(email)='user7@desifaces.ai'")
        need(repaired and str(repaired).startswith("90082a88"),"EXISTING_REPAIRED_ACCOUNT")
        before=await snapshot(c,repaired)
        need(not (await boot(c,repaired,"svc_core_login")).get("bootstrapped"),"REPAIRED_SKIP")
        need(await snapshot(c,repaired)==before,"REPAIRED_ACCOUNT_CHANGED")
        print("PREVIOUSLY_REPAIRED_ACCOUNT_PRESERVED=PASS")
        print("LINKED_FREE_WALLET_DISPOSABLE_CLONE_QUALIFICATION=PASS")
    finally:
        await other.close()
        await c.close()

if __name__=="__main__":
    try: asyncio.run(main())
    except Exception as exc:
        # Avoid printing connection strings or any row data.
        print("CLONE_QUALIFICATION_BLOCKED="+(str(exc) if type(exc) is RuntimeError and str(exc).replace("_","").isalnum() else type(exc).__name__))
        raise SystemExit(1)
