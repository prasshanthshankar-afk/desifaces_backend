#!/usr/bin/env python3
"""Regression test for the qualification driver, not a claim of real DB settlement."""
import asyncio
import importlib.util
import io
import json
import os
from pathlib import Path
import sys
import types
import unittest
import urllib.error
from unittest.mock import patch
from uuid import uuid4

ROOT=Path(__file__).resolve().parent
fake_asyncpg=types.ModuleType("asyncpg")
with patch.dict(sys.modules,{"asyncpg":fake_asyncpg}):
    spec=importlib.util.spec_from_file_location("acceptance",ROOT/"real-pricing-api-acceptance.py")
    mod=importlib.util.module_from_spec(spec);spec.loader.exec_module(mod)

CONTRACT={"service_action":"face.creator.generate.t2i","sku_code":"face.creator.generate.t2i",
    "estimated_units":"1","unit_type":"image","meta":{"mode":"t2i","requested_variants":1,
    "has_reference_image":False,"requested_aspect_ratio":"1:1","provider_hint":"openai"}}

class Fixture:
    def __init__(self):
        self.uid=uuid4();self.balance=100;self.reserved=0;self.jobs={};self.keys={};self.consume={};self.quote_cases=set()
    async def fetchrow(self,query,*args):
        if "core.users" in query:return {"id":self.uid,"country_code":None}
        if "pricing_credit_ledger_events" in query:return {"debits":self.consume.get(args[1],(0,0))[0],"spent":self.consume.get(args[1],(0,0))[1]}
        raise AssertionError(query)
    async def fetchval(self,query,*args):
        if "pricing_variants" in query:return True
        if "country_code" in query:return None
        raise AssertionError(query)
    async def fetch(self,query,*args):
        assert "pricing_variant_lines" in query and "pricing_credit_reservations" not in query
        return [{"qty_mode":"param","qty_param":"requested_variants","sku_code":"FACE","status":"active"}]
    async def close(self):pass
    async def connect(self,*args,**kwargs):return self
    def open(self,req,timeout):
        h={k.lower():v for k,v in req.header_items()}
        country=h["x-pricing-country-code"]
        assert "x-country-code" not in h
        path=req.full_url.rsplit("/",1)[-1]
        data=json.loads(req.data) if req.data else {}
        def reject(code,detail):
            raise urllib.error.HTTPError(req.full_url,code,"",{},io.BytesIO(json.dumps({"detail":detail}).encode()))
        if path=="balance":v={"balance_credits":self.balance,"reserved_credits":self.reserved,"available_credits":self.balance-self.reserved}
        else:
            if h["authorization"]!="Bearer synthetic":reject(401,"unauthorized")
            if data["user_id"]!=str(self.uid):reject(403,"user_mismatch")
            if path=="preview":
                channel=data["meta"]["channel"]
                assert "currency" not in data["meta"] and "country_code" not in data["meta"]
                self.quote_cases.add((country,channel))
                cur="INR" if country=="IN" else "USD";available=self.balance-self.reserved
                v={"status":"quoted","currency":cur,"settlement_mode":"prepaid","quote_id":"quote","preview_fingerprint":"fp",
                    "before_credits":available,"after_estimated_credits":max(0,available-10),
                    "quote_breakdown":{"total_credits":10,"currency":cur,"country_code":country,"channel":channel}}
            elif path=="reserve":
                key=data["idempotency_key"]
                if key not in self.keys:
                    rid=str(uuid4());self.keys[key]=rid;self.jobs[rid]="reserved";self.reserved+=10
                rid=self.keys[key];v={"status":self.jobs[rid],"reservation_id":rid}
            elif path=="release":
                rid=data["reservation_id"]
                if self.jobs[rid]=="reserved":self.reserved-=10;self.jobs[rid]="released"
                v={"status":self.jobs[rid]}
            elif path=="commit":
                rid=data["reservation_id"]
                if self.jobs[rid]=="released":reject(400,"PRICING_INVALID_RESERVATION_STATUS:released")
                if self.jobs[rid]=="reserved":
                    self.balance-=10;self.reserved-=10;self.jobs[rid]="committed";self.consume[rid]=(1,-10)
                v={"status":self.jobs[rid]}
            else:raise AssertionError(path)
        return io.BytesIO(json.dumps(v).encode())

class PricingTests(unittest.TestCase):
    def test_contract_uses_current_resolver(self):
        case=mod.case_from_contract(CONTRACT,"IN","mobile")
        self.assertEqual(case["meta"]["requested_variants"],1)
        self.assertEqual(case["meta"]["channel"],"mobile")
        self.assertNotIn("country_code",case["meta"])
        self.assertNotIn("currency",case["meta"])
    def test_complete_current_quote_and_settlement_flow(self):
        f=Fixture();fake_asyncpg.connect=f.connect
        with patch.dict(os.environ,{"DF_OFFLINE_PRICING_ACCEPTANCE":"1","DATABASE_URL":"postgresql://test@desifaces-db/desifaces","DF_PAYMENT_GATEWAY_ENABLED":"false","DF_GOOGLE_PLAY_IAP_ENABLE":"false","DF_PRICING_INTERNAL_BEARER":"synthetic","SVC_TO_SVC_BEARER":"synthetic"}),patch.object(sys,"argv",["pricing",json.dumps(CONTRACT)]),patch.object(mod.urllib.request,"build_opener",return_value=f),patch.object(mod,"say"):
            asyncio.run(mod.main())
        self.assertEqual(f.quote_cases,set(mod.SCENARIOS))
        self.assertEqual(f.balance,90);self.assertEqual(f.reserved,0)
        self.assertEqual(sorted(f.jobs.values()),["committed","released"])
        self.assertEqual(list(f.consume.values()),[(1,-10)])
if __name__=="__main__":unittest.main()
