"""Offline payment boundary regressions; never calls Stripe or the database.

--source-dir runs the exact selected function definitions with fake dependencies;
the default imports the actual candidate application modules inside its image.
"""
import argparse
import ast
import asyncio
import importlib
import json
import logging
import re
import os
import hashlib
import hmac
import time
import unittest
from contextlib import asynccontextmanager
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from pydantic import BaseModel
from typing import Any, Dict, Optional, List
from unittest.mock import AsyncMock, patch
from urllib.parse import urlsplit
from uuid import UUID, uuid4

from fastapi import HTTPException

parser=argparse.ArgumentParser()
parser.add_argument("--source-dir", type=Path)
args, rest=parser.parse_known_args()
USER=uuid4()
ORDER=uuid4()
SECRET="sk_live_fixture"
SESSION="cs_live_fixture"
CUSTOMER="cus_fixture"

class StripeGatewayError(RuntimeError): pass
class StripeSignatureError(StripeGatewayError): pass

def select(path, names, fields):
    tree=ast.parse(path.read_text())
    chosen=[n for n in tree.body if isinstance(n,(ast.FunctionDef,ast.AsyncFunctionDef)) and n.name in names]
    assert set(n.name for n in chosen)==set(names)
    for n in chosen:n.decorator_list=[]
    ns={**globals(),**fields}
    exec(compile(ast.Module(body=chosen,type_ignores=[]),str(path),"exec"),ns)
    return ns

if args.source_dir:
    # Exact selected functions, without app dependencies unavailable on the runner.
    p=select(args.source_dir/"payments.py",[
        "_stripe_live","_check_live_redirect","_scoped_stripe_idempotency",
        "_plan_rank_value","_assert_live_portal_upgrade",
        "_validate_stripe_customer","_assert_new_stripe_subscription_allowed","_verified_checkout_url",
        "_record_get","_as_dict_loose","_as_dict_deep_loose","_plan_code_from_tier",
        "_subscription_row_is_live","_has_linked_subscription","_live_subscription_or_none",
        "_normalize_payment_provider","_subscription_provider","_entitlement_provider",
        "_canonical_subscription_provider","_get_latest_subscription_row","_fetch_active_payment_sources",
        "_resolve_billing_subscription","_subscription_authority_unresolved",
        "_subscription_reconciliation_error","_verify_linked_stripe_subscription",
        "create_billing_portal_session","change_subscription","cancel_subscription",
        "_undo_pending_change_internal",
    ],{"StripeGateway":Any,"AuthContext":Any,"AuthDep":None,"PoolDep":None,
       "BillingPortalIn":Any,"BillingPortalOut":SimpleNamespace,"SubscriptionChangeIn":Any,
       "SubscriptionCreateIn":SimpleNamespace,"SubscriptionMutationIn":SimpleNamespace,
       "SubscriptionMutationOut":SimpleNamespace,
       "_PAYMENT_PROVIDER_CODES":{"stripe","apple_iap","google_play","other"},
       "_SELF_SERVE_PAYMENT_PROVIDER_CODES":{"stripe","apple_iap","google_play"},
       "_RECONCILIATION_MESSAGE":"Your current plan and credits are unchanged.",
       "settings":SimpleNamespace(STRIPE_BILLING_PORTAL_ENABLED=True,normalize_plan_code=lambda v:v)})
    w=select(args.source_dir/"payment_webhooks.py",[
        "_to_uuid_or_none","_to_decimal_or_none","_as_dict_loose","_fulfill_wallet_topup",
        "stripe_webhook","_sync_hydrated_subscription_or_raise","_stripe_risk_ref",
        "_stripe_risk_pages","_stripe_risk_context"
    ],{"StripeGateway":Any,"Request":Any,"Header":lambda **k:None,
        "STRIPE_RISK_REVIEW_EVENTS":frozenset({"charge.refunded","charge.dispute.created","radar.early_fraud_warning.created"}),
        "STRIPE_RISK_REVIEW_MARKER":"stripe_risk_review_required","logger":logging.getLogger("risk_test")})
else:
    p=vars(importlib.import_module("app.api.routes.payments"))
    w=vars(importlib.import_module("app.api.routes.payment_webhooks"))
    StripeGatewayError=p["StripeGatewayError"]

class FakeConn:
    def __init__(self, row=None):
        self.row=row
        self.fetchrow=AsyncMock(return_value=row)
        self.fetch=AsyncMock(return_value=[])
        self.fetchval=AsyncMock(return_value=0)
        self.execute=AsyncMock()
        self.in_tx=False
    @asynccontextmanager
    async def transaction(self):
        prior=self.in_tx
        self.in_tx=True
        try:yield
        finally:self.in_tx=prior

