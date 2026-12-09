import ast
import os
import unittest
from pathlib import Path
from typing import Any, Dict
from unittest.mock import patch

root = Path(__file__).resolve().parents[1] / "app/app"
worker = ast.parse((root / "workers/longform_worker.py").read_text())
names = {"_safe_str", "_as_dict_loose", "_longform_profile", "_dev_single_cinematic_omnihuman"}
ns = dict(os=os, Any=Any, Dict=Dict, Optional=__import__("typing").Optional, json=__import__("json"))
exec(compile(ast.Module(body=[n for n in worker.body if isinstance(n, ast.FunctionDef) and n.name in names], type_ignores=[]), "routing", "exec"), ns)

class SingleCinematicTests(unittest.TestCase):
    def test_gate(self):
        tags = {"longform_profile":"cinematic_video_direction","voice_audio_artifact_id":"test"}
        with patch.dict(os.environ, {"DF_RUNTIME_ENV":"dev","DF_DEV_SINGLE_CINEMATIC_OMNIHUMAN":"true"}):
            self.assertTrue(ns["_dev_single_cinematic_omnihuman"](tags))
            for key in ("workflow_id","story_id","scene_id","conversation_mode"):
                self.assertFalse(ns["_dev_single_cinematic_omnihuman"]({**tags,key:"existing"}))
            self.assertFalse(ns["_dev_single_cinematic_omnihuman"]({**tags,"longform_profile":"talking_video"}))
        with patch.dict(os.environ, {"DF_RUNTIME_ENV":"prod","DF_DEV_SINGLE_CINEMATIC_OMNIHUMAN":"true"}):
            self.assertFalse(ns["_dev_single_cinematic_omnihuman"](tags))

    def test_execution_precedes_placeholder_routes(self):
        fn = next(n for n in worker.body if isinstance(n, ast.AsyncFunctionDef) and n.name == "_process_segment")
        source = ast.unparse(fn)
        self.assertLess(source.index("if _dev_single_cinematic_omnihuman(tags)"), source.index("if render_route == RenderRoute.internal_card.value"))
        branch = next(n for n in ast.walk(fn) if isinstance(n, ast.If) and ast.unparse(n.test) == "_dev_single_cinematic_omnihuman(tags)")
        body = ast.unparse(branch)
        self.assertIn("provider='omnihuman'", body)
        self.assertIn("_prepare_cinematic_audio_window", body)
        self.assertIn("_prepare_cinematic_face", body)
        self.assertIn("CINEMATIC_PARENT_AUDIO_REQUIRED", body)
        self.assertIn("return", body)

    def test_assembly_nonoverlap(self):
        tree = ast.parse((root / "services/longform_orchestrator.py").read_text())
        fn = next(n for n in tree.body if isinstance(n, ast.AsyncFunctionDef) and n.name == "stitch_if_ready")
        source = ast.unparse(fn)
        self.assertIn("if single_cinematic:", source)
        self.assertIn("overlay_meta['stitch_mode'] = 'cinematic_dialogue'", source)

if __name__ == "__main__":
    unittest.main()
