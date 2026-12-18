#!/usr/bin/env python3
"""Repeat only failed pricing settlement qualification on the exact staged set."""
import importlib.util
import json
import os
import re
import secrets
import shutil
import socket
import sys
import tempfile
from pathlib import Path

ROOT=Path(__file__).resolve().parent
spec=importlib.util.spec_from_file_location("q",ROOT/"qualify-consolidated-release.py")
q=importlib.util.module_from_spec(spec);spec.loader.exec_module(q)

def main():
    assert __debug__
    assert socket.gethostname().split(".")[0]==q.LOCK["production"]["host"]
    assert len(sys.argv)==4
    automation_revision=sys.argv[3]
    assert re.fullmatch(r"[0-9a-f]{40}",automation_revision)
    os.umask(0o077)
    q.CANDIDATE=Path(sys.argv[1]).resolve()
    prior=Path(sys.argv[2]).resolve()
    assert q.CANDIDATE.parent==q.HOME and q.CANDIDATE.name.startswith("desifaces-consolidated-stage-")
    assert prior.parent==q.HOME and prior.name.startswith("desifaces-consolidated-qualification-")
    q.OUT=Path(tempfile.mkdtemp(prefix="desifaces-consolidated-pricing-recheck-",dir=q.HOME))
    q.say("PRICING_RECHECK_DIRECTORY="+str(q.OUT))
    q.PLAN=q.jsonread(q.STAGE/"candidate-manifest.json")
    db=q.verify_live()
    q.LIVE_SNAPSHOT={n:q.inspect(n)["Id"] for n in q.run(*q.D,"ps","--format","{{.Names}}").decode().splitlines()}
    q.LIVE_VOLUMES={m.get("Name") for n in q.LIVE_SNAPSHOT for m in q.inspect(n).get("Mounts",[]) if m["Type"]=="volume"}
    r=q.jsonread(prior/"qualification-receipt.json")
    assert Path(r["candidate_directory"]).resolve()==q.CANDIDATE
    assert r["activation_authorized"] is False and r["production_deployment"]=="NOT_STARTED"
    assert r["live_db_writes_by_this_script"] is False
    assert r["results"]["isolated_real_pricing_api"]=="FAIL"
    assert all(v=="PASS" for k,v in r["results"].items() if k!="isolated_real_pricing_api")
    man=q.jsonread(q.CANDIDATE/"inactive-release-manifest.json")
    final=q.jsonread(q.CANDIDATE/"final-container-set.json")
    receipt=q.jsonread(q.CANDIDATE/"candidate-image-receipt.json")
    q.validate_candidate(man,final,receipt,db)
    filenames={"inactive-release-manifest.json","final-container-set.json","candidate-image-receipt.json"}|{v["env_file"] for v in man["services"].values()}
    hashes=r["candidate_manifest_sha256"]
    assert set(hashes)==filenames
    assert all(Path(k).name==k and q.digest(q.CANDIDATE/k)==v for k,v in hashes.items())
    q.say("PREVIOUS_QUALIFICATION_EXACT_MANIFEST_PARITY=PASS")
    q.say("PREVIOUS_NONPRICING_TESTS_RETAINED="+str(len(r["results"])-1))
    avail=int(re.search(r"MemAvailable:\s+(\d+)",Path("/proc/meminfo").read_text()).group(1))
    if avail<8*1024*1024 or shutil.disk_usage("/").free<15*1024**3 or os.getloadavg()[0]>max(2,os.cpu_count()/2):
        raise RuntimeError("INSUFFICIENT_PRODUCTION_RESOURCE_HEADROOM")
    passed=False
    try:
        q.PREFIX="df-pricing-recheck-"+secrets.token_hex(5)
        net=q.PREFIX+"-net"
        q.run(*q.D,"network","create","--internal","--label","desifaces.run="+q.PREFIX,net)
        q.NET=net
        ni=json.loads(q.run(*q.D,"network","inspect",net))[0]
        assert ni["Internal"] and not ni.get("Containers")
        pw=secrets.token_urlsafe(32)
        q.restore(db["Image"],pw)
        redis=q.inspect("df-redis-recovery-stage")
        q.create("redis",redis["Image"],["--cpus","0.2","--memory","256m","--network-alias","desifaces-redis"],["redis-server","--save","","--appendonly","no"])
        running=q.api_stack(man,final,pw,only={"pricing","face"})
        assert q.RESULT.get("pricing_health")=="PASS" and q.RESULT.get("pricing_openapi")=="PASS"
        p=q.run_current_pricing(running)
        (q.OUT/"private-pricing-acceptance.log").write_bytes(p.stdout+b"\n"+p.stderr)
        # The acceptance script emits bounded non-secret catalog identifiers,
        # status codes and gate names. Never return raw traceback or env values.
        for line in p.stdout.decode(errors="replace").splitlines():
            if len(line)<1000 and re.match(r"^[A-Z_][A-Z0-9_]*(?:=|$)",line):q.say(line)
        passed=p.returncode==0 and b"REAL_PRICEBOOK_RESERVATION_LEDGER_API_ACCEPTANCE=PASS" in p.stdout
        if not passed:
            for line in p.stderr.decode(errors="replace").splitlines():
                if re.fullmatch(r"RuntimeError: [A-Za-z0-9_:. -]{1,200}",line):
                    q.say("PRICING_FAILURE="+line)
                elif re.fullmatch(r"  File \"<stdin>\", line \d+, in \w+",line):
                    q.say(line.strip())
            q.say("PRIVATE_PRICING_LOG="+str(q.OUT/"private-pricing-acceptance.log"))
    except Exception as exc:
        passed=False
        (q.OUT/"private-error.txt").write_text(str(exc))
        q.say("PRICING_RECHECK_ERROR="+type(exc).__name__)
    finally:
        q.cleanup()
        try:
            q.verify_live()
            now={n:q.inspect(n)["Id"] for n in q.run(*q.D,"ps","--format","{{.Names}}").decode().splitlines()}
            assert now==q.LIVE_SNAPSHOT
            assert all(q.digest(q.CANDIDATE/k)==v for k,v in hashes.items())
            q.say("LIVE_PRODUCTION_CONTAINERS_UNCHANGED=PASS")
        except Exception:
            passed=False
            q.say("LIVE_PRODUCTION_CONTAINERS_UNCHANGED=REVIEW")
        if "OFFLINE_CLEANUP_REVIEW" in q.BLOCKERS:passed=False
        # Merge the evidence only if the exact manifests and immutable images
        # were rechecked, never authorize activation here.
        results=dict(r["results"])
        results["isolated_real_pricing_api"]="PASS" if passed else "FAIL"
        blockers=set(r["blockers"])
        if passed:blockers-={"EXACT_CANDIDATE_PRICING_API_LEDGER","ISOLATED_GATE:isolated_real_pricing_api"}
        output={**r,"results":results,"blockers":sorted(blockers),"prior_qualification_receipt":str(prior/"qualification-receipt.json"),
                "qualification_automation_git_revision":automation_revision,"pricing_contract_git_revision":q.jsonread(ROOT/"pricing-contract-lock.json")["revision"],
                "pricing_contract_lock_sha256":q.digest(ROOT/"pricing-contract-lock.json"),
                "pricing_acceptance_script_sha256":q.digest(ROOT/"real-pricing-api-acceptance.py"),
                "isolated_candidate_acceptance":"PASS" if passed else "FAIL","activation_authorized":False,"production_deployment":"NOT_STARTED"}
        (q.OUT/"qualification-receipt.json").write_text(json.dumps(output,indent=2))
        q.say("EXACT_CANDIDATE_PRICING_API_LEDGER="+("PASS" if passed else "FAIL"))
        q.say("EXACT_CANDIDATE_ISOLATED_ACCEPTANCE="+("PASS" if passed else "FAIL"))
        q.say("REMAINING_LIVE_RELEASE_GATES="+json.dumps(sorted(blockers)))
        q.say("RECEIPT="+str(q.OUT/"qualification-receipt.json"))
        q.say("LIVE_DATABASE_MODIFIED_BY_RELEASE=NO")
        q.say("PRODUCTION_DEPLOYMENT=NOT_STARTED")
    return 0 if passed else 2

if __name__=="__main__":sys.exit(main())
