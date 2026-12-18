#!/usr/bin/env python3
"""Verify the source lock against Git objects on the source repository host."""
import json
from pathlib import Path
import re
import subprocess
import sys

def main():
    assert __debug__ and len(sys.argv)==4
    repo=Path(sys.argv[1]).resolve()
    automation=sys.argv[2]
    directory=sys.argv[3]
    assert re.fullmatch(r"[a-f0-9]{40}",automation)
    assert directory=="release/candidates/translation-production-pilot/consolidated"
    def git(*args):
        return subprocess.check_output(["git","-C",str(repo),*args],text=True).strip()
    lock=json.loads(git("show",automation+":"+directory+"/pricing-contract-lock.json"))
    release=json.loads(git("show",automation+":"+directory+"/release-lock.json"))
    revision=lock["revision"]
    assert revision==release["backend"]["saved_workflow_source_base"]
    assert git("rev-parse",revision+"^{commit}")==revision
    for role in ("face","pricing"):
        for module,entry in lock[role].items():
            assert git("rev-parse",revision+":"+entry["path"])==entry["blob"]
            print("GIT_CONTRACT_BLOB_VERIFIED="+module+":"+entry["blob"],file=sys.stderr)
    print("GIT_PRICING_SOURCE_LOCK=PASS",file=sys.stderr)
if __name__=="__main__":main()
