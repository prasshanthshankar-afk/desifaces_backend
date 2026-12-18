"""Run against the selected Pricing dependency file, or import the real image module."""
import asyncio
import importlib.util
import os
import sys
import time
import types
import unittest
from pathlib import Path
from uuid import UUID, uuid4
from unittest.mock import patch

import jwt
from fastapi import HTTPException

KEY = "customer-signing-key-for-isolated-auth-test-only" 
SERVICE = "internal-service-key-for-isolated-auth-test-only"
UID = uuid4()
OTHER = uuid4()
BASE = dict(sub=str(UID), iss="desifaces", aud="desifaces_clients", iat=int(time.time())-30, exp=int(time.time())+600, nbf=int(time.time())-30)
def token(key=KEY, algorithm="HS256", **claims):
    data = BASE | claims
    return jwt.encode({k:v for k,v in data.items() if v is not None}, key, algorithm=algorithm)

class Conn:
    def __init__(self):
        self.row = {"country_code":"US","is_active":True}
        self.reads = 0
        self.writes = []
    async def fetchrow(self, sql, uid):
        self.reads += 1
        self.uid = uid
        return self.row
    async def execute(self, sql, *args):
        self.writes.append(args)
    def acquire(self): return self
    async def __aenter__(self): return self
    async def __aexit__(self, *args): pass

class Auth(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.conn = Conn()
        self.env = patch.dict(os.environ, {"JWT_SECRET":KEY, "JWT_ISSUER":"desifaces", "JWT_AUDIENCE":"desifaces_clients", "JWT_ALG":"HS256", "DF_PRICING_INTERNAL_BEARER":SERVICE})
        self.env.start()
        self.addCleanup(self.env.stop)
        async def pool(): return self.conn
        if len(sys.argv) > 1 and sys.argv[1].endswith(".py"):
            # Host-only unit test: actual dependency source, mock DB and internal
            # boundary; the real reservation/ledger integration is separate.
            app = types.ModuleType("app")
            db = types.ModuleType("app.db")
            db.ensure_db_pool = pool
            r = types.ModuleType("app.api.routes.reservations")
            def internal(auth, uid, service):
                if auth != "Bearer "+SERVICE or service != "svc-face" or not uid:
                    raise HTTPException(403)
                return types.SimpleNamespace(user_id=str(UUID(uid)))
            r._require_internal_pricing_caller = internal
            r._clean_bearer = lambda value: value.strip()
            modules = {"app":app,"app.db":db,"app.api":types.ModuleType("app.api"),"app.api.routes":types.ModuleType("app.api.routes"),"app.api.routes.reservations":r}
            self.mods = patch.dict(sys.modules, modules)
            self.mods.start()
            self.addCleanup(self.mods.stop)
            spec = importlib.util.spec_from_file_location("tested_auth_dependency", sys.argv[1])
            self.dep = importlib.util.module_from_spec(spec)
            sys.modules[spec.name] = self.dep
            spec.loader.exec_module(self.dep)
        else:
            from app.api import deps
            self.dep = deps
            p=patch.object(deps,"ensure_db_pool",pool)
            p.start()
            self.addCleanup(p.stop)

    async def customer(self, t, uid=None, country="", pricing=""):
        return await self.dep.get_auth_context(None if t is None else "Bearer "+t, uid, country, pricing)

    async def reject(self, t, uid=None, status=401):
        with self.assertRaises(HTTPException) as err:
            await self.customer(t,uid)
        self.assertEqual(err.exception.status_code,status)
        self.assertEqual(self.conn.reads,0)
        self.assertEqual(self.conn.writes,[])

    async def test_valid_customer_and_country_policy(self):
        self.assertEqual((await self.customer(token())).user_id,UID)
        self.assertEqual((await self.customer(token(),str(UID),"IN")).country_code,"US")
        self.assertEqual((await self.customer(token(),str(UID),"IN","IN")).country_code,"IN")
        self.assertEqual(self.conn.writes,[])

    async def test_forged_credentials(self):
        for t in [None,"","not-a-token",token(key="wrong-signing-key-long-enough-for-the-test"),token(key="",algorithm="none"),token(iss="other"),token(aud="other"),token(exp=int(time.time())-1),token(nbf=int(time.time())+300),token(iat=int(time.time())+300),token(sub=None),token(exp=None),token(iat=None),token(iss=None),token(aud=None),token(sub="not-uuid"),token(token_type="refresh"),SERVICE]:
            with self.subTest(token_kind=str(t)[:8]):
                await self.reject(t,str(UID))

    async def test_identity_mismatch(self):
        await self.reject(token(),str(OTHER),403)
        await self.reject(token(),"bad-uuid",400)

    async def test_inactive_and_unknown_account(self):
        for row in [None,{"country_code":"US","is_active":False}]:
            self.conn.row=row
            with self.assertRaises(HTTPException) as err: await self.customer(token())
            self.assertEqual(err.exception.status_code,401)
        self.assertEqual(self.conn.writes,[])

    async def test_legacy_country_bootstrap(self):
        self.conn.row={"country_code":None,"is_active":True}
        self.assertEqual((await self.customer(token(),country="IN")).country_code,"IN")
        self.assertEqual(self.conn.writes,[(UID,"IN")])

    async def test_scoped_internal_balance(self):
        auth = self.dep.get_balance_auth_context
        result = await auth("Bearer "+SERVICE,str(UID),"","","svc-face")
        self.assertEqual(result.user_id,UID)
        for service in [None,"", "untrusted-external"]:
            with self.assertRaises(HTTPException): await auth("Bearer "+SERVICE,str(UID),"","",service)
        with self.assertRaises(HTTPException): await auth("Bearer bad",str(UID),"","","svc-face")
        self.assertEqual((await auth("Bearer "+token(),None,"","",None)).user_id,UID)

    async def test_fail_closed_missing_verification_config(self):
        with patch.dict(os.environ,{"JWT_SECRET":""}):
            await self.reject(token(),str(UID),503)

if __name__=="__main__":
    unittest.main(argv=[sys.argv[0]],verbosity=2)
