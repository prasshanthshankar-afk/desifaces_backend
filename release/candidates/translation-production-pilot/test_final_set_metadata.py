import importlib.util
import unittest
from pathlib import Path
spec=importlib.util.spec_from_file_location("m",Path(__file__).with_name("close-final-set-metadata.py"))
m=importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)
class Metadata(unittest.TestCase):
    def test_blank_demo(self):
        k="COMMERCE_DEMO_HUMAN_IMAGE_URL"
        self.assertEqual(m.safe_special(k,"","false"),"")
        self.assertIsNone(m.safe_special(k,"","true"))
        self.assertIsNone(m.safe_special(k,"",None))
    def test_exact_public_default(self):
        k="COMMERCE_DEMO_GARMENT_IMAGE_URL"
        self.assertEqual(m.safe_special(k,m.GARMENT),m.GARMENT)
        self.assertIsNone(m.safe_special(k,m.GARMENT+"?sig=secret"))
        self.assertIsNone(m.safe_special(k,"https://storage.googleapis.com/unrelated/private.jpg"))
    def test_qc(self):
        k="DF_SAREE_QC_OVERLAY_ALPHA_MIN_MAX"
        self.assertEqual(m.safe_special(k,"8"),"8")
        self.assertIsNone(m.safe_special(k,"256"))
        self.assertIsNone(m.safe_special(k,"-1"))
    def test_multiline_coach(self):
        k=m.f.COACH
        self.assertEqual(m.safe_special(k,'[\n{"studio":"face","modes":["text-to-image"],"locales":["en"]}\n]'),
            '[{"studio":"face","modes":["text-to-image"],"locales":["en"]}]')
        self.assertIsNone(m.safe_special(k,'[{"studio":"face","user_id":"someone"}]'))
    def test_no_lifecycle_commands(self):
        text=Path(m.__file__).read_text()
        for cmd in ("create","run","start","stop","rm","rename","restart","commit","build"):
            self.assertNotIn('*f.D,"'+cmd+'"',text)
        self.assertNotIn("create_container(",text)
        self.assertIn("BEGIN READ ONLY",text)
if __name__=="__main__":unittest.main()
