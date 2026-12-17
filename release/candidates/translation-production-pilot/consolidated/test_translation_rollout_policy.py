import os
import unittest
from unittest.mock import patch
from translation_rollout_policy import translation_review_mode

PILOT="12345678-1234-1234-1234-123456789abc"
OTHER="12345678-1234-1234-1234-123456789abd"
BASE={"DF_RUNTIME_ENV":"production","DF_UNIFIED_TRANSLATION_ENGINE_ENABLED":"true",
      "DF_PROD_UNIFIED_TRANSLATION_PILOT_ENABLED":"true","DF_PROD_UNIFIED_TRANSLATION_USER_IDS":PILOT}

class Policy(unittest.TestCase):
    def test_production_cohort(self):
        with patch.dict(os.environ,BASE,clear=True):
            self.assertEqual(translation_review_mode(PILOT),"hitl")
            self.assertEqual(translation_review_mode(OTHER),"legacy")
    def test_dev_and_unknown_keep_original_review(self):
        for env in ("dev","development","", "staging"):
            with patch.dict(os.environ,{**BASE,"DF_RUNTIME_ENV":env},clear=True):
                self.assertEqual(translation_review_mode(OTHER),"hitl")
    def test_invalid_identity(self):
        with patch.dict(os.environ,BASE,clear=True):
            for uid in ("",None,"not-a-uuid","00000000-0000-0000-0000-000000000000"):
                self.assertEqual(translation_review_mode(uid),"hitl")
    def test_config_errors_fail_closed(self):
        for key,val in [
            ("DF_UNIFIED_TRANSLATION_ENGINE_ENABLED","false"),
            ("DF_PROD_UNIFIED_TRANSLATION_PILOT_ENABLED","false"),
            ("DF_DEV_PROVIDER_TRANSLATION_ENABLED","true"),
            ("DF_PROD_UNIFIED_TRANSLATION_USER_IDS",""),
            ("DF_PROD_UNIFIED_TRANSLATION_USER_IDS","bad,"+PILOT),
            ("DF_PROD_UNIFIED_TRANSLATION_USER_IDS","00000000-0000-0000-0000-000000000000"),
        ]:
            with patch.dict(os.environ,{**BASE,key:val},clear=True):
                self.assertEqual(translation_review_mode(OTHER),"hitl")

if __name__=="__main__":unittest.main(verbosity=2)
