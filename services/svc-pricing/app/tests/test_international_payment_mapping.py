"""No network, no real receipts, no database: test exact application functions."""
import os
import unittest
from datetime import datetime, timezone, timedelta
from unittest.mock import AsyncMock, patch
from uuid import UUID
from fastapi import HTTPException
from app.services import apple_iap_service as apple
from app.repo import apple_iap_repo as ar
from app.repo import google_play_iap_repo as gr
from app.schemas.apple_iap import AppleCreditsConfirmIn, AppleSubscriptionConfirmIn, AppleNotificationIn

UID = UUID("11111111-1111-4111-8111-111111111111")
PACK = "ai.desifaces.credits.15000"
SUB = "ai.desifaces.pro.monthly"
REGIONS = (
    ("IND", "IN", "INR", 9900000, "INR"),
    ("USA", "US", "USD", 99990, "USD"),
    ("DEU", "DE", "EUR", 119990, "USD"),
    ("GBR", "GB", "GBP", 99990, "USD"),
    ("CAN", "CA", "CAD", 139990, "USD"),
    ("AUS", "AU", "AUD", 149990, "USD"),
    ("JPN", "JP", "JPY", 15000000, "USD"),
    ("KWT", "KW", "KWD", 30990, "USD"),
)
ENV = {"DF_APPLE_IAP_ENABLE":"true", "DF_APPLE_IAP_DEPLOYMENT_ENV":"production",
       "DF_APPLE_IAP_VERIFICATION_MODE":"signed_production"}


def apple_fixture_rows(sku, typ, *, global_row=False, regional_row=False):
    rows = {(sku, typ, "INR", "IN"): {"internal_pack_code":"india_pack", "credits":15000},
            (sku, typ, "USD", "US"): {"internal_pack_code":"us_pack", "credits":15000}}
    if global_row:
        rows[sku,typ,"USD",""] = {"internal_pack_code":"global_pack", "credits":15000}
    if regional_row:
        rows[sku,typ,"USD","GB"] = {"internal_pack_code":"gb_pack", "credits":15000}
    conn = AsyncMock()
    async def fetch(sql, prod, kind, *args):
        if "currency = 'USD'" in sql:
            key=prod,kind,"USD","US"
        else:
            key=prod,kind,args[0],args[1] if len(args)>1 else ""
        return rows.get(key)
    conn.fetchrow.side_effect=fetch
    return conn


