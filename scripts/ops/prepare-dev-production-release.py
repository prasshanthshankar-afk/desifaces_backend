#!/usr/bin/env python3
"""Prepare a pinned DEV web candidate and evidence for production reconciliation.
No live service replacement, live database writes, or provider generation.
Run only on desifaces-dev. Evidence files stay private on that host.
"""
import datetime
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import time
import uuid

BACKEND = "770c69f1521c2bf44d889c7a4e61b6c811601be2"
WEB = "35b641e4935f394f06bbd8a26174f8be3ee74eed"
WEB_BASE = "07b509857527965edd057ad28d87c9e860e38a3e"
ROOT = Path(__file__).resolve().parents[2]
WEB_REPO = Path.home() / "workspace/desifaces-web"
BASELINE = Path.home() / "desifaces-releases/longform-lifecycle-20261209/git-longform-20261211T211309Z-x1aca2wk/receipt.json"
EXPECTED_WEB_IMAGE = "sha256:ed7497a5a0b1ec25c62b6a18d57bcd76441e2792f7c5b6fb5b6d6c3358a2f290"

def run(*args, **kwargs):
    return subprocess.check_output(args, **kwargs)

def inspect(name):
    return json.loads(run("docker","inspect",name))[0]

def git(repo,*args):
    return run("git","-C",str(repo),*args).decode().strip()

def say(msg):
    print(msg,flush=True)

def audited_billing():
    # Reconcile the original nine settlements, not the mutable current
    # account balance. Each must have exactly one negative consumption.
    pairs=json.loads(os.environ["DF_CERT_RESERVATIONS"])
    ids=[(str(uuid.UUID(rid)),amount) for rid,amount in pairs]
    if len({rid for rid,_ in ids})!=9 or sorted(amount for _,amount in ids)!=[16]*6+[82]*2+[594]:
        raise RuntimeError("EXPECTED_NINE_AUDITED_RESERVATIONS_REQUIRED")
    values=",".join("('%s'::uuid,%d)" % pair for pair in ids)
    sql=f"""
BEGIN READ ONLY;
WITH expected(id,credits) AS (VALUES {values}),
actual AS (
 SELECT e.id,e.credits,r.status,
        count(l.id) FILTER (WHERE l.event_type='consume') AS consumes,
        coalesce(sum(l.credits_delta) FILTER (WHERE l.event_type='consume'),0) AS consumed
 FROM expected e LEFT JOIN public.pricing_credit_reservations r ON r.id=e.id
 LEFT JOIN public.pricing_credit_ledger_events l ON l.reservation_id=e.id
 GROUP BY e.id,e.credits,r.status
)
SELECT count(*) FILTER (WHERE status='committed' AND consumes=1 AND consumed=-credits),
       coalesce(sum(consumed),0)
FROM actual;
ROLLBACK;
"""
    rows=run("docker","exec","-i","desifaces-db","sh","-ec",
        'psql -X -qAt -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$POSTGRES_DB"',
        input=sql.encode()).decode().strip()
    if rows!="9|-854":
        raise RuntimeError("AUDITED_CONVERSATION_BILLING_MISMATCH")
    say("AUDITED_CONVERSATION_BILLING=PASS 9 settlements / 854 credits")

