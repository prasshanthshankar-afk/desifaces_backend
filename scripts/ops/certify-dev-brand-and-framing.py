#!/usr/bin/env python3
"""Offline certification of speech preparation and image composition, no vendor calls."""
import ast
import os
import re
import socket
import subprocess
import tempfile
from pathlib import Path
from xml.sax.saxutils import escape as _xml_escape
from xml.etree import ElementTree
import sys

def certify_brand(source):
    names={"_base_lang","_safe_ssml_text","_brand_spoken_text","_brand_ssml_text"}
    tree=ast.parse(source)
    selected=[n for n in tree.body if (isinstance(n,ast.FunctionDef) and n.name in names) or (isinstance(n,ast.Assign) and any(isinstance(t,ast.Name) and t.id=="_BRAND_PATTERN" for t in n.targets))]
    env={"re":re,"_xml_escape":_xml_escape}
    exec(compile(ast.Module(body=selected,type_ignores=[]),"<brand>","exec"),env)
    plain=env["_brand_spoken_text"]
    ssml=env["_brand_ssml_text"]
    original="Welcome to desifaces & human faces. DESIFACES.ai <example> mydesifaces."
    assert plain(original)=="Welcome to Desi Faces & human faces. Desi Faces dot A I <example> mydesifaces."
    parsed=ElementTree.fromstring("<root>"+ssml(original,"en-US")+"</root>")
    phonemes=parsed.findall("phoneme")
    assert len(phonemes)==2 and all(p.attrib=={"alphabet":"ipa","ph":"feɪsɪz"} and p.text=="Faces" for p in phonemes)
    assert "".join(parsed.itertext())==plain(original)
    assert "<phoneme" not in ssml(original,"hi-IN")
    assert "".join(ElementTree.fromstring("<root>"+ssml(original,"hi-IN")+"</root>").itertext())==plain(original)
    assert plain("human faces")=="human faces"
    assert plain(plain(original))==plain(original)
    print("BRAND_SPEECH_PAYLOAD=PASS",flush=True)

def certify_image():
    from PIL import Image
    import importlib.util
    spec=importlib.util.spec_from_file_location("candidate","/tmp/cinematic_media.py")
    module=importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    with tempfile.TemporaryDirectory() as td:
        p=Path(td)
        for w,h in [(1200,800),(800,1200),(960,960)]:
            im=Image.new("RGB",(w,h))
            # High-contrast texture across every source pixel, no blank margins.
            for x in range(w):
                for y in range(h):
                    im.putpixel((x,y),((x//20%2)*255,(y//20%2)*255,80))
            source=p/"source.png"; im.save(source)
            for ratio in ("16:9","9:16","1:1"):
                dest=p/"output.png"
                module.prepare_image(source,dest,ratio)
                with Image.open(dest) as out:
                    a,b=map(int,ratio.split(":"))
                    assert out.width*b==out.height*a
                    # Full-bleed source-only composition keeps constant blue channel.
                    assert out.getextrema()[2]==(80,80)
                    # Compare the complete output against independently computed
                    # proportional center-crop geometry, not edge color variance.
                    from PIL import ImageChops
                    scale=max(out.width/w,out.height/h)
                    crop_w,crop_h=out.width/scale,out.height/scale
                    expected=im.resize(out.size,Image.Resampling.LANCZOS,box=((w-crop_w)/2,(h-crop_h)/2,(w+crop_w)/2,(h+crop_h)/2))
                    assert ImageChops.difference(out,expected).getbbox() is None, (w,h,ratio,"not full-bleed source crop")
                    print(f"FRAME_CASE={w}x{h}->{ratio}:PASS",flush=True)
        print("SOURCE_FRAME_GEOMETRY=PASS",flush=True)

def main():
    if sys.argv[1:]==["--inside"]:
        certify_image()
        return
    assert socket.gethostname().split(".")[0]=="desifaces-dev"
    root=Path(__file__).resolve().parents[2]
    source=root/"services/svc-audio/app/app/services/tts_service.py"
    certify_brand(source.read_text())
    image=subprocess.check_output(["docker","inspect","df-svc-fusion-extension-worker","--format","{{.Image}}"],text=True).strip()
    media=root/"services/svc-fusion-extension/app/app/services/cinematic_media.py"
    subprocess.run(["docker","run","--rm","--pull=never","--network","none","-v",str(media)+":/tmp/cinematic_media.py:ro","-v",str(Path(__file__).resolve())+":/tmp/cert.py:ro","--entrypoint","python",image,"/tmp/cert.py","--inside"],check=True)
    print("OFFLINE_MEDIA_PREFLIGHT=PASS")
    print("NEW_PROVIDER_GENERATION=NO")
    print("PRODUCTION_TOUCHED=NO")

if __name__=="__main__":
    main()