def gateway():
    return SimpleNamespace(secret_key=SECRET,
        retrieve_customer=AsyncMock(return_value={"id":CUSTOMER,"livemode":True,"metadata":{"df_user_id":str(USER)}}),
        retrieve_checkout_session=AsyncMock(return_value={
            "id":SESSION,"livemode":True,"mode":"payment","status":"open",
            "metadata":{"df_user_id":str(USER)},"url":"https://checkout.stripe.com/c/pay/fixture"}))

def session():
    return {"id":SESSION,"object":"checkout.session","mode":"payment","status":"complete",
        "payment_status":"paid","customer":CUSTOMER,"currency":"usd","amount_subtotal":999,
        "amount_total":999,"client_reference_id":str(ORDER),
        "metadata":{"df_order_type":"wallet_topup","df_user_id":str(USER),
                    "df_wallet_order_id":str(ORDER),"df_credits_to_grant":"1000"}}

def order():
    return {"id":ORDER,"user_id":USER,"gateway_provider":"stripe","gateway_checkout_session_id":SESSION,
        "currency":"USD","amount_minor":999,"credits_to_grant":Decimal("1000"),
        "fulfillment_state":"pending","checkout_user_id":USER,"gateway_customer_id":CUSTOMER,
        "local_order_id":ORDER,"purpose":"wallet_topup","mode":"payment"}

def rail(provider, plan="pro_monthly_v1", state="active"):
    return {"user_id":USER,"gateway_provider":provider,"gateway_customer_id":CUSTOMER,
            "gateway_subscription_id":"sub_fixture" if provider=="stripe" else provider+"_fixture",
            "plan_code":plan,"subscription_state":state,
            "entitlement_state":"active" if state=="active" else "inactive",
            "cancel_at_period_end":False,"metadata_json":{}}

def entitlement(provider, plan="pro_monthly_v1"):
    return {"source":provider,"plan_code":plan,"tier_code":"pro" if plan!="free" else "free"}

