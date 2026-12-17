"""Exercise the candidate's real FastAPI route with mocked verified claims.
No provider, DB, JWT secret or live service dependency."""
import importlib.util
import os
import sys
import types
import unittest
from pathlib import Path
from unittest.mock import patch
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from translation_rollout_policy import translation_review_mode
ROOT=Path(__file__).resolve().parent
CANDIDATE=Path(sys.argv.pop(1)) if len(sys.argv)>1 else ROOT/"test-candidate"
POLICY_SOURCE=Path(sys.argv.pop(1)) if len(sys.argv)>1 else ROOT.parent/"pilot/services/unified_translation_policy.py"
OWNER="12345678-1234-1234-1234-123456789abc"
OTHER="12345678-1234-1234-1234-123456789abd"

def mod(name,path):
    spec=importlib.util.spec_from_file_location(name,path)
    module=importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module
def stub(name,**kw):
    a=types.ModuleType(name);a.__dict__.update(kw);return a
class Rejected(Exception):pass
class MustNotUse:
    def __init__(self,*a,**kw):raise AssertionError("unexpected DB or provider usage")
async def forbidden():raise AssertionError("unexpected DB access")
async def verify_claims():raise HTTPException(401,"unauthenticated")
policy=mod("cohort_policy",POLICY_SOURCE)
stubs={
 "asyncpg":stub("asyncpg",Pool=object),
 "app.api.deps":stub("app.api.deps",get_current_claims=verify_claims),
 "app.db":stub("app.db",get_pool=forbidden),
 "app.services.dev_provider_translation":stub("app.services.dev_provider_translation",DevTranslationRejected=Rejected,resolve_approved_translation_route=forbidden),
 "app.services.unified_translation_policy":policy,
 "desifaces_shared.v3.translation_rollout_policy":stub("desifaces_shared.v3.translation_rollout_policy",translation_review_mode=translation_review_mode),
 "app.services.unified_translation_director":stub("app.services.unified_translation_director",parse_director_snapshot=forbidden),
 "app.services.unified_translation_engine":stub("app.services.unified_translation_engine",TranslationRejected=Rejected),
 "app.services.unified_translation_store":stub("app.services.unified_translation_store",BatchIdentity=MustNotUse,PostgresTurnStore=MustNotUse),
}
with patch.dict(sys.modules,stubs):
    routes=mod("candidate_routes",CANDIDATE/"dev101_unified_translation.py")

class Capability(unittest.TestCase):
    def setUp(self):
        self.pen=patch.dict(os.environ,{"DF_RUNTIME_ENV":"production","DF_UNIFIED_TRANSLATION_ENGINE_ENABLED":"true",
          "DF_PROD_UNIFIED_TRANSLATION_PILOT_ENABLED":"true","DF_PROD_UNIFIED_TRANSLATION_USER_IDS":OWNER},clear=True)
        self.pen.start();self.addCleanup(self.pen.stop)
        self.app=FastAPI();self.app.include_router(routes.router)
        self.client=TestClient(self.app)
    def call(self,claims=None):
        if claims is not None:self.app.dependency_overrides[verify_claims]=lambda:claims
        return self.client.get("/api/audio/dev101/translation-batches/capability")
    def test_pilot(self):
        r=self.call({"sub":OWNER})
        self.assertEqual(r.status_code,200)
        self.assertEqual(r.json(),{"unified_translation_enabled":True,"translation_review_mode":"hitl"})
        self.assertIn("no-store",r.headers["cache-control"])
    def test_nonpilot(self):
        r=self.call({"sub":OTHER})
        self.assertEqual(r.status_code,200)
        self.assertEqual(r.json(),{"unified_translation_enabled":False,"translation_review_mode":"legacy"})
        with self.assertRaises(HTTPException) as cm:routes._check_feature_and_identity({"sub":OTHER})
        self.assertEqual(cm.exception.status_code,403)
    def test_disabled(self):
        os.environ["DF_PROD_UNIFIED_TRANSLATION_PILOT_ENABLED"]="false"
        self.assertEqual(self.call({"sub":OWNER}).json(),{"unified_translation_enabled":False,"translation_review_mode":"hitl"})
    def test_no_auth(self):self.assertEqual(self.call().status_code,401)
    def test_service_token(self):self.assertEqual(self.call({"sub":OWNER,"token_type":"service"}).status_code,403)
    def test_bad_id(self):self.assertEqual(self.call({"sub":"invalid"}).status_code,401)
if __name__=="__main__":unittest.main(verbosity=2)
