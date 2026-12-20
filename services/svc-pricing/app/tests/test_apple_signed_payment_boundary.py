"""Unit regressions. The official SDK is mocked here; authentic signed receipts
and database replay MUST be qualified separately using the isolated DEV gate.
"""
import asyncio
import base64
import json
import os
import sys
import unittest
from pathlib import Path
from types import ModuleType
from enum import Enum
from uuid import UUID
from unittest.mock import patch, AsyncMock

from fastapi import HTTPException
from app.services import apple_signed_data as gate
from app.repo import apple_iap_repo as repo

USER=UUID("11111111-1111-4111-8111-111111111111")
OTHER=UUID("22222222-2222-4222-8222-222222222222")
SKU="ai.desifaces.credits.5000"
CONFIG={"DF_APPLE_IAP_DEPLOYMENT_ENV":"development","DF_APPLE_IAP_VERIFICATION_MODE":"signed_sandbox"}
TXN={"appAccountToken":str(USER),"productId":SKU,"type":"Consumable","environment":"Sandbox",
     "bundleId":"ai.desifaces.app","transactionId":"123456","originalTransactionId":"123456","quantity":1}

class Status(Enum):
    RETRYABLE_VERIFICATION_FAILURE=7
    VERIFICATION_FAILURE=1

class Failure(Exception):
    def __init__(self,status): self.status=status

class FakeVerifier:
    def __init__(self): self.calls=[]
    def check(self,t):
        self.calls.append(t)
        if t.endswith(".rejected"): raise Failure(Status.VERIFICATION_FAILURE)
        if t.endswith(".retry"): raise Failure(Status.RETRYABLE_VERIFICATION_FAILURE)
    verify_and_decode_transaction=check
    verify_and_decode_renewal_info=check
    verify_and_decode_notification=check

def token(payload,suffix="valid"):
    return "e30."+base64.urlsafe_b64encode(json.dumps(payload).encode()).decode().rstrip("=")+"."+suffix