def main():
    if socket.gethostname().split(".")[0]!="desifaces-dev":
        raise SystemExit("DEV host required")
    os.umask(0o077)
    if git(ROOT,"status","--porcelain","--untracked-files=no"):
        raise RuntimeError("DIRTY_BACKEND_CHECKOUT")
    subprocess.run(["git","-C",str(ROOT),"merge-base","--is-ancestor",BACKEND,"HEAD"],check=True)
    # All production code and prior certification scripts must be unchanged.
    changed=git(ROOT,"diff","--name-only",BACKEND,"HEAD").splitlines()
    allowed={"scripts/ops/prepare-dev-production-release.py",
             "scripts/ops/activate-prepared-dev-web.py",
             "scripts/ops/rehearse-prod-database-backup.py"}
    if any(p not in allowed for p in changed):
        raise RuntimeError("UNEXPECTED_BACKEND_CHANGES")
    stamp=datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    out=Path.home()/f"desifaces-release-preparation-{stamp}-{uuid.uuid4().hex[:6]}"
    out.mkdir(mode=0o700)
    say("EVIDENCE_DIRECTORY="+str(out))
    previous=json.loads(BASELINE.read_text())
    for name, files in previous["source_files"].items():
        live=inspect(name)
        if live["Image"]!=previous["images"][name]:
            raise RuntimeError("BACKEND_IMAGE_DRIFT:"+name)
        for path,target in files.items():
            expected=run("git","-C",str(ROOT),"show",BACKEND+":"+path)
            if run("docker","exec",name,"cat",target)!=expected:
                raise RuntimeError("BACKEND_SOURCE_DRIFT:"+name+":"+path)
        say("BACKEND_SOURCE_PARITY="+name)
    for script in ("certify-dev-platform-readonly.py","certify-dev-pricing-isolated.py","certify-dev-brand-and-framing.py"):
        subprocess.run([sys.executable,str(ROOT/"scripts/ops"/script)],check=True)
    audited_billing()

    # Key-only configuration manifest. Do not serialize values or inspect logs.
    inventory={}
    for name in run("docker","ps","--format","{{.Names}}").decode().splitlines():
        if not (name.startswith("df-") or name in ("desifaces-db","desifaces-redis")):
            continue
        c=inspect(name)
        labels=c["Config"].get("Labels") or {}
        inventory[name]={"image":c["Image"],
            "revision":labels.get("org.opencontainers.image.revision"),
            "env_keys":sorted({x.split("=",1)[0] for x in c["Config"].get("Env") or []}),
            "networks":sorted(c["NetworkSettings"]["Networks"]),
            "mount_targets":sorted(m["Destination"] for m in c.get("Mounts",[]))}
    (out/"runtime-key-inventory.json").write_text(json.dumps(inventory,indent=2))
    with (out/"dev-schema.sql").open("wb") as f:
        subprocess.run(["docker","exec","desifaces-db","sh","-ec",
            'pg_dump -U "$POSTGRES_USER" -d "$POSTGRES_DB" --schema-only --no-owner --no-privileges --lock-wait-timeout=5000'],
            stdout=f,check=True)
    say("DEV_SCHEMA_AND_ENV_KEY_INVENTORY=PASS")

    current=inspect("df-web-dev")
    if not current["State"]["Running"] or current["Image"]!=EXPECTED_WEB_IMAGE:
        raise RuntimeError("UNEXPECTED_DEV_WEB_IMAGE")
    current_image=json.loads(run("docker","image","inspect",current["Image"]))[0]
    rev_container=(current["Config"].get("Labels") or {}).get("org.opencontainers.image.revision")
    rev_image=(current_image["Config"].get("Labels") or {}).get("org.opencontainers.image.revision")
    say("CURRENT_WEB_REVISION="+str(rev_image or rev_container or "unlabelled"))

    git(WEB_REPO,"fetch","origin","fix/dev-credit-balance-sync-20261215")
    subprocess.run(["git","-C",str(WEB_REPO),"merge-base","--is-ancestor",WEB,"FETCH_HEAD"],check=True)
    if git(WEB_REPO,"rev-parse",WEB+"^")!=WEB_BASE:
        raise RuntimeError("UNEXPECTED_WEB_PARENT")
    if git(WEB_REPO,"diff","--name-only",WEB_BASE,WEB)!="web/components/ProductShell.tsx":
        raise RuntimeError("UNEXPECTED_WEB_CHANGE_SCOPE")
    # Archive only committed files; do not touch the existing working tree.
    source=out/"source"
    source.mkdir()
    archive=out/"web-source.tar"
    with archive.open("wb") as f:
        subprocess.run(["git","-C",str(WEB_REPO),"archive","--format=tar",WEB,"web"],stdout=f,check=True)
    subprocess.run(["tar","-xf",str(archive),"-C",str(source)],check=True)
    archive.unlink()
    tag="desifaces-web-dev-cert:"+WEB[:12]
    log=out/"web-build.log"
    say("WEB_CANDIDATE_BUILD_STARTED")
    with log.open("wb") as f:
        subprocess.run(["docker","build","--label","org.opencontainers.image.revision="+WEB,
            "--build-arg","NEXT_PUBLIC_DF_UNIFIED_TRANSLATION_ENGINE_ENABLED=true",
            "-t",tag,str(source/"web")],stdout=f,stderr=subprocess.STDOUT,check=True)
    image=run("docker","image","inspect",tag,"--format","{{.Id}}").decode().strip()
    say("WEB_TYPECHECK_CONTRACT_TESTS_BUILD=PASS")
    # Startup smoke: no external network, no runtime credentials, no live mounts.
    candidate="df-web-dev-offline-cert-"+uuid.uuid4().hex[:10]
    try:
        run("docker","run","-d","--pull=never","--network","none","--name",candidate,image)
        probe="fetch('http://127.0.0.1:3000/auth/login',{signal:AbortSignal.timeout(3000)}).then(r=>{if(r.status!==200||!r.headers.get('content-type')?.includes('text/html'))process.exit(1)}).catch(()=>process.exit(1))"
        for _ in range(40):
            if subprocess.run(["docker","exec",candidate,"node","-e",probe],
                stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL).returncode==0:
                break
            time.sleep(2)
        else:
            raise RuntimeError("OFFLINE_WEB_STARTUP_FAILED")
    finally:
        subprocess.run(["docker","rm","-fv",candidate],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,check=False)
    if inspect("df-web-dev")["Id"]!=current["Id"]:
        raise RuntimeError("LIVE_WEB_CHANGED_DURING_PREPARATION")
    receipt={"backend_commit":BACKEND,"web_commit":WEB,"web_base":WEB_BASE,
        "web_previous_image":current["Image"],"web_previous_revision_image":rev_image,
        "web_previous_revision_container":rev_container,"candidate_image":image,
        "web_activated":False,"full_e2e_certified":False,"production_touched":False,
        "remaining":["prove deployed web source provenance","activate DEV web with rollback",
            "authenticated browser credit refresh and workflow verification",
            "production config and database compatibility rehearsal"]}
    (out/"receipt.json").write_text(json.dumps(receipt,indent=2))
    say("WEB_OFFLINE_STARTUP=PASS")
    say("CANDIDATE_IMAGE="+image)
    say("DEV_RELEASE_PREPARATION=PASS")
    say("DEV_WEB_ACTIVATED=NO")
    say("FULL_E2E_CERTIFIED=NO")
    say("PRODUCTION_TOUCHED=NO")
    say("RECEIPT="+str(out/"receipt.json"))

if __name__=="__main__":
    main()
