import importlib.util, unittest
from pathlib import Path
spec=importlib.util.spec_from_file_location('infra',Path(__file__).with_name('resolve-final-production-infrastructure.py'))
m=importlib.util.module_from_spec(spec);spec.loader.exec_module(m)
class Safety(unittest.TestCase):
 def test_declared_storage(self):
  self.assertEqual(m.declared_accounts('DefaultEndpointsProtocol=https;AccountName=desifacesstore;AccountKey=mock'),{'desifacesstore'})
  self.assertEqual(m.declared_accounts('BlobEndpoint=https://otheraccount.blob.core.windows.net/'),{'otheraccount'})
 def test_verified_repair_only(self):
  auth='AccountName=desifacesstore;AccountKey=mock'
  self.assertTrue(m.eligible_replacement('invalid','invalid',auth,True))
  self.assertTrue(m.eligible_replacement('invalid','',auth,True))
  self.assertFalse(m.eligible_replacement('invalid','invalid',auth,False))
  self.assertFalse(m.eligible_replacement('AccountName=otheraccount;AccountKey=mock','',auth,True))
  self.assertFalse(m.eligible_replacement('invalid','different_value',auth,True))
 def test_no_live_write_operations(self):
  text=Path(m.__file__).read_text()
  for op in ('create','run','start','stop','rm','rename','restart','commit','build'):
   self.assertNotIn('*f.D,"'+op+'"',text)
  self.assertNotIn('create_container(',text)
  self.assertIn('BEGIN READ ONLY',text)
if __name__=='__main__':unittest.main(verbosity=2)