class AuthorityTests(unittest.IsolatedAsyncioTestCase):
    async def resolve(self, ranked, ent, sources, preferred=None):
        get=AsyncMock(side_effect=[ranked,preferred])
        with patch.dict(p,{"fetch_effective_billing_entitlement":AsyncMock(return_value=ent),
                           "_get_latest_subscription_row":get,
                           "_fetch_active_payment_sources":AsyncMock(return_value=sources)}):
            result=await p["_resolve_billing_subscription"](FakeConn(),user_id=USER)
        return result,get

    async def test_native_entitlement_not_overridden_by_higher_rank_stripe(self):
        for provider in ("apple_iap","google_play"):
            native=rail(provider)
            (row,ent,owner,sources),get=await self.resolve(
                rail("stripe","business_yearly_v1"),entitlement(provider),["stripe",provider],native)
            self.assertEqual(row,native)
            self.assertEqual(owner,provider)
            self.assertEqual(get.await_args.kwargs["gateway_provider"],provider)
            self.assertFalse(p["_subscription_authority_unresolved"](owner,sources,ent,row))

    async def test_native_entitlement_without_matching_row_still_owns_access(self):
        (row,ent,owner,sources),_=await self.resolve(rail("stripe"),entitlement("apple_iap"),["stripe"])
        self.assertIsNone(row)
        self.assertEqual(owner,"apple_iap")

    async def test_ambiguous_sources_never_use_rank_as_authority(self):
        (row,ent,owner,sources),get=await self.resolve(rail("stripe"),entitlement(None),["stripe","apple_iap"])
        self.assertIsNone(row)
        self.assertIsNone(owner)
        self.assertEqual(get.await_count,1)
        self.assertTrue(p["_subscription_authority_unresolved"](owner,sources,ent,row))

    async def test_valid_stripe_provider_remains_authority(self):
        stripe=rail("stripe")
        (row,ent,owner,sources),get=await self.resolve(rail("apple_iap","business_yearly_v1"),entitlement("stripe"),["apple_iap","stripe"],stripe)
        self.assertEqual(row,stripe)
        self.assertEqual(owner,"stripe")
        self.assertEqual(get.await_args.kwargs["gateway_provider"],"stripe")

    async def test_entitlement_reference_beats_rank_within_stripe(self):
        ent=entitlement("stripe")
        ent["metadata_json"]={"gateway_subscription_id":"sub_canonical"}
        ranked=rail("stripe","business_yearly_v1")
        correct=rail("stripe"); correct["gateway_subscription_id"]="sub_canonical"
        (row,_,provider,sources),get=await self.resolve(ranked,ent,["stripe"],correct)
        self.assertEqual(row,correct)
        self.assertEqual(get.await_args.kwargs["gateway_subscription_id"],"sub_canonical")
        (row,_,provider,sources),_=await self.resolve(ranked,ent,["stripe"],None)
        self.assertTrue(p["_subscription_authority_unresolved"](provider,sources,ent,row))
        self.assertIsNone(row)

    async def test_free_account_with_historical_native_source_can_checkout(self):
        (row,ent,owner,sources),_=await self.resolve(rail("apple_iap",state="canceled"),entitlement("apple_iap","free"),[])
        self.assertIsNone(row)
        self.assertIsNone(owner)
        self.assertFalse(p["_subscription_authority_unresolved"](owner,sources,ent,row))

    async def test_missing_link_for_effective_stripe_is_unresolved(self):
        (row,ent,owner,sources),_=await self.resolve(None,entitlement("stripe"),[])
        self.assertIsNone(row)
        self.assertTrue(p["_subscription_authority_unresolved"](owner,sources,ent,row))

    async def test_sql_provider_filter_is_parameterized(self):
        conn=FakeConn(rail("stripe"))
        await p["_get_latest_subscription_row"](conn,user_id=USER,gateway_provider="stripe")
        sql,uid,provider,sub_id=conn.fetchrow.await_args.args
        self.assertIn("gateway_provider = $2",sql)
        self.assertEqual((uid,provider,sub_id),(USER,"stripe",None))

    def remote_gateway(self):
        gw=gateway()
        gw.retrieve_subscription=AsyncMock(return_value={"id":"sub_fixture","customer":CUSTOMER,
             "livemode":True,"status":"active","metadata":{"df_user_id":str(USER)},
             "items":{"data":[{"id":"si_fixture","price":{"currency":"usd"},"quantity":1}]}})
        gw.create_billing_portal_session=AsyncMock(return_value={"url":"https://billing.stripe.com/p/session/fixture"})
        gw.reactivate_subscription=AsyncMock()
        return gw

    async def test_live_remote_binding_and_missing_record(self):
        gw=self.remote_gateway()
        self.assertEqual((await p["_verify_linked_stripe_subscription"](gw,rail("stripe"),user_id=USER))["id"],"sub_fixture")
        for key,value in [("livemode",False),("customer","cus_foreign"),("id","sub_foreign"),
                          ("status","canceled"),("metadata",{"df_user_id":str(uuid4())})]:
            original=gw.retrieve_subscription.return_value[key]
            gw.retrieve_subscription.return_value[key]=value
            with self.assertRaises(HTTPException) as got:
                await p["_verify_linked_stripe_subscription"](gw,rail("stripe"),user_id=USER)
            self.assertEqual(got.exception.status_code,409)
            self.assertEqual(got.exception.detail["code"],"stripe_subscription_reconciliation_required")
            gw.retrieve_subscription.return_value[key]=original
        gw.retrieve_subscription.side_effect=StripeGatewayError("stripe_http_404:fixture")
        with self.assertRaises(HTTPException) as got:
            await p["_verify_linked_stripe_subscription"](gw,rail("stripe"),user_id=USER)
        self.assertEqual(got.exception.status_code,409)
        gw.retrieve_subscription.side_effect=StripeGatewayError("stripe_http_503:fixture")
        with self.assertRaises(HTTPException) as got:
            await p["_verify_linked_stripe_subscription"](gw,rail("stripe"),user_id=USER)
        self.assertEqual(got.exception.status_code,502)

    @asynccontextmanager
    async def acquire(self,conn):
        yield conn

    def portal_patches(self,conn,gw,provider,row,ent,sources):
        return {"_gateway":lambda:gw,
                "_resolve_billing_subscription":AsyncMock(return_value=(row,ent,provider,sources)),
                "_sync_customer_row":AsyncMock(side_effect=AssertionError("No customer creation for subscription management")),
                "_resolve_plan_async":AsyncMock(return_value={"plan_code":"pro_yearly_v1","price_id":"price_fixture","currency":"USD"}),
                "_resolve_current_plan_code":AsyncMock(return_value="pro_monthly_v1"),
                "_country_code_from_auth":lambda auth:"US",
                "_assert_plan_credit_reset_acknowledged":lambda **kwargs:None,
                "settings":SimpleNamespace(STRIPE_BILLING_PORTAL_ENABLED=True,normalize_plan_code=lambda v:v)}

    async def test_native_portal_and_change_reject_without_stripe_calls(self):
        for provider in ("apple_iap","google_play"):
            gw=self.remote_gateway(); conn=FakeConn(); pool=SimpleNamespace(acquire=lambda:self.acquire(conn))
            inp=SimpleNamespace(return_url="https://web.desifaces.ai/app/billing",target_plan_code="pro_yearly_v1",credit_reset_acknowledged=True)
            auth=SimpleNamespace(user_id=USER)
            with patch.dict(p,self.portal_patches(conn,gw,provider,rail(provider),entitlement(provider),[provider,"stripe"])):
                with self.assertRaises(HTTPException) as got:
                    await p["create_billing_portal_session"](inp,auth=auth,pool=pool)
                self.assertEqual(got.exception.detail["code"],provider+"_managed_subscription")
            gw.retrieve_subscription.assert_not_awaited()
            gw.create_billing_portal_session.assert_not_awaited()
            conn.execute.assert_not_awaited()

    async def test_native_change_cancel_undo_do_not_touch_stripe(self):
        for provider in ("apple_iap","google_play"):
            gw=self.remote_gateway(); conn=FakeConn()
            pool=SimpleNamespace(acquire=lambda:self.acquire(conn)); auth=SimpleNamespace(user_id=USER)
            inp=SimpleNamespace(target_plan_code="pro_yearly_v1",change_mode="immediate")
            mocks=self.portal_patches(conn,gw,provider,rail(provider),entitlement(provider),[provider,"stripe"])
            mocks["create_subscription_checkout_session"]=AsyncMock(side_effect=AssertionError("new subscription forbidden"))
            mocks["create_billing_portal_session"]=AsyncMock(side_effect=AssertionError("Stripe portal forbidden"))
            with patch.dict(p,mocks):
                result=await p["change_subscription"](inp,auth=auth,pool=pool)
                self.assertEqual(result.status,provider+"_managed")
                result=await p["cancel_subscription"](SimpleNamespace(),auth=auth,pool=pool)
                self.assertEqual(result.status,provider+"_managed")
                result=await p["_undo_pending_change_internal"](conn,user_id=USER)
                self.assertEqual(result.status,provider+"_managed")
                p["create_subscription_checkout_session"].assert_not_awaited()
                p["create_billing_portal_session"].assert_not_awaited()
            gw.retrieve_subscription.assert_not_awaited()
            gw.reactivate_subscription.assert_not_awaited()
            conn.execute.assert_not_awaited()

    async def test_portal_verified_live_upgrade_and_no_customer_creation(self):
        gw=self.remote_gateway(); conn=FakeConn(); conn.fetchval.return_value=CUSTOMER
        pool=SimpleNamespace(acquire=lambda:self.acquire(conn))
        inp=SimpleNamespace(return_url="https://web.desifaces.ai/app/billing",target_plan_code="pro_yearly_v1",credit_reset_acknowledged=True)
        with patch.dict(p,self.portal_patches(conn,gw,"stripe",rail("stripe"),entitlement("stripe"),["stripe"])):
            out=await p["create_billing_portal_session"](inp,auth=SimpleNamespace(user_id=USER),pool=pool)
            self.assertTrue(out.portal_url.startswith("https://billing.stripe.com"))
            flow=gw.create_billing_portal_session.await_args.kwargs["flow_data"]
            self.assertEqual(flow["subscription_update_confirm"]["items"][0]["price"],"price_fixture")
            p["_sync_customer_row"].assert_not_awaited()
        conn.execute.assert_not_awaited()

    async def test_portal_stale_or_unmapped_stripe_no_mutations(self):
        for missing,mapped in [(True,CUSTOMER),(False,"cus_foreign"),(False,None)]:
            gw=self.remote_gateway(); conn=FakeConn(); conn.fetchval.return_value=mapped
            if missing:gw.retrieve_subscription.side_effect=StripeGatewayError("stripe_http_404:fixture")
            pool=SimpleNamespace(acquire=lambda:self.acquire(conn))
            inp=SimpleNamespace(return_url="https://web.desifaces.ai/app/billing",target_plan_code="pro_yearly_v1",credit_reset_acknowledged=True)
            with patch.dict(p,self.portal_patches(conn,gw,"stripe",rail("stripe"),entitlement("stripe"),["stripe"])):
                with self.assertRaises(HTTPException) as got:
                    await p["create_billing_portal_session"](inp,auth=SimpleNamespace(user_id=USER),pool=pool)
                self.assertEqual(got.exception.status_code,409)
                p["_sync_customer_row"].assert_not_awaited()
            gw.create_billing_portal_session.assert_not_awaited()
            conn.execute.assert_not_awaited()


