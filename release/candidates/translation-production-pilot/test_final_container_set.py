import importlib.util
import unittest
from pathlib import Path
spec=importlib.util.spec_from_file_location("finalset",Path(__file__).with_name("finalize-production-container-set.py"))
m=importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)
class FinalSet(unittest.TestCase):
    def test_no_signed_or_private_demo_url(self):
        k="COMMERCE_DEMO_GARMENT_IMAGE_URL"
        self.assertFalse(m.safe(k,"https://desifacesstore.blob.core.windows.net/dev/f.jpg?sig=secret"))
        self.assertFalse(m.safe(k,"http://127.0.0.1/f.jpg"))
        self.assertTrue(m.safe(k,"https://images.pexels.com/photos/123/f.jpg"))
    def test_nonsecret_operational_path(self):
        self.assertTrue(m.safe("DF_SAREE_CACHE_DIR","/var/cache/df_saree_templates"))
        self.assertFalse(m.safe("DF_SAREE_CACHE_DIR","/tmp/../prod"))
    def test_coach_generic_only(self):
        self.assertTrue(m.safe_coach('[{"studio":"audio","mode":"tts","locale":"en-US"}]'))
        self.assertFalse(m.safe_coach('[{"studio":"audio","user_id":"customer"}]'))
    def test_approved_exact_music_storage_only(self):
        self.assertIn("music-input-v3",m.MUSIC_PROVISION)
        self.assertIn("public_access=None",m.MUSIC_PROVISION)
        self.assertNotIn("delete_container",m.MUSIC_PROVISION)
        self.assertNotIn("set_container_access_policy",m.MUSIC_PROVISION)
    def test_no_new_docker_container_commands(self):
        s=Path(m.__file__).read_text()
        for forbidden in ('*D,"create"','*D,"run"','*D,"start"','*D,"stop"','*D,"rm"','*D,"rename"'):
            self.assertNotIn(forbidden,s)
if __name__=="__main__":unittest.main()
