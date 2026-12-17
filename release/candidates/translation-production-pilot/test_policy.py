import asyncio
import importlib.util
import os
import sys
import types
import unittest
from pathlib import Path
from unittest.mock import patch
from uuid import UUID

root = Path(__file__).resolve().parent
owner = "12345678-1234-1234-1234-123456789abc"
other = "12345678-1234-1234-1234-123456789abd"

def module(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    m = importlib.util.module_from_spec(spec)
    sys.modules[name] = m
    spec.loader.exec_module(m)
    return m

policy = module("app.services.unified_translation_policy", root / "services/unified_translation_policy.py")

class Policy(unittest.TestCase):
    def test_disabled_and_unknown_env(self):
        for env in ({}, {"DF_RUNTIME_ENV": "production"}, {"DF_RUNTIME_ENV": "staging",
                    "DF_UNIFIED_TRANSLATION_ENGINE_ENABLED":"true",
                    "DF_PROD_UNIFIED_TRANSLATION_PILOT_ENABLED":"true",
                    "DF_PROD_UNIFIED_TRANSLATION_USER_IDS": owner}):
            with patch.dict(os.environ, env, clear=True):
                self.assertFalse(policy.unified_engine_enabled())
                self.assertFalse(policy.selected_for_unified_translation(owner))

    def test_prod_requires_explicit_cohort(self):
        env = {"DF_RUNTIME_ENV":"production","DF_UNIFIED_TRANSLATION_ENGINE_ENABLED":"true"}
        with patch.dict(os.environ, env, clear=True):
            self.assertFalse(policy.unified_engine_enabled())
            os.environ["DF_PROD_UNIFIED_TRANSLATION_PILOT_ENABLED"] = "true"
            self.assertFalse(policy.unified_engine_enabled())
            os.environ["DF_PROD_UNIFIED_TRANSLATION_USER_IDS"] = owner
            self.assertTrue(policy.unified_engine_enabled())
            self.assertTrue(policy.selected_for_unified_translation(owner))
            self.assertFalse(policy.selected_for_unified_translation(other))
            self.assertFalse(policy.selected_for_unified_translation("not-a-uuid"))
            os.environ["DF_PROD_UNIFIED_TRANSLATION_USER_IDS"] = owner + ",malformed"
            self.assertFalse(policy.unified_engine_enabled())

    def test_prod_rejects_dev_trial(self):
        with patch.dict(os.environ, {"DF_RUNTIME_ENV":"prod",
            "DF_UNIFIED_TRANSLATION_ENGINE_ENABLED":"true",
            "DF_PROD_UNIFIED_TRANSLATION_PILOT_ENABLED":"true",
            "DF_PROD_UNIFIED_TRANSLATION_USER_IDS":owner,
            "DF_DEV_PROVIDER_TRANSLATION_ENABLED":"true"}, clear=True):
            self.assertFalse(policy.unified_engine_enabled())

    def test_dev_delegates_to_existing_attested_gate(self):
        mod = types.ModuleType("app.services.dev_provider_translation")
        calls = []
        def selected(identity):
            calls.append(identity)
            return identity == owner
        mod.selected_for_dev = selected
        with patch.dict(sys.modules, {mod.__name__: mod}), patch.dict(os.environ, {
            "DF_RUNTIME_ENV":"dev", "DF_UNIFIED_TRANSLATION_ENGINE_ENABLED":"true",
            "DF_PROD_UNIFIED_TRANSLATION_PILOT_ENABLED":"true",
            "DF_PROD_UNIFIED_TRANSLATION_USER_IDS":other}, clear=True):
            self.assertTrue(policy.selected_for_unified_translation(owner))
            self.assertFalse(policy.selected_for_unified_translation(other))
            self.assertEqual(calls, [owner, other])

    def test_pilot_worker_filters_pending_owners(self):
        def fake_module(name, **values):
            m = types.ModuleType(name)
            m.__dict__.update(values)
            return m
        stubs = {
            "app.db": fake_module("app.db", init_pool=None),
            "app.services.unified_translation_engine": fake_module("app.services.unified_translation_engine", TranslationRejected=RuntimeError),
            "app.services.unified_translation_processor": fake_module("app.services.unified_translation_processor", process_translation_batch=None),
        }
        with patch.dict(sys.modules, stubs):
            worker = module("pilot_worker", root / "workers/unified_translation_worker.py")
        class Pool:
            def acquire(self): return self
            async def __aenter__(self): return self
            async def __aexit__(self, *args): pass
            async def fetch(self, sql, *args):
                self.sql,self.args = sql,args
                return [{"batch_key":"sample"}]
        with patch.dict(os.environ, {"DF_RUNTIME_ENV":"production",
            "DF_UNIFIED_TRANSLATION_ENGINE_ENABLED":"true",
            "DF_PROD_UNIFIED_TRANSLATION_PILOT_ENABLED":"true",
            "DF_PROD_UNIFIED_TRANSLATION_USER_IDS":owner}, clear=True):
            pool = Pool()
            self.assertEqual(asyncio.run(worker.discover_pending_batches(pool)), ["sample"])
            self.assertIn("AND b.owner_user_id = ANY($2::uuid[])", pool.sql)
            self.assertEqual(pool.args,(4,[UUID(owner)]))
        with patch.dict(os.environ, {"DF_RUNTIME_ENV":"dev",
              "DF_UNIFIED_TRANSLATION_ENGINE_ENABLED":"true"}, clear=True):
            pool=Pool()
            asyncio.run(worker.discover_pending_batches(pool))
            self.assertNotIn("ANY",pool.sql)
            self.assertEqual(pool.args,(4,))

if __name__ == "__main__":
    unittest.main(verbosity=2)