class Boundary(unittest.IsolatedAsyncioTestCase):
    def test_real_signature_verification(self):
        if args.source_dir:
            tree=ast.parse((args.source_dir/"stripe_gateway.py").read_text())
            selected=[n for n in tree.body if isinstance(n,ast.ClassDef)]
            ns={**globals(),"Mapping":dict,"settings":SimpleNamespace(DF_PAYMENT_WEBHOOK_TOLERANCE_SECONDS=300),
                "httpx":None}
            exec(compile(ast.Module(body=selected,type_ignores=[]),"<gateway>","exec"),ns)
            cls=ns["StripeGateway"]
            err=ns["StripeSignatureError"]
        else:
            cls=w["StripeGateway"]
            err=w["StripeSignatureError"]
        gw=cls()
        gw.webhook_secret="whsec_fixture"
        raw=b'{"id":"evt_fixture","livemode":true}'
        now=int(time.time())
        signature=hmac.new(gw.webhook_secret.encode(),str(now).encode()+b"."+raw,hashlib.sha256).hexdigest()
        self.assertEqual(gw.verify_webhook_signature(raw_body=raw,stripe_signature=f"t={now},v1={signature}")["id"],"evt_fixture")
        with self.assertRaises(err):
            gw.verify_webhook_signature(raw_body=raw,stripe_signature=f"t={now},v1="+("0"*64))
        with self.assertRaises(err):
            gw.verify_webhook_signature(raw_body=raw+b" ",stripe_signature=f"t={now},v1={signature}")
    async def test_live_portal_requires_separate_explicit_configurations(self):
        if args.source_dir:
            tree=ast.parse((args.source_dir/"stripe_gateway.py").read_text())
            selected=[n for n in tree.body if isinstance(n,ast.ClassDef)]
            ns={**globals(),"Mapping":dict,"settings":SimpleNamespace(),"httpx":None}
            exec(compile(ast.Module(body=selected,type_ignores=[]),"<gateway>","exec"),ns)
            cls,err=ns["StripeGateway"],ns["StripeGatewayError"]
        else:
            # Import the exception from its defining module; the webhook
            # route imports StripeSignatureError, not StripeGatewayError.
            gateway_module=importlib.import_module("app.services.gateways.stripe_gateway")
            cls,err=gateway_module.StripeGateway,gateway_module.StripeGatewayError
        gw=cls()
        gw.secret_key=SECRET
        gw._request=AsyncMock(return_value={"url":"https://billing.stripe.com/p/session/fixture"})
        flow={"type":"subscription_update_confirm"}
        with patch.dict(os.environ,{"DF_STRIPE_PORTAL_MANAGEMENT_CONFIG_ID":"","DF_STRIPE_PORTAL_PLAN_CHANGE_CONFIG_ID":""}):
            with self.assertRaises(err):
                await gw.create_billing_portal_session(customer_id=CUSTOMER,return_url="https://web.desifaces.ai/app/billing")
        gw._request.assert_not_awaited()
        with patch.dict(os.environ,{"DF_STRIPE_PORTAL_MANAGEMENT_CONFIG_ID":"bpc_management123","DF_STRIPE_PORTAL_PLAN_CHANGE_CONFIG_ID":"bpc_change456"}):
            await gw.create_billing_portal_session(customer_id=CUSTOMER,return_url="https://web.desifaces.ai/app/billing")
            self.assertEqual(gw._request.call_args.kwargs["form"]["configuration"],"bpc_management123")
            await gw.create_billing_portal_session(customer_id=CUSTOMER,return_url="https://web.desifaces.ai/app/billing",flow_data=flow)
            self.assertEqual(gw._request.call_args.kwargs["form"]["configuration"],"bpc_change456")
            gw.secret_key="sk_test_fixture"
            await gw.create_billing_portal_session(customer_id=CUSTOMER,return_url="https://dev-app.desifaces.ai/app/billing")
            self.assertEqual(gw._request.call_args.kwargs["form"]["configuration"],"bpc_management123")
            await gw.create_billing_portal_session(customer_id=CUSTOMER,return_url="https://dev-app.desifaces.ai/app/billing",flow_data=flow)
            self.assertEqual(gw._request.call_args.kwargs["form"]["configuration"],"bpc_change456")
            gw.secret_key=SECRET
            with self.assertRaises(err):
                await gw.create_billing_portal_session(customer_id=CUSTOMER,return_url="https://web.desifaces.ai/app/billing",flow_data={"type":"subscription_update"})
        with patch.dict(os.environ,{"DF_STRIPE_PORTAL_MANAGEMENT_CONFIG_ID":"bpc_same","DF_STRIPE_PORTAL_PLAN_CHANGE_CONFIG_ID":"bpc_same"}):
            with self.assertRaises(err):
                await gw.create_billing_portal_session(customer_id=CUSTOMER,return_url="https://web.desifaces.ai/app/billing")

    def test_paid_downgrade_cannot_enter_immediate_live_upgrade(self):
        guard=p["_assert_live_portal_upgrade"]
        guard(gateway(),"pro_monthly_v1","business_monthly_v1")
        guard(gateway(),"pro_monthly_v1","pro_yearly_v1")
        for old,new in [("business_monthly_v1","pro_monthly_v1"),("pro_yearly_v1","pro_monthly_v1"),("pro_monthly_v1","pro_monthly_v1")]:
            with self.assertRaises(HTTPException) as got:
                guard(gateway(),old,new)
            self.assertEqual(got.exception.status_code,409)

    def test_live_redirects(self):
        for bad in ["http://web.desifaces.ai/billing","https://web.desifaces.ai.evil/a",
                    "https://web.desifaces.ai@evil/a","https://evil/a","https://web.desifaces.ai\\@evil/a"]:
            with self.assertRaises(HTTPException):p["_check_live_redirect"](gateway(),bad)
        p["_check_live_redirect"](gateway(),"https://web.desifaces.ai/app/billing?session={CHECKOUT_SESSION_ID}")
    def test_account_scoped_idempotency(self):
        f=p["_scoped_stripe_idempotency"]
        self.assertEqual(f(USER,"wallet","same"),f(USER,"wallet","same"))
        self.assertNotEqual(f(USER,"wallet","same"),f(uuid4(),"wallet","same"))
        self.assertNotEqual(f(USER,"wallet","same"),f(USER,"subscription","same"))
    async def test_legacy_customer_not_replaced(self):
        gw=gateway()
        gw.retrieve_customer.side_effect=StripeGatewayError("stripe_http_404:fixture")
        with self.assertRaises(HTTPException) as got:
            await p["_validate_stripe_customer"](gw,CUSTOMER,USER)
        self.assertEqual(got.exception.status_code,409)
    async def test_valid_customer_and_foreign_customer(self):
        gw=gateway()
        await p["_validate_stripe_customer"](gw,CUSTOMER,USER)
        with self.assertRaises(HTTPException):
            await p["_validate_stripe_customer"](gw,CUSTOMER,uuid4())
    async def test_checkout_url_from_live_session_only(self):
        gw=gateway()
        self.assertTrue((await p["_verified_checkout_url"](gw,SESSION,USER,"payment")).startswith("https://"))
        for invalid in ["cs_test_fixture",SESSION]:
            gw.retrieve_checkout_session.return_value["status"]="complete"
            with self.assertRaises(HTTPException):
                await p["_verified_checkout_url"](gw,invalid,USER,"payment")
    async def test_existing_any_rail_blocks_new_subscription(self):
        for rail in ("stripe","apple_iap","google_play"):
            conn=FakeConn()
            conn.fetch.return_value=[{"gateway_provider":rail,"subscription_state":"active","entitlement_state":"active"}]
            with self.assertRaises(HTTPException) as got:
                await p["_assert_new_stripe_subscription_allowed"](conn,user_id=USER)
            self.assertEqual(got.exception.status_code,409)
    async def test_paid_wallet_binding_and_duplicate(self):
        conn=FakeConn(order())
        fulfill=AsyncMock(return_value={"credit_lot_id":str(uuid4()),"ledger_entry_id":str(uuid4())})
        with patch.dict(w,{"fulfill_wallet_topup_order":fulfill}):
            await w["_fulfill_wallet_topup"](conn,session=session())
            self.assertEqual(fulfill.await_count,1)
            conn.row["fulfillment_state"]="granted"
            self.assertIsNone(await w["_fulfill_wallet_topup"](conn,session=session()))
            self.assertEqual(fulfill.await_count,1)
    async def test_unpaid_wrong_amount_owner_or_session_do_not_grant(self):
        fulfill=AsyncMock()
        with patch.dict(w,{"fulfill_wallet_topup_order":fulfill}):
            for key,value in [("payment_status","unpaid"),("amount_subtotal",1),("amount_total",0),
                              ("customer","cus_wrong"),("client_reference_id",str(uuid4())),
                              ("id","cs_live_other"),("currency","inr")]:
                sess=session()
                sess[key]=value
                with self.assertRaises(RuntimeError,msg=key):
                    await w["_fulfill_wallet_topup"](FakeConn(order()),session=sess)
            fulfill.assert_not_awaited()
    async def test_subscription_actual_price_override(self):
        conn=FakeConn()
        conn.fetchrow.side_effect=[{"user_id":USER},{"user_id":USER,"plan_code":"pro_monthly_v1"}]
        conn.fetch.return_value=[{"plan_code":"business_monthly_v1"}]
        hydrated={"id":"sub_fixture","livemode":True,"customer":CUSTOMER,"status":"active",
          "metadata":{"df_user_id":str(USER),"df_plan_code":"pro_monthly_v1"},
          "items":{"data":[{"price":{"id":"price_fixture","currency":"usd"}}]},
          "latest_invoice":{"status":"paid"}}
        sync=AsyncMock()
        with patch.dict(w,{"_hydrate_subscription":AsyncMock(return_value=hydrated),
              "sync_subscription_and_entitlement":sync,
              "_reconcile_stripe_plan_credits_after_sync":AsyncMock()}):
            await w["_sync_hydrated_subscription_or_raise"](conn,gw=gateway(),subscription_id="sub_fixture",fallback_subscription=None)
            self.assertEqual(sync.call_args.kwargs["subscription"]["metadata"]["df_plan_code"],"business_monthly_v1")
    async def test_unpaid_upgrade_not_synced(self):
        conn=FakeConn()
        conn.fetchrow.side_effect=[{"user_id":USER},{"user_id":USER,"plan_code":"pro_monthly_v1"}]
        conn.fetch.return_value=[{"plan_code":"business_monthly_v1"}]
        hydrated={"id":"sub_fixture","livemode":True,"customer":CUSTOMER,"status":"active",
          "metadata":{"df_user_id":str(USER)},"items":{"data":[{"price":{"id":"price_fixture","currency":"usd"}}]},
          "latest_invoice":{"status":"open"}}
        sync=AsyncMock()
        with patch.dict(w,{"_hydrate_subscription":AsyncMock(return_value=hydrated),"sync_subscription_and_entitlement":sync}):
            with self.assertRaises(RuntimeError):
                await w["_sync_hydrated_subscription_or_raise"](conn,gw=gateway(),subscription_id="sub_fixture",fallback_subscription=None)
            sync.assert_not_awaited()
    async def test_webhook_unpaid_is_in_transaction_and_ignored(self):
        conn=FakeConn()
        @asynccontextmanager
        async def acquire(): yield conn
        req=SimpleNamespace(body=AsyncMock(return_value=b"{}"),headers={})
        obj=session();obj["payment_status"]="unpaid"
        gw=gateway();gw.verify_webhook_signature=lambda **kw:{"id":"evt_fixture","livemode":True,"type":"checkout.session.completed","data":{"object":obj}}
        async def mark(*a,**kw):
            self.assertTrue(conn.in_tx)
            self.assertEqual(kw["status"],"ignored")
        fulfill=AsyncMock()
        with patch.dict(w,{"StripeGateway":lambda:gw,"ensure_db_pool":AsyncMock(return_value=SimpleNamespace(acquire=acquire)),
             "_get_existing_event_status":AsyncMock(return_value=None),"_record_webhook_event":AsyncMock(return_value="received"),
             "_mark_webhook_status":mark,"_fulfill_wallet_topup":fulfill}):
            out=await w["stripe_webhook"](req,"fixture")
        self.assertTrue(out["ok"]);fulfill.assert_not_awaited()
    async def test_risk_basil_invoice_and_topup_graph(self):
        conn=FakeConn()
        conn.fetchval.side_effect=[1,1]
        gw=gateway()
        async def request(method,path,params=None):
            self.assertEqual(method,"GET")
            if path=="/v1/charges/ch_risk":
                return {"id":"ch_risk","livemode":True,"customer":CUSTOMER,"payment_intent":"pi_risk"}
            if path=="/v1/invoice_payments":
                self.assertEqual(params["payment[type]"],"payment_intent")
                self.assertEqual(params["payment[payment_intent]"],"pi_risk")
                self.assertEqual(params["status"],"paid")
                if "starting_after" not in params:
                    return {"data":[{"id":"inpay_1","invoice":"in_one","status":"paid"}],"has_more":True}
                self.assertEqual(params["starting_after"],"inpay_1")
                return {"data":[{"id":"inpay_2","invoice":"in_two","status":"paid"}],"has_more":False}
            if path.startswith("/v1/invoices/"):
                return {"id":path.split("/")[-1],"livemode":True,"customer":CUSTOMER,
                    "parent":{"type":"subscription_details","subscription_details":{"subscription":"sub_risk"}}}
            if path=="/v1/checkout/sessions":
                self.assertEqual(params["payment_intent"],"pi_risk")
                return {"data":[{"id":SESSION,"livemode":True,"mode":"payment","customer":CUSTOMER,
                    "payment_intent":"pi_risk"}],"has_more":False}
            raise AssertionError(path)
        gw._request=AsyncMock(side_effect=request)
        context=await w["_stripe_risk_context"](conn,gw=gw,event_type="charge.dispute.created",
            obj={"object":"dispute","charge":"ch_risk","payment_intent":None})
        self.assertEqual(context["subscription_ids"],["sub_risk"])
        self.assertEqual(context["checkout_session_ids"],[SESSION])
        self.assertEqual(context["matched_local_subscriptions"],1)
        self.assertEqual(context["matched_local_topups"],1)
        self.assertEqual(context["resolution"],"linked_local")
        conn.execute.assert_not_awaited()

    async def test_risk_wrong_mode_and_intent_rejected(self):
        conn=FakeConn()
        for charge in ({"id":"ch_risk","livemode":False,"payment_intent":"pi_risk"},
                       {"id":"ch_risk","livemode":True,"payment_intent":"pi_other"}):
            gw=gateway()
            gw._request=AsyncMock(return_value=charge)
            with self.assertRaises(RuntimeError):
                await w["_stripe_risk_context"](conn,gw=gw,event_type="charge.refunded",
                    obj={"object":"charge","id":"ch_risk","payment_intent":"pi_risk"})
            self.assertEqual(gw._request.await_count,1)
        conn.execute.assert_not_awaited()

    async def test_all_risk_events_durable_manual_review_without_financial_mutation(self):
        for event_type in w["STRIPE_RISK_REVIEW_EVENTS"]:
            for lookup_ok in (True,False):
                conn=FakeConn()
                @asynccontextmanager
                async def acquire(): yield conn
                req=SimpleNamespace(body=AsyncMock(return_value=b"{}"),headers={})
                gw=gateway()
                gw.verify_webhook_signature=lambda **kw:{"id":"evt_risk","livemode":True,
                    "type":event_type,"data":{"object":{}}}
                mark=AsyncMock()
                record=AsyncMock(return_value="received")
                resolve=AsyncMock(return_value={"resolution":"linked_local"}) if lookup_ok else AsyncMock(side_effect=RuntimeError("provider unavailable"))
                fulfill=AsyncMock();sync=AsyncMock();notify=AsyncMock()
                with patch.dict(w,{"StripeGateway":lambda:gw,"ensure_db_pool":AsyncMock(return_value=SimpleNamespace(acquire=acquire)),
                    "_get_existing_event_status":AsyncMock(return_value=None),"_record_webhook_event":record,
                    "_mark_webhook_status":mark,"_stripe_risk_context":resolve,"_fulfill_wallet_topup":fulfill,
                    "_sync_hydrated_subscription_or_raise":sync,"_emit_notification_best_effort":notify}):
                    with self.assertLogs(w["logger"],level="WARNING") as log:
                        self.assertTrue((await w["stripe_webhook"](req,"fixture"))["ok"])
                self.assertIn("STRIPE_RISK_REVIEW_REQUIRED",log.output[0])
                self.assertIn("linked_local" if lookup_ok else "unresolved_review",log.output[0])
                record.assert_awaited_once()
                mark.assert_awaited_once_with(conn,event_id="evt_risk",status="processed",
                    failure_reason="stripe_risk_review_required")
                fulfill.assert_not_awaited();sync.assert_not_awaited();notify.assert_not_awaited()
                conn.execute.assert_not_awaited()

    async def test_risk_duplicate_does_not_repeat_review(self):
        conn=FakeConn()
        @asynccontextmanager
        async def acquire(): yield conn
        req=SimpleNamespace(body=AsyncMock(return_value=b"{}"),headers={})
        gw=gateway()
        gw.verify_webhook_signature=lambda **kw:{"id":"evt_risk","livemode":True,"type":"charge.refunded"}
        resolve=AsyncMock();record=AsyncMock()
        with patch.dict(w,{"StripeGateway":lambda:gw,"ensure_db_pool":AsyncMock(return_value=SimpleNamespace(acquire=acquire)),
            "_get_existing_event_status":AsyncMock(return_value="processed"),"_stripe_risk_context":resolve,
            "_record_webhook_event":record}):
            self.assertTrue((await w["stripe_webhook"](req,"fixture"))["duplicate"])
        resolve.assert_not_awaited();record.assert_not_awaited()

    async def test_wrong_mode_rejected_before_db(self):
        req=SimpleNamespace(body=AsyncMock(return_value=b"{}"),headers={})
        gw=gateway();gw.verify_webhook_signature=lambda **kw:{"id":"evt_fixture","livemode":False}
        pool=AsyncMock()
        with patch.dict(w,{"StripeGateway":lambda:gw,"ensure_db_pool":pool}):
            with self.assertRaises(HTTPException):
                await w["stripe_webhook"](req,"fixture")
        pool.assert_not_awaited()

if __name__=="__main__":
    unittest.main(argv=["tests",*rest])