class InternationalApple(unittest.IsolatedAsyncioTestCase):
    def test_signed_region_and_actual_payment_are_distinct(self):
        for storefront,country,actual,price,base in REGIONS:
            with self.subTest(storefront=storefront):
                ctx=apple.apple_payment_catalog_context(
                    {"storefront":storefront,"currency":actual,"price":price},
                    "IN" if country!="IN" else "US","US")
                self.assertEqual(ctx["country_code"],country)
                self.assertEqual(ctx["catalog_currency"],base)
                self.assertEqual(apple.apple_payment_money_metadata(ctx),
                                 {"catalog_currency":base,"store_currency":actual,"store_price_milliunits":price})
    def test_iso_country_data_and_canonical_rule(self):
        self.assertEqual(len(apple._APPLE_STOREFRONT_COUNTRIES),249)
        self.assertEqual(len(set(apple._APPLE_STOREFRONT_COUNTRIES.values())),249)
        for storefront,country in apple._APPLE_STOREFRONT_COUNTRIES.items():
            ctx=apple.apple_payment_catalog_context({"storefront":storefront},None,None)
            self.assertEqual(ctx["country_code"],country)
            self.assertEqual(ctx["catalog_currency"],"INR" if country=="IN" else "USD")
            self.assertIsNone(ctx["store_currency"])
    def test_legacy_us_inr_receipts_keep_mapping(self):
        for country,ccy in [("IN","INR"),("US","USD")]:
            ctx=apple.apple_payment_catalog_context({"currency":ccy},country,country)
            self.assertEqual(ctx["catalog_currency"],ccy)
            self.assertFalse(ctx["allow_us_base_fallback"])
        # Old confirmations without a signed currency used the authenticated country.
        ctx=apple.apple_payment_catalog_context({}, "US", "IN")
        self.assertEqual(ctx["catalog_currency"], "INR")
        self.assertFalse(ctx["allow_us_base_fallback"])
    def test_missing_or_unknown_verified_storefront_fail_closed_for_foreign(self):
        for txn in [{"currency":"GBP"},{"storefront":"ZZZ","currency":"USD"}]:
            with self.assertRaises(HTTPException):
                apple.apple_payment_catalog_context(txn,"US","US")
    async def test_credit_and_subscription_mapping_all_regions(self):
        for sku,typ in [(PACK,"consumable"),(SUB,"subscription")]:
            for storefront,country,actual,price,base in REGIONS:
                with self.subTest(sku=sku,storefront=storefront):
                    ctx=apple.apple_payment_catalog_context({"storefront":storefront,"currency":actual,"price":price},None,None)
                    conn=apple_fixture_rows(sku,typ)
                    with patch.object(ar,"table_exists",new=AsyncMock(return_value=True)):
                        row=await ar.resolve_apple_product_mapping(conn,apple_product_id=sku,expected_product_type=typ,
                             currency=ctx["catalog_currency"],country_code=ctx["country_code"],
                             allow_us_base_fallback=ctx["allow_us_base_fallback"])
                    self.assertEqual(row["internal_pack_code"],"india_pack" if country=="IN" else "us_pack")
    async def test_exact_and_global_mappings_precede_us(self):
        for global_row,regional_row,expected in [(True,True,"gb_pack"),(True,False,"global_pack"),(False,False,"us_pack")]:
            conn=apple_fixture_rows(PACK,"consumable",global_row=global_row,regional_row=regional_row)
            with patch.object(ar,"table_exists",new=AsyncMock(return_value=True)):
                row=await ar.resolve_apple_product_mapping(conn,apple_product_id=PACK,expected_product_type="consumable",
                      currency="USD",country_code="GB",allow_us_base_fallback=True)
            self.assertEqual(row["internal_pack_code"],expected)
    async def test_no_fallback_for_india_wrong_sku_type_or_legacy(self):
        conn=apple_fixture_rows(PACK,"consumable")
        probes=[("unknown","consumable","USD","GB",True),
                (PACK,"subscription","USD","GB",True),
                (PACK,"consumable","USD","IN",True),
                (PACK,"consumable","USD","GB",False)]
        with patch.object(ar,"table_exists",new=AsyncMock(return_value=True)):
            for sku,typ,ccy,cc,allow in probes:
                with self.assertRaisesRegex(LookupError,"apple_product_not_mapped"):
                    await ar.resolve_apple_product_mapping(conn,apple_product_id=sku,expected_product_type=typ,
                         currency=ccy,country_code=cc,allow_us_base_fallback=allow)
    async def test_actual_confirm_credit_uses_catalog_mapping_and_preserves_store_evidence(self):
        txn={"transactionId":"123456789123","originalTransactionId":"123456789123","appAccountToken":str(UID),
             "productId":PACK,"type":"Consumable","bundleId":"ai.desifaces.app","quantity":1,
             "environment":"Production","storefront":"GBR","currency":"GBP","price":99990}
        payload=AppleCreditsConfirmIn(apple_product_id=PACK,signed_transaction_info="mock",country_code="IN")
        mapping=AsyncMock(return_value={"internal_pack_code":"us_pack"})
        audit=AsyncMock(side_effect=HTTPException(409,"stop-before-write"))
        with patch.dict(os.environ,ENV), patch.object(apple,"verified_apple_payload",new=AsyncMock(return_value=txn)), \
             patch.object(apple,"resolve_apple_product_mapping",new=mapping), patch.object(apple,"upsert_apple_transaction_audit",new=audit):
            with self.assertRaisesRegex(HTTPException,"stop-before-write"):
                await apple.confirm_credit_purchase(AsyncMock(),user_id=UID,auth_country_code="IN",payload=payload)
        self.assertEqual(mapping.call_args.kwargs["currency"],"USD")
        self.assertEqual(mapping.call_args.kwargs["country_code"],"GB")
        self.assertEqual(audit.call_args.kwargs["currency"],"GBP")
        self.assertEqual(audit.call_args.kwargs["raw_decoded_json"]["transaction"]["price"],99990)
    async def test_actual_subscription_and_notification_mapping_consistent(self):
        now=datetime.now(timezone.utc)
        txn={"transactionId":"123456789123","originalTransactionId":"123456789123","appAccountToken":str(UID),
             "productId":SUB,"type":"Auto-Renewable Subscription","bundleId":"ai.desifaces.app",
             "environment":"Production","storefront":"DEU","currency":"EUR","price":28990,
             "purchaseDate":int(now.timestamp()*1000),"expiresDate":int((now+timedelta(days=30)).timestamp()*1000)}
        req=AppleSubscriptionConfirmIn(apple_product_id=SUB,signed_transaction_info="mock",country_code="IN")
        notification={"notificationUUID":str(UID),"notificationType":"DID_RENEW","data":{"signedTransactionInfo":"txn"}}
        async def verified(token,kind):
            return notification if kind=="notification" else txn
        mapper=AsyncMock(side_effect=HTTPException(409,"stop-before-write"))
        with patch.dict(os.environ,ENV), patch.object(apple,"verified_apple_payload",new=AsyncMock(side_effect=verified)), \
             patch.object(apple,"_guard_apple_subscription_authority",new=AsyncMock(return_value=True)), \
             patch.object(apple,"resolve_apple_product_mapping",new=mapper), \
             patch.object(apple,"record_apple_notification_event",new=AsyncMock(return_value=True)):
            with self.assertRaisesRegex(HTTPException,"stop-before-write"):
                await apple.confirm_subscription_purchase(AsyncMock(),user_id=UID,auth_country_code="IN",payload=req)
            with self.assertRaisesRegex(HTTPException,"stop-before-write"):
                await apple.process_notification(AsyncMock(),payload=AppleNotificationIn(signedPayload="mock"))
        self.assertEqual(mapper.await_count,2)
        for call in mapper.call_args_list:
            self.assertEqual(call.kwargs["currency"],"USD")
            self.assertEqual(call.kwargs["country_code"],"DE")
            self.assertTrue(call.kwargs["allow_us_base_fallback"])


