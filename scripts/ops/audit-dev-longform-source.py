#!/usr/bin/env python3
"""Read-only source parity audit for the DEV longform release.

Run on desifaces-dev from the checked-out release branch. Never exports
environment variables, database records, credentials, or container configs.
Only explicitly allowlisted Python source files are collected. Review the
resulting source diffs before committing runtime-only differences to Git.
"""
import difflib
import hashlib
import json
import os
from pathlib import Path
import socket
import subprocess
import tempfile

ROOT = Path(__file__).resolve().parents[2]
P = "services/svc-pricing/app/app/"
F = "services/svc-fusion-extension/app/app/"
C = "services/shared/python/desifaces_shared/pricing/client.py"
SERVICES = {
    "df-svc-pricing": {
        P+"api/routes/reservations.py": "/app/app/api/routes/reservations.py",
        P+"services/reservations/reservation_service.py": "/app/app/services/reservations/reservation_service.py",
    },
    "df-svc-pricing-reservation-expirer": {
        P+"workers/reservation_expirer.py": "/app/app/workers/reservation_expirer.py",
        P+"services/reservations/reservation_service.py": "/app/app/services/reservations/reservation_service.py",
    },
    "df-svc-fusion-extension-worker": {
        F+"workers/longform_worker.py": "/app/app/workers/longform_worker.py",
        F+"services/longform_reservation_lease.py": "/app/app/services/longform_reservation_lease.py",
        F+"services/longform_orchestrator.py": "/app/app/services/longform_orchestrator.py",
        C: None,
    },
    "df-svc-fusion-extension-stitch-worker": {
        F+"workers/stitch_worker.py": "/app/app/workers/stitch_worker.py",
        F+"workers/v3_scene_coordinator.py": "/app/app/workers/v3_scene_coordinator.py",
        F+"services/longform_reservation_lease.py": "/app/app/services/longform_reservation_lease.py",
        F+"services/longform_orchestrator.py": "/app/app/services/longform_orchestrator.py",
        F+"services/stitch_service.py": "/app/app/services/stitch_service.py",
        C: None,
    },
}

def run(*args):
    return subprocess.check_output(args)

def digest(data):
    return hashlib.sha256(data).hexdigest()

def main():
    if socket.gethostname().split(".")[0] != "desifaces-dev":
        raise SystemExit("DEV host required")
    os.umask(0o077)
    ref = run("git","-C",str(ROOT),"rev-parse","HEAD").decode().strip()
    out = Path(tempfile.mkdtemp(prefix="desifaces-source-audit-",dir=Path.home()))
    report = {"commit":ref,"files":[]}
    for service, files in SERVICES.items():
        image = run("docker","inspect","--format","{{.Image}}",service).decode().strip()
        for path, target in files.items():
            if target is None:
                target = run("docker","exec",service,"python","-c",
                    "import os; import desifaces_shared.pricing.client as c; print(os.path.realpath(c.__file__))").decode().strip()
                if not target.startswith(("/app/","/repo/")) or not target.endswith("/pricing/client.py"):
                    raise RuntimeError("Unexpected client location")
            baseline = run("git","-C",str(ROOT),"show",ref+":"+path)
            dest = out/service/path
            dest.parent.mkdir(parents=True,exist_ok=True)
            subprocess.run(["docker","cp",service+":"+target,str(dest)],check=True,stdout=subprocess.DEVNULL)
            live = dest.read_bytes()
            compile(live,path,"exec")
            same = live == baseline
            item = dict(service=service,image=image,path=path,target=target,
                        git_sha256=digest(baseline),live_sha256=digest(live),match=same)
            report["files"].append(item)
            print(("MATCH " if same else "DRIFT ")+service+" "+path,flush=True)
            if not same:
                diff = "".join(difflib.unified_diff(baseline.decode().splitlines(True),
                    live.decode().splitlines(True),fromfile="git/"+path,tofile="live/"+service+"/"+path))
                dest.with_suffix(".py.diff").write_text(diff)
    (out/"manifest.json").write_text(json.dumps(report,indent=2))
    print("AUDIT_DIRECTORY="+str(out))
    print("SOURCE_DRIFT_COUNT="+str(sum(not x["match"] for x in report["files"])))
    print("LIVE_SERVICES_CHANGED=NO")

if __name__ == "__main__":
    main()
