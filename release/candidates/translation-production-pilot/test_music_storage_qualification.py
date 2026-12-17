import importlib.util
import unittest
from pathlib import Path
spec=importlib.util.spec_from_file_location("music",Path(__file__).with_name("qualify-music-storage.py"))
m=importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)

class MusicStorage(unittest.TestCase):
    def test_disabled_match_is_explicit(self):
        for v in ("false","0","off","False"):self.assertTrue(m.is_false(v))
        for v in ("true","unset","",None):self.assertFalse(m.is_false(v))
    def test_read_only_storage_probe(self):
        self.assertIn("get_container_properties",m.STORAGE_READ)
        for action in ("create_container","delete_container","upload_blob","set_container_access_policy"):
            self.assertNotIn(action,m.STORAGE_READ)
    def test_preexisting_setting_contract(self):
        self.assertIn("AZURE_STORAGE_AUTO_CREATE_CONTAINER",m.CONTRACT)
if __name__=="__main__":unittest.main()
