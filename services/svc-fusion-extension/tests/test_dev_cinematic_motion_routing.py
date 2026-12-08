"""Execute actual routing functions in isolation; no provider calls."""
import ast
import os
import unittest
from pathlib import Path
from typing import Any, Dict, Optional, List
from unittest.mock import patch

path = Path(__file__).resolve().parents[1] / "app/app/workers/longform_worker.py"
tree = ast.parse(path.read_text())
names = {"_safe_str", "_as_dict_loose", "_longform_profile", "_dev_cinematic_kling_enabled",
         "_select_motion_provider", "_build_motion_prompt", "_build_motion_provider_options"}
nodes = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name in names]
assert {n.name for n in nodes} == names
ns = dict(os=os, Any=Any, Dict=Dict, Optional=Optional, List=List, json=__import__("json"))
exec(compile(ast.Module(body=nodes, type_ignores=[]), str(path), "exec"), ns)

class CinematicRoutingTests(unittest.TestCase):
    def test_dev_cinematic_defaults_and_explicit_luma(self):
        with patch.dict(os.environ, {"DF_RUNTIME_ENV":"dev","DF_DEV_CINEMATIC_KLING_MOTION":"true"}):
            for preferred in ("", "luma"):
                tags = {"longform_profile":"cinematic_video_direction", "background_provider":preferred}
                self.assertEqual(ns["_select_motion_provider"]("presenter_with_motion_bg", {}, tags), "kling")

    def test_talking_and_production_unchanged(self):
        for env, profile, flag in (("dev","talking_video","true"),
                                   ("prod","cinematic_video_direction","true"),
                                   ("dev","cinematic_video_direction","false")):
            with patch.dict(os.environ, {"DF_RUNTIME_ENV":env,"DF_DEV_CINEMATIC_KLING_MOTION":flag}):
                self.assertEqual(ns["_select_motion_provider"]("ambient_bg", {}, {"longform_profile":profile}), "luma")

    def test_stale_model_and_audio_override(self):
        with patch.dict(os.environ, {"DF_RUNTIME_ENV":"dev","DF_DEV_CINEMATIC_KLING_MOTION":"true"}):
            opts = ns["_build_motion_provider_options"](
                provider_name="kling", segment_plan={"provider_options":{"model_name":"retired-luma","generate_audio":True,"duration_sec":9}},
                tags={"longform_profile":"cinematic_video_direction"}, shot_type="ambient_bg",
                text_chunk="test", aspect_ratio="9:16", duration_sec=5, reference_image_urls=[])
            self.assertEqual(opts["model_name"], "fal-ai/kling-video/v3/standard/image-to-video")
            self.assertIs(opts["generate_audio"], False)
            self.assertEqual(opts["duration_sec"], 5)
            self.assertEqual(opts["longform_profile"], "cinematic_video_direction")

    def test_unsupported_duration_fails(self):
        with patch.dict(os.environ, {"DF_RUNTIME_ENV":"dev","DF_DEV_CINEMATIC_KLING_MOTION":"true"}):
            with self.assertRaisesRegex(RuntimeError, "outside_certified_range"):
                ns["_build_motion_provider_options"](provider_name="kling", segment_plan={},
                    tags={"longform_profile":"cinematic_video_direction"}, shot_type="ambient_bg",
                    text_chunk="test", aspect_ratio="16:9", duration_sec=16, reference_image_urls=[])

if __name__ == "__main__":
    unittest.main()
