import ast
import importlib.util
import math
import subprocess
import tempfile
import unittest
import wave
from pathlib import Path
from array import array
from PIL import Image

ROOT=Path(__file__).resolve().parents[1]/"app/app"
spec=importlib.util.spec_from_file_location("cinematic_media",ROOT/"services/cinematic_media.py")
media=importlib.util.module_from_spec(spec)
spec.loader.exec_module(media)

class MediaTests(unittest.TestCase):
    def test_aspect_ratios(self):
        with tempfile.TemporaryDirectory() as td:
            src=Path(td)/"source.png"
            Image.new("RGB",(1120,832),(160,80,40)).save(src)
            for ratio,size in {"9:16":(720,1280),"16:9":(1280,720),"1:1":(960,960)}.items():
                dst=Path(td)/"prepared.png"
                media.prepare_image(src,dst,ratio)
                with Image.open(dst) as im:
                    self.assertEqual(im.size,size)
                    self.assertEqual(im.mode,"RGB")
                    self.assertEqual(im.getpixel((size[0]//2,size[1]//2)),(160,80,40))
    def test_speech_windows_contiguous_and_complete(self):
        with tempfile.TemporaryDirectory() as td:
            src=Path(td)/"voice.wav"
            rate=16000
            samples=array("h",(0 if 2.15<=i/rate<=2.35 else int(10000*math.sin(2*math.pi*220*i/rate)) for i in range(rate*5)))
            with wave.open(str(src),"wb") as w:
                w.setnchannels(1);w.setsampwidth(2);w.setframerate(rate);w.writeframes(samples.tobytes())
            windows=media.speech_windows(src,[0,2,5])
            self.assertEqual(windows[0][0],0)
            self.assertEqual(windows[0][1],windows[1][0])
            self.assertEqual(windows[-1][1],5)
            self.assertGreater(windows[0][1],2.15)
            self.assertLess(windows[0][1],2.35)
            self.assertAlmostEqual(sum(b-a for a,b in windows),5)
    def test_strict_composition_real_ffmpeg(self):
        import json
        from typing import Optional,Tuple
        tree=ast.parse((ROOT/"services/stitch_service.py").read_text())
        names={"normalize_cinematic_dialogue_mp4","_aspect_dimensions","_require_nonempty_file"}
        nodes=[n for n in tree.body if isinstance(n,ast.FunctionDef) and n.name in names]
        ns=dict(subprocess=subprocess,math=math,Path=Path,Optional=Optional,Tuple=Tuple,
            _run=lambda cmd:subprocess.run(cmd,check=True,stdout=subprocess.DEVNULL,stderr=subprocess.PIPE),
            _ffmpeg_threads=lambda:"1",_ffmpeg_preset=lambda:"ultrafast",_ffmpeg_crf=lambda:"28")
        exec(compile(ast.Module(body=nodes,type_ignores=[]),"stitch","exec"),ns)
        with tempfile.TemporaryDirectory() as td:
            source=str(Path(td)/"provider.mp4"); dest=str(Path(td)/"normalized.mp4")
            subprocess.run(["ffmpeg","-v","error","-y","-f","lavfi","-i","color=c=red:s=180x320:r=25:d=2.2","-f","lavfi","-i","sine=frequency=440:duration=2","-c:v","libx264","-c:a","aac",source],check=True)
            ns["normalize_cinematic_dialogue_mp4"](source,dest,aspect_ratio="9:16")
            streams=json.loads(subprocess.check_output(["ffprobe","-v","error","-show_streams","-of","json",dest]))["streams"]
            v=next(s for s in streams if s["codec_type"]=="video")
            a=next(s for s in streams if s["codec_type"]=="audio")
            self.assertEqual((v["width"],v["height"]),(1080,1920))
            self.assertAlmostEqual(float(a["duration"]),2,delta=.06)
            self.assertAlmostEqual(float(v["duration"]),float(a["duration"]),delta=.06)
            ns["normalize_cinematic_dialogue_mp4"](source,dest,aspect_ratio="16:9")
            streams=json.loads(subprocess.check_output(["ffprobe","-v","error","-show_streams","-of","json",dest]))["streams"]
            v=next(s for s in streams if s["codec_type"]=="video")
            a=next(s for s in streams if s["codec_type"]=="audio")
            self.assertEqual((v["width"],v["height"]),(1920,1080))
            self.assertAlmostEqual(float(a["duration"]),2,delta=.06)
            self.assertAlmostEqual(float(v["duration"]),float(a["duration"]),delta=.06)
            # Reproduce the observed real provider geometry, not just an ideal input.
            source=str(Path(td)/"provider-observed.mp4")
            subprocess.run(["ffmpeg","-v","error","-y","-f","lavfi","-i","color=c=blue:s=1120x832:r=25:d=2.4","-f","lavfi","-i","sine=frequency=440:duration=2","-c:v","libx264","-threads","1","-c:a","aac",source],check=True)
            for ratio, dimensions in (("16:9",(1920,1080)),("9:16",(1080,1920)),("1:1",(1080,1080))):
                ns["normalize_cinematic_dialogue_mp4"](source,dest,aspect_ratio=ratio)
                streams=json.loads(subprocess.check_output(["ffprobe","-v","error","-show_streams","-of","json",dest]))["streams"]
                v=next(s for s in streams if s["codec_type"]=="video")
                a=next(s for s in streams if s["codec_type"]=="audio")
                self.assertEqual((v["width"],v["height"]),dimensions)
                self.assertAlmostEqual(float(a["duration"]),2,delta=.06)
                self.assertAlmostEqual(float(v["duration"]),float(a["duration"]),delta=.06)

if __name__=="__main__": unittest.main()