class SignedBoundaryTests(unittest.TestCase):
    def setUp(self):
        self.env=patch.dict(os.environ,CONFIG,clear=False); self.env.start()
        self.addCleanup(self.env.stop)
    def assertHTTP(self,code,fn,*args,**kw):
        with self.assertRaises(HTTPException) as ctx: fn(*args,**kw)
        self.assertEqual(ctx.exception.status_code,code)
    def test_dev_only_uses_sandbox(self):
        self.assertEqual(gate.signed_environment(),"Sandbox")
    def test_prod_only_uses_production(self):
        with patch.dict(os.environ,{"DF_APPLE_IAP_DEPLOYMENT_ENV":"production","DF_APPLE_IAP_VERIFICATION_MODE":"signed_production"}):
            self.assertEqual(gate.signed_environment(),"Production")
    def test_production_sandbox_mismatch_blocked(self):
        with patch.dict(os.environ,{"DF_APPLE_IAP_DEPLOYMENT_ENV":"production"}):
            self.assertHTTP(503,gate.signed_environment)
    def test_legacy_decode_only_blocked(self):
        with patch.dict(os.environ,{"DF_APPLE_IAP_VERIFICATION_MODE":"decode_only"}):
            self.assertHTTP(503,gate.signed_environment)
    def test_signed_binding_passes(self):
        gate.require_authenticated_transaction(TXN,user_id=USER,product_id=SKU,product_type="Consumable")
    def test_missing_account_blocked(self):
        self.assertHTTP(403,gate.require_authenticated_transaction,dict(TXN,appAccountToken=None),user_id=USER,product_id=SKU,product_type="Consumable")
    def test_other_account_blocked(self):
        self.assertHTTP(403,gate.require_authenticated_transaction,TXN,user_id=OTHER,product_id=SKU,product_type="Consumable")
    def test_wrong_product_blocked(self):
        self.assertHTTP(422,gate.require_authenticated_transaction,TXN,user_id=USER,product_id="other",product_type="Consumable")
    def test_revoked_blocked(self):
        self.assertHTTP(422,gate.require_authenticated_transaction,dict(TXN,revocationDate=123),user_id=USER,product_id=SKU,product_type="Consumable")
    def test_wrong_quantity_blocked(self):
        self.assertHTTP(422,gate.require_authenticated_transaction,dict(TXN,quantity=2),user_id=USER,product_id=SKU,product_type="Consumable")
    def test_wrong_bundle_blocked(self):
        self.assertHTTP(422,gate.require_authenticated_transaction,dict(TXN,bundleId="another.app"),user_id=USER,product_id=SKU,product_type="Consumable")
    def test_renewal_cross_binding_blocked(self):
        self.assertHTTP(422,gate.require_matching_renewal,TXN,{"originalTransactionId":"other","environment":"Sandbox"})
    def test_sdk_dispatch_and_rejection(self):
        sdk=ModuleType("appstoreserverlibrary.signed_data_verifier")
        sdk.VerificationException=Failure; sdk.VerificationStatus=Status
        v=FakeVerifier()
        with patch.dict(sys.modules,{"appstoreserverlibrary.signed_data_verifier":sdk}), patch.object(gate,"_get_verifier",return_value=v):
            for kind in ("transaction","notification","renewal"):
                self.assertEqual(asyncio.run(gate.verified_apple_payload(token(TXN),kind)),TXN)
                self.assertHTTP(422,lambda:asyncio.run(gate.verified_apple_payload(token(TXN,"rejected"),kind)))
                self.assertHTTP(503,lambda:asyncio.run(gate.verified_apple_payload(token(TXN,"retry"),kind)))
            self.assertEqual(len(v.calls),9)
    def test_malformed_before_sdk(self):
        self.assertHTTP(422,lambda:asyncio.run(gate.verified_apple_payload("payload-only","transaction")))
    def test_all_service_entrypoints_verify_first(self):
        import ast
        source=Path(gate.__file__).with_name("apple_iap_service.py").read_text()
        self.assertNotIn("jws_to_payload_dict",source)
        tree=ast.parse(source)
        for name in ("confirm_credit_purchase","confirm_subscription_purchase","process_notification"):
            func=next(n for n in tree.body if isinstance(n,ast.AsyncFunctionDef) and n.name==name)
            calls=[n for n in ast.walk(func) if isinstance(n,ast.Call) and isinstance(n.func,ast.Name)]
            verify=[n.lineno for n in calls if n.func.id=="verified_apple_payload"]
            db=[n.lineno for n in calls if n.func.id in {"upsert_apple_transaction_audit","record_apple_notification_event","resolve_apple_product_mapping"}]
            self.assertTrue(verify and db and min(verify)<min(db),name)
    def test_ownership_conflict_is_not_duplicate_success(self):
        conn=AsyncMock()
        conn.fetchval.return_value=True
        conn.fetchrow.return_value=None
        with patch.object(repo,"table_exists",new=AsyncMock(return_value=True)), self.assertRaisesRegex(ValueError,"apple_transaction_identity_conflict"):
            asyncio.run(repo.upsert_apple_transaction_audit(conn,user_id=USER,apple_product_id=SKU,
                product_type="consumable",transaction_id="123456",original_transaction_id="123456",
                app_account_token=USER,environment="Sandbox",currency="USD",country_code="US",
                storefront="USA",storefront_id=None,purchase_date=None,expires_date=None,
                ownership_type=None,transaction_reason=None,raw_signed_transaction="mock",
                raw_signed_renewal=None,raw_decoded_json={}))
        sql=conn.fetchrow.call_args.args[0]
        self.assertIn("public.apple_iap_transactions.user_id = excluded.user_id",sql)
        self.assertIn("public.apple_iap_transactions.environment = excluded.environment",sql)

if __name__=="__main__":
    unittest.main()
