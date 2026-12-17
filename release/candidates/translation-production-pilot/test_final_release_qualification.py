import importlib.util
import unittest
from pathlib import Path

spec=importlib.util.spec_from_file_location("qualification",Path(__file__).with_name("final-release-qualification.py"))
q=importlib.util.module_from_spec(spec)
spec.loader.exec_module(q)

class Qualification(unittest.TestCase):
    def test_clone_uses_synthetic_authorities(self):
        e=q.clone_env({"DATABASE_URL":"postgresql://prod:real@production-db/prod",
            "DB_PASSWORD":"real", "REDIS_URL":"rediss://real@production-redis:6380/9",
            "CORE_BASE_URL":"http://df-svc-core:8000", "JWT_SECRET":"real",
            "OPENAI_API_KEY":"real","AZURE_STORAGE_CONNECTION_STRING":"AccountName=prod;AccountKey=real",
            "PROVIDER_URL":"https://provider.example/secret?token=real",
            "COMMERCE_CREDITS_PER_VIDEO":"21"},"testpw","testsecret",{"df-svc-core"})
        self.assertEqual(e["DATABASE_URL"],"postgresql://desifaces_admin:testpw@desifaces-db:5432/desifaces")
        self.assertEqual(e["DB_PASSWORD"],"testpw")
        self.assertEqual(e["REDIS_URL"],"redis://desifaces-redis:6379/0")
        self.assertEqual(e["CORE_BASE_URL"],"http://df-svc-core:8000")
        self.assertEqual(e["PROVIDER_URL"],"http://unreachable.invalid")
        self.assertEqual(e["OPENAI_API_KEY"],"testsecret")
        self.assertEqual(e["JWT_SECRET"],"testsecret")
        self.assertNotIn("real",repr(e))
        self.assertEqual(e["COMMERCE_CREDITS_PER_VIDEO"],"21")
    def test_ambiguous_command_rejected(self):
        with self.assertRaises(RuntimeError):q.contract({"command":{"Cmd":{"review":True}}},{"Config":{}})
    def test_command_contract(self):
        c=q.contract({"command":{"Cmd":{"override":["python","-m","app.main"]}}},{"Config":{"Entrypoint":["tini","--"]}})
        self.assertEqual(c,{"Entrypoint":["tini","--"],"Cmd":["python","-m","app.main"]})
    def test_cutover_cannot_be_certified_from_health(self):
        self.assertIn("PUBLIC_WEB_TRANSLATION_COHORT_COMPATIBILITY",q.BLOCKERS)
        self.assertIn("DEV_PRICING_END_TO_END_LEDGER_AND_UI_ACCEPTANCE",q.BLOCKERS)
        self.assertIn("ATOMIC_INGRESS_SWITCH_AND_ROLLBACK",q.BLOCKERS)

if __name__=="__main__":unittest.main()
