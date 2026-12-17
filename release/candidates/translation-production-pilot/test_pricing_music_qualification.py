import importlib.util
import tempfile
import unittest
from pathlib import Path

spec=importlib.util.spec_from_file_location("targeted",Path(__file__).with_name("qualify-pricing-music.py"))
m=importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)

class Targeted(unittest.TestCase):
    def test_module_error(self):
        raw="ModuleNotFoundError: No module named 'desifaces_shared.pricing'\nSECRET not printed"
        self.assertEqual(m.module_names(raw),["desifaces_shared.pricing"])
    def test_shared_mount_mapping(self):
        self.assertEqual(m.shared_relative("/home/azureuser/workspace/desifaces-runtime/services/shared/desifaces_shared"),Path("desifaces_shared"))
        self.assertIsNone(m.shared_relative("/var/lib/docker/volumes/something"))
        self.assertFalse(m.permitted_target("/var/run/docker.sock"))
        self.assertFalse(m.permitted_target("/app/../etc"))
        self.assertTrue(m.permitted_target("/app/desifaces_shared"))
    def test_mount_integrity(self):
        original=m.SOURCE
        try:
            with tempfile.TemporaryDirectory() as d:
                m.SOURCE=Path(d)
                f=m.SOURCE/"desifaces_shared"/"__init__.py"
                f.parent.mkdir();f.write_text("x=1\n")
                rt={"mounts":[{"type":"bind","source":"/home/test/services/shared/desifaces_shared","target":"/app/desifaces_shared"}]}
                hashes={"effective-shared/desifaces_shared/__init__.py":m.q.digest(f)}
                self.assertEqual(m.certified_mounts(rt,hashes),[(str(f.parent),"/app/desifaces_shared")])
                f.write_text("x=2")
                with self.assertRaises(RuntimeError):m.certified_mounts(rt,hashes)
        finally:m.SOURCE=original
if __name__=="__main__":unittest.main()
