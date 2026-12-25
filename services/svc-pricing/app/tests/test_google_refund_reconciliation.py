"""Google-only refund regressions with mocked DB and provider; no purchases."""
from __future__ import annotations
import base64
import json
import os
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch
from uuid import UUID
from fastapi import HTTPException
from app.services import google_refund_reconciliation as refund
from app.services import google_play_iap_service as svc

UID = UUID("11111111-1111-4111-8111-111111111111")
OTHER = UUID("22222222-2222-4222-8222-222222222222")
OID = UUID("33333333-3333-4333-8333-333333333333")
LID = UUID("44444444-4444-4444-8444-444444444444")
PID = UUID("55555555-5555-4555-8555-555555555555")
PACKAGE = "ai.desifaces.app"
SKU = PACKAGE + ".credits.5000"
SUB = PACKAGE + ".pro.monthly"
TOKEN = "disposable-test-token"
HASH = svc.sha256_hex(TOKEN)
ORDER = "GPA.test.synthetic.0001"
ENV = dict(DF_GOOGLE_PLAY_IAP_ENABLE="true", GOOGLE_PLAY_VALIDATE_PURCHASES="true",
           GOOGLE_PLAY_VERIFICATION_MODE="google_api", DF_GOOGLE_PLAY_IAP_DEPLOYMENT_ENV="development",
           GOOGLE_PLAY_PACKAGE_NAME=PACKAGE)
PRODUCT = dict(purchaseType=0, purchaseState=1, quantity=1, productId=SKU,
               orderId=ORDER, obfuscatedExternalAccountId=str(UID))

def fake_conn(*, remaining=5000, reserved=0, reversed=False, provider="google_play"):
    c = AsyncMock()
    state = "reversed" if reversed else "granted"
    meta = dict(order_id=ORDER, google_product_id=SKU, purchase_token_hash=HASH,
                package_name=PACKAGE)
    purchase = dict(id=PID, order_id=ORDER, fulfillment_state=state,
                    raw_purchase_json={"purchase_environment": "Sandbox"})
    order = dict(id=OID, payment_state="refunded" if reversed else "succeeded",
                 fulfillment_state=state, credits_to_grant=5000, currency="USD", metadata_json=meta)
    lot = dict(id=LID, granted_amount=5000, remaining_amount=remaining, reserved_amount=reserved,
               status="active", metadata_json={"provider": provider, "wallet_order_id": str(OID)})
    async def row(sql,*a):
        if "google_play_iap_purchases" in sql: return purchase
        if "payment_wallet_orders" in sql: return order
        if "pricing_credit_accounts" in sql: return {"user_id":UID}
        raise AssertionError(sql)
    async def rows(sql,*a):
        if "pricing_credit_lots" in sql: return [lot]
        raise AssertionError(sql)
    async def val(sql,*a):
        if "select credits_delta" in sql: return 5000
        if "google_wallet_refund:" + str(OID) in a: return reversed
        if "select exists" in sql: return False
        raise AssertionError(sql)
    c.fetchrow.side_effect = row
    c.fetch.side_effect = rows
    c.fetchval.side_effect = val
    return c, purchase, order, lot

def notification(detail, *, one_time=False):
    key = "oneTimeProductNotification" if one_time else "voidedPurchaseNotification"
    return svc.GoogleNotificationIn(subscription="projects/test/subscriptions/test",
        message={"messageId":"disposable-message","data":base64.b64encode(json.dumps({
            "packageName":PACKAGE, key:detail}).encode()).decode()})

class RefundTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.env = patch.dict(os.environ, ENV)
        self.env.start()
        self.addCleanup(self.env.stop)
        self.ledger = AsyncMock()
        self.cache = AsyncMock()
        for name, mock in (("_ledger_event", self.ledger), ("sync_credit_account_from_lots", self.cache)):
            p = patch.object(refund, name, mock); p.start(); self.addCleanup(p.stop)

    async def reconcile(self, c, *, verified=None, expected=ORDER, deployment="development"):
        return await refund.reconcile_canceled_google_product(
            c, package_name=PACKAGE, sku=SKU, token_hash=HASH, expected_order_id=expected,
            verified=verified if verified is not None else dict(PRODUCT),
            deployment=deployment, user_id=UID)

    def updates(self,c):
        return [(a.args[0],a.args[1:]) for a in c.execute.await_args_list if "update public." in a.args[0]]

    async def test_full_unused_refund(self):
        c,*_=fake_conn()
        result=await self.reconcile(c)
        self.assertEqual(result["reversed_unspent_credits"],5000)
        self.assertFalse(result["manual_review_required"])
        self.assertEqual([args[0] for _,args in self.updates(c)],[LID,OID,PID])
        self.assertEqual(self.ledger.await_args.kwargs["credits_delta"],-5000)
        self.assertEqual(self.ledger.await_args.kwargs["idempotency_key"],"google_wallet_refund:"+str(OID))
        self.cache.assert_awaited_once_with(c,user_id=UID)

    async def test_partly_used_does_not_create_debt_or_revoke_other_lot(self):
        c,*_=fake_conn(remaining=3700)
        result=await self.reconcile(c)
        self.assertEqual(result["already_used_credits"],1300)
        self.assertTrue(result["manual_review_required"])
        self.assertEqual(self.ledger.await_args.kwargs["credits_delta"],-3700)
        self.assertEqual([args[0] for _,args in self.updates(c)],[LID,OID,PID])

    async def test_fully_used_has_audit_but_no_debit(self):
        c,*_=fake_conn(remaining=0)
        result=await self.reconcile(c)
        self.assertEqual(result["already_used_credits"],5000)
        self.assertEqual(self.ledger.await_args.kwargs["credits_delta"],0)

    async def test_replay_same_token_no_second_reversal(self):
        c,*_=fake_conn(reversed=True,remaining=0)
        self.assertEqual(await self.reconcile(c),{"action":"already_reversed"})
        self.assertFalse(self.updates(c))
        self.ledger.assert_not_awaited()
        self.cache.assert_not_awaited()

    async def test_active_reservation_refund_retry_changes_nothing(self):
        c,*_=fake_conn(remaining=4000,reserved=1200)
        with self.assertRaises(HTTPException) as ctx: await self.reconcile(c)
        self.assertEqual(ctx.exception.detail,"google_refund_active_reservation_retry")
        self.assertFalse(self.updates(c))
        self.ledger.assert_not_awaited()

    async def test_wrong_provider_lot_refund_rejected(self):
        c,*_=fake_conn(provider="stripe")
        with self.assertRaises(HTTPException): await self.reconcile(c)
        self.assertFalse(self.updates(c))

    async def test_provider_auth_and_quantity_and_order_mismatch(self):
        for payload in (dict(PRODUCT, purchaseState=0), dict(PRODUCT,quantity=2),
                        dict(PRODUCT,productId="wrong"),dict(PRODUCT,orderId="wrong"),
                        dict(PRODUCT,obfuscatedExternalAccountId=str(OTHER))):
            c,*_=fake_conn()
            with self.assertRaises(HTTPException): await self.reconcile(c,verified=payload)
            self.assertFalse(c.mock_calls)
        c,*_=fake_conn()
        with self.assertRaises(HTTPException): await self.reconcile(c,deployment="production")
        self.assertFalse(c.mock_calls)

    async def test_wrong_local_order_or_environment_never_mutates(self):
        c, purchase,*_=fake_conn()
        purchase["order_id"]="wrong"
        with self.assertRaises(HTTPException): await self.reconcile(c)
        self.assertFalse(self.updates(c))
        c,purchase,*_=fake_conn()
        purchase["raw_purchase_json"]={"purchase_environment":"Production"}
        with self.assertRaises(HTTPException): await self.reconcile(c)
        self.assertFalse(self.updates(c))

    async def test_reversed_order_cannot_be_granted_again(self):
        c=AsyncMock(); c.fetchval.return_value=True
        with self.assertRaises(HTTPException) as ctx:
            await refund.require_not_reversed(c,package_name=PACKAGE,sku=SKU,token_hash=HASH)
        self.assertEqual(ctx.exception.detail,"google_purchase_already_reversed")

    async def test_voided_full_credit_notification_dispatch(self):
        c=AsyncMock()
        event = notification(dict(purchaseToken=TOKEN, orderId=ORDER, productType=2, refundType=1))
        with patch.object(svc,"verify_google_pubsub_push",new=AsyncMock()), \
             patch.object(svc,"lookup_google_refund_purchase",new=AsyncMock(return_value={"user_id":UID,"google_product_id":SKU})), \
             patch.object(svc,"fetch_product_from_google_api",new=AsyncMock(return_value=PRODUCT)), \
             patch.object(svc,"reconcile_canceled_google_product",new=AsyncMock(return_value={"action":"reversed"})) as reconcile, \
             patch.object(svc,"record_google_notification_event",new=AsyncMock(return_value=True)) as audit:
            out=await svc.process_notification(c,payload=event,authorization="Bearer test")
            self.assertEqual(out.processing_status,"processed")
            self.assertEqual(reconcile.await_args.kwargs["expected_order_id"],ORDER)
            self.assertEqual(audit.await_args.kwargs["decoded_payload_json"]["refund_reconciliation"]["action"],"reversed")
            self.assertNotIn(TOKEN,json.dumps(audit.await_args.kwargs["decoded_payload_json"]))

    async def test_partial_multi_quantity_voided_is_fail_closed(self):
        c=AsyncMock()
        event=notification(dict(purchaseToken=TOKEN,orderId=ORDER,productType=2,refundType=2))
        with patch.object(svc,"verify_google_pubsub_push",new=AsyncMock()):
            with self.assertRaises(HTTPException): await svc.process_notification(c,payload=event,authorization="Bearer test")
        self.assertFalse(c.mock_calls)

    async def test_one_time_canceled_notification_dispatch(self):
        c=AsyncMock()
        event=notification(dict(purchaseToken=TOKEN,sku=SKU,notificationType=2),one_time=True)
        with patch.object(svc,"verify_google_pubsub_push",new=AsyncMock()), \
             patch.object(svc,"find_purchase_user_id",new=AsyncMock(return_value=UID)), \
             patch.object(svc,"fetch_product_from_google_api",new=AsyncMock(return_value=PRODUCT)), \
             patch.object(svc,"reconcile_canceled_google_product",new=AsyncMock(return_value={"action":"reversed"})) as reconcile, \
             patch.object(svc,"record_google_notification_event",new=AsyncMock(return_value=True)):
            await svc.process_notification(c,payload=event,authorization="Bearer test")
            reconcile.assert_awaited_once()

    async def test_old_subscription_order_refund_does_not_downgrade(self):
        now=datetime.now(timezone.utc)
        verified=dict(testPurchase={},externalAccountIdentifiers={"obfuscatedExternalAccountId":str(UID)},
            subscriptionState="SUBSCRIPTION_STATE_ACTIVE",startTime=(now-timedelta(days=1)).isoformat(),
            lineItems=[dict(productId=SUB,offerDetails={"basePlanId":"monthly"},
                   latestSuccessfulOrderId="GPA.new.synthetic",expiryTime=(now+timedelta(days=30)).isoformat())])
        event=notification(dict(purchaseToken=TOKEN,orderId=ORDER,productType=1,refundType=1))
        local=dict(user_id=UID,google_product_id=SUB,raw_purchase_json={"purchase_environment":"Sandbox"})
        with patch.object(svc,"verify_google_pubsub_push",new=AsyncMock()), \
             patch.object(svc,"lookup_google_refund_purchase",new=AsyncMock(return_value=local)), \
             patch.object(svc,"fetch_subscription_from_google_api",new=AsyncMock(return_value=verified)), \
             patch.object(svc,"confirm_subscription_purchase",new=AsyncMock()) as confirm, \
             patch.object(svc,"record_google_notification_event",new=AsyncMock(return_value=True)) as audit:
            await svc.process_notification(AsyncMock(),payload=event,authorization="Bearer test")
            confirm.assert_not_awaited()
            self.assertTrue(audit.await_args.kwargs["decoded_payload_json"]["refund_reconciliation"]["manual_review_required"])
            verified["subscriptionState"]="SUBSCRIPTION_STATE_EXPIRED"
            await svc.process_notification(AsyncMock(),payload=event,authorization="Bearer test")
            confirm.assert_awaited_once()

if __name__ == "__main__": unittest.main()
