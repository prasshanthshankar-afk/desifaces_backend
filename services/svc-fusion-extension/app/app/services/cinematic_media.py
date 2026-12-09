"""DEV cinematic input preparation, without provider or billing side effects."""
from __future__ import annotations
import math
import subprocess
import tempfile
import wave
from pathlib import Path
from PIL import Image, ImageOps

def prepare_image(source, destination, aspect_ratio):
    sizes = {"9:16": (720,1280), "16:9": (1280,720), "1:1": (960,960)}
    if aspect_ratio not in sizes:
        raise ValueError("CINEMATIC_UNSUPPORTED_ASPECT_RATIO")
    width,height = sizes[aspect_ratio]
    with Image.open(source) as raw:
        image = ImageOps.exif_transpose(raw).convert("RGB")
        # Do not cut away an approved face, hand or product. Extend edges
        # using a blurred copy of the original, keeping all foreground pixels.
        from PIL import ImageFilter
        background = ImageOps.fit(image,(width,height),method=Image.Resampling.LANCZOS)
        background = background.filter(ImageFilter.GaussianBlur(radius=32))
        foreground = ImageOps.contain(image,(width,height),method=Image.Resampling.LANCZOS)
        background.paste(foreground,((width-foreground.width)//2,(height-foreground.height)//2))
        background.save(destination,format="PNG")

def speech_windows(source, planned_boundaries):
    """Choose low-energy cuts near existing shot boundaries, without dropping samples.
    Return exact contiguous windows in seconds. No changes to quoted units or shot count.
    """
    import array
    with tempfile.TemporaryDirectory() as td:
        pcm=Path(td)/"audio.wav"
        subprocess.run(["ffmpeg","-nostdin","-v","error","-y","-i",str(source),
            "-vn","-ac","1","-ar","16000","-c:a","pcm_s16le",str(pcm)],check=True,timeout=180)
        with wave.open(str(pcm),"rb") as w:
            rate=w.getframerate()
            samples=array.array("h",w.readframes(w.getnframes()))
    if not samples: raise ValueError("CINEMATIC_EMPTY_AUDIO")
    total=len(samples)/rate
    planned=list(planned_boundaries)
    if not planned or planned[0]!=0 or any(b<=a for a,b in zip(planned,planned[1:])):
        raise ValueError("CINEMATIC_INVALID_AUDIO_PLAN")
    if abs(planned[-1]-total)>1.1:
        raise ValueError("CINEMATIC_AUDIO_PLAN_DURATION_MISMATCH")
    edges=[0]
    for i, target in enumerate(planned[1:-1],start=1):
        lower=max(edges[-1]+0.5,target-0.45,total-30*(len(planned)-1-i))
        upper=min(edges[-1]+30,target+0.45,planned[i+1]-0.5,total-0.5)
        candidates=range(math.ceil(lower*100),math.floor(upper*100)+1)
        def score(t):
            k=round(t*rate/100)
            block=samples[max(0,k-rate//25):min(len(samples),k+rate//25)]
            return sum(abs(x) for x in block)/max(1,len(block))+abs(t/100-target)*20
        candidates=list(candidates)
        if not candidates: raise ValueError("CINEMATIC_NO_VALID_AUDIO_BOUNDARY")
        edges.append(min(candidates,key=score)/100)
    edges.append(total)
    if any(not 0.1<=b-a<=30 for a,b in zip(edges,edges[1:])):
        raise ValueError("CINEMATIC_AUDIO_WINDOW_LIMIT")
    return list(zip(edges,edges[1:]))