class InternationalGoogle(unittest.IsolatedAsyncioTestCase):
    async def test_verified_foreign_fallback_keeps_exact_sku_type_base_plan(self):
        for sku,typ,plan in [(PACK,"consumable",""),(SUB,"subscription","monthly")]:
            conn=AsyncMock()
            async def fetch(sql,*args):
                if "currency = 'USD'" in sql:
                    if args==(sku,typ,plan): return {"internal_pack_code":"us_pack"}
                return None
            conn.fetchrow.side_effect=fetch
            with patch.object(gr,"table_exists",new=AsyncMock(return_value=True)):
                for region in ["GB","DE","CA","AU","JP","KW"]:
                    row=await gr.resolve_google_product_mapping(conn,google_product_id=sku,
                        expected_product_type=typ,currency="USD",country_code=region,
                        base_plan_id=plan,allow_us_base_fallback=True)
                    self.assertEqual(row["internal_pack_code"],"us_pack")
                for region,allow,sku_override,plan_override in [("IN",True,sku,plan),("GB",False,sku,plan),
                         ("GB",True,"unknown",plan),("GB",True,sku,"wrong")]:
                    with self.assertRaises(LookupError):
                        await gr.resolve_google_product_mapping(conn,google_product_id=sku_override,
                            expected_product_type=typ,currency="USD",country_code=region,
                            base_plan_id=plan_override,allow_us_base_fallback=allow)
    async def test_google_original_exact_mapping_precedes_fallback(self):
        for country,cur in [("IN","INR"),("US","USD")]:
            conn=AsyncMock()
            conn.fetchrow.return_value={"internal_pack_code":country}
            with patch.object(gr,"table_exists",new=AsyncMock(return_value=True)):
                row=await gr.resolve_google_product_mapping(conn,google_product_id=PACK,expected_product_type="consumable",
                          currency=cur,country_code=country,base_plan_id="",allow_us_base_fallback=True)
            self.assertEqual(row["internal_pack_code"],country)
            self.assertEqual(conn.fetchrow.await_count,1)
