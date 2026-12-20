"""Trust-boundary regressions. No Google provider calls."""
import ast
import os
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch
from uuid import UUID
from datetime import datetime,timezone,timedelta
from fastapi import HTTPException
from app.services import google_verified_purchase as gate
from app.services import google_play_iap_service as svc
from app.repo import google_play_iap_repo as repo

UID=UUID("11111111-1111-4111-8111-111111111111")
OTHER=UUID("22222222-2222-4222-8222-222222222222")
SKU="ai.desifaces.credits.5000"
SUB="ai.desifaces.pro.monthly"
ENV=dict(DF_GOOGLE_PLAY_IAP_ENABLE="true",GOOGLE_PLAY_VALIDATE_PURCHASES="true",
         GOOGLE_PLAY_VERIFICATION_MODE="google_api",DF_GOOGLE_PLAY_IAP_DEPLOYMENT_ENV="development",
         GOOGLE_PLAY_PACKAGE_NAME="ai.desifaces.app")
PRODUCT=dict(purchaseType=0,purchaseState=0,quantity=1,productId=SKU,obfuscatedExternalAccountId=str(UID))
def subscription(state="SUBSCRIPTION_STATE_ACTIVE"):
    return dict(testPurchase={}, externalAccountIdentifiers={"obfuscatedExternalAccountId":str(UID)},
                subscriptionState=state,startTime=(datetime.now(timezone.utc)-timedelta(days=1)).isoformat(),
                lineItems=[dict(productId=SUB,offerDetails={"basePlanId":"monthly"},
                                expiryTime=(datetime.now(timezone.utc)+timedelta(days=1)).isoformat())])

class Boundary(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.env=patch.dict(os.environ,ENV); self.env.start(); self.addCleanup(self.env.stop)
    def test_explicit_google_api_environment(self):
        self.assertEqual(gate.google_verified_environment(validate=True,mode="google_api"),"development")
        with self.assertRaises(HTTPException):
            gate.google_verified_environment(validate=False,mode="payload_only")
        with patch.dict(os.environ,{"DF_GOOGLE_PLAY_IAP_DEPLOYMENT_ENV":""}),self.assertRaises(HTTPException):
            svc.require_google_play_iap_enabled()
    def test_provider_test_markers(self):
        for kind,body in (("consumable",PRODUCT),("subscription",subscription())):
            self.assertEqual(gate.require_purchase_environment(body,kind=kind,deployment="development"),"Sandbox")
            with self.assertRaises(HTTPException):
                gate.require_purchase_environment(body,kind=kind,deployment="production")
            real=dict(body); real.pop("purchaseType" if kind=="consumable" else "testPurchase")
            with self.assertRaises(HTTPException):
                gate.require_purchase_environment(real,kind=kind,deployment="development")
    def test_account_product_quantity_binding(self):
        gate.require_purchase_owner(PRODUCT,kind="consumable",user_id=UID)
        for value in (None,str(OTHER)):
            with self.assertRaises(HTTPException):
                gate.require_purchase_owner(dict(PRODUCT,obfuscatedExternalAccountId=value),kind="consumable",user_id=UID)
        for body in (dict(PRODUCT,quantity=2),dict(PRODUCT,productId="wrong"),dict(PRODUCT,purchaseState=2)):
            with self.assertRaises(HTTPException): gate.require_consumable_product(body,expected_product=SKU)
        with self.assertRaises(HTTPException):
            gate.require_subscription_product(subscription(),expected_product=SUB,expected_plan="yearly")
    def test_canceled_keeps_access_until_expiry(self):
        data=subscription("SUBSCRIPTION_STATE_CANCELED")
        state=svc.derive_subscription_state(data)
        self.assertEqual(state["entitlement_state"],"active")
        self.assertTrue(state["cancel_at_period_end"])
        data["lineItems"][0]["expiryTime"]=(datetime.now(timezone.utc)-timedelta(seconds=1)).isoformat()
        self.assertTrue(svc.derive_subscription_state(data)["revert_to_free"])
        with self.assertRaises(HTTPException): svc.derive_subscription_state({})
        with self.assertRaises(HTTPException): svc.derive_subscription_state(subscription("SUBSCRIPTION_STATE_PENDING"))
    async def test_other_provider_and_token_conflict(self):
        c=AsyncMock(); c.fetchval.return_value=True
        with self.assertRaises(HTTPException):
            await gate.require_google_subscription_authority(c,user_id=UID)
        with self.assertRaises(HTTPException):
            await gate.require_token_owner(c,user_id=UID,package_name="ai.desifaces.app",product_id=SKU,
                                          kind="consumable",token_hash="f"*64)
    async def test_invalid_product_stops_before_database(self):
        c=AsyncMock()
        inp=svc.GoogleCreditsConfirmIn(product_id=SKU,purchase_token="disposable")
        with patch.object(svc,"fetch_product_from_google_api",new=AsyncMock(return_value=dict(PRODUCT,purchaseType=1))),self.assertRaises(HTTPException):
            await svc.confirm_credit_purchase(c,user_id=UID,auth_country_code="US",payload=inp)
        self.assertEqual(c.mock_calls,[])
    async def test_wrong_subscription_owner_stops_before_database(self):
        c=AsyncMock()
        inp=svc.GoogleSubscriptionConfirmIn(product_id=SUB,purchase_token="disposable")
        with patch.object(svc,"fetch_subscription_from_google_api",new=AsyncMock(return_value=subscription())),self.assertRaises(HTTPException):
            await svc.confirm_subscription_purchase(c,user_id=OTHER,auth_country_code="US",payload=inp)
        self.assertEqual(c.mock_calls,[])
    async def test_rtdn_without_config_or_bearer_denied(self):
        c=AsyncMock()
        with patch.dict(os.environ,dict(DF_GOOGLE_PLAY_RTDN_PUSH_AUDIENCE="",DF_GOOGLE_PLAY_RTDN_PUSH_SERVICE_ACCOUNT="",DF_GOOGLE_PLAY_RTDN_SUBSCRIPTION="")),self.assertRaises(HTTPException):
            await svc.process_notification(c,payload=svc.GoogleNotificationIn())
        self.assertEqual(c.mock_calls,[])
    def test_provider_finalization_not_inside_transaction(self):
        route=Path(svc.__file__).parents[1]/"api/routes/payments.py"
        tree=ast.parse(route.read_text())
        for name,call in (("confirm_google_credits","finalize_committed_google_credits"),
                          ("confirm_google_subscription","finalize_committed_google_subscription")):
            f=next(x for x in tree.body if isinstance(x,ast.AsyncFunctionDef) and x.name==name)
            self.assertIsInstance(f.body[-1],ast.Return)
            self.assertEqual(f.body[-1].value.value.func.id,call)
        for name in ("confirm_subscription_purchase","confirm_credit_purchase","process_notification"):
            t=ast.parse(Path(svc.__file__).read_text())
            f=next(x for x in t.body if isinstance(x,ast.AsyncFunctionDef) and x.name==name)
            calls={x.func.id for x in ast.walk(f) if isinstance(x,ast.Call) and isinstance(x.func,ast.Name)}
            self.assertFalse(calls & {"consume_product_best_effort","acknowledge_subscription_best_effort","acknowledge_product_best_effort"})
    def test_google_cycle_is_expiry_based_and_single_writer(self):
        start=datetime(2026,12,20,tzinfo=timezone.utc)
        end=start+timedelta(days=30)
        self.assertEqual(svc.google_cycle_key(interval_code="monthly",period_start=start,period_end=end),
                         "2027-01-19T00:00:00Z")
        self.assertNotEqual(svc.google_cycle_key(interval_code="monthly",period_start=start,period_end=end),
                            svc.google_cycle_key(interval_code="monthly",period_start=start,period_end=end+timedelta(minutes=5)))
        route=Path(svc.__file__).parents[1]/"api/routes/payments.py"
        tree=ast.parse(route.read_text())
        from app.services import apple_iap_service as apple_svc
        self.assertEqual(apple_svc.apple_cycle_key(interval_code="monthly",period_start=start,period_end=end),
                         "2027-01-19T00:00:00Z")
        self.assertNotEqual(apple_svc.apple_cycle_key(interval_code="monthly",period_start=start,period_end=end),
                            apple_svc.apple_cycle_key(interval_code="monthly",period_start=start,period_end=end+timedelta(minutes=5)))
        for provider in ("google","apple"):
            fn=next(x for x in tree.body if isinstance(x,ast.AsyncFunctionDef) and x.name==f"confirm_{provider}_subscription")
            calls=[x.func.id for x in ast.walk(fn) if isinstance(x,ast.Call) and isinstance(x.func,ast.Name)]
            self.assertNotIn("_sync_subscription_cycle_credits",calls)
            self.assertEqual(calls.count(f"{provider}_confirm_subscription_purchase"),1)
        apple_tree=ast.parse(Path(apple_svc.__file__).read_text())
        apple_confirm=next(x for x in apple_tree.body if isinstance(x,ast.AsyncFunctionDef) and x.name=="confirm_subscription_purchase")
        calls=[x.func.id for x in ast.walk(apple_confirm) if isinstance(x,ast.Call) and isinstance(x.func,ast.Name)]
        self.assertEqual(calls.count("reconcile_included_plan_credits"),1)
    def test_upserts_cannot_change_owner(self):
        src=Path(repo.__file__).read_text()
        self.assertNotRegex(src,r"(?m)^\s*user_id = excluded\.user_id,")
        self.assertIn("public.google_play_iap_purchases.user_id = excluded.user_id",src)
        self.assertIn("public.payment_plan_subscriptions.user_id = excluded.user_id",src)

if __name__=="__main__": unittest.main()
