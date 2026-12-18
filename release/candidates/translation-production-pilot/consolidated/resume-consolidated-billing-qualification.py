#!/usr/bin/env python3
"""Resume only the authenticated billing boundary of an already qualified release.

Reuses immutable receipts. Restores the same verified archive in an internal
Docker network; never starts workers, changes live data or activates production.
"""
import hashlib
import importlib.util
import json
import os
import re
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import traceback
from pathlib import Path

ROOT = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location("boundary", ROOT / "prepare-activation-boundary.py")
b = importlib.util.module_from_spec(spec)
spec.loader.exec_module(b)
q, f = b.q, b.f

PRIOR_SHA = "945ee85dda8c405c2753706ffcdd87072ec6b0f5"
EVIDENCE_SHA = "cc777ac1d9ed3949b049da203c2df7c358293bab"
PROTECTED = [("public", t) for t in (
    "billing_entitlements", "payment_plan_subscriptions", "apple_iap_transactions",
    "google_play_iap_purchases", "pricing_credit_accounts", "pricing_credit_ledger_events",
    "pricing_credit_reservations", "pricing_credit_lots"
)] + [("core", "users")]

JWT_SIGN = r'''
import base64, hashlib, hmac, json
def sign_hs256(claims, secret):
    def enc(value):
        return base64.urlsafe_b64encode(value).rstrip(b"=")
    header = enc(json.dumps({"alg":"HS256","typ":"JWT"}, separators=(",",":")).encode())
    payload = enc(json.dumps(claims, separators=(",",":")).encode())
    msg = header + b"." + payload
    return (msg + b"." + enc(hmac.new(secret.encode(), msg, hashlib.sha256).digest())).decode()
'''

BILLING_TEST = JWT_SIGN + r'''
import asyncio, os, re, sys, time, urllib.request, urllib.error
from decimal import Decimal
from urllib.parse import urlsplit
import asyncpg

class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None

def request(base, path, auth=None, direct=False):
    headers = {"Accept":"application/json"}
    if auth:
        headers["Authorization" if direct else "Cookie"] = ("Bearer " if direct else "df_access=") + auth
    req = urllib.request.Request(base+path, headers=headers, method="GET")
    try:
        with urllib.request.build_opener(NoRedirect()).open(req, timeout=25) as r:
            status = r.status
            if status != 200:
                return status, None
            return status, json.loads(r.read(4000000))
    except urllib.error.HTTPError as exc:
        return exc.code, None

async def main():
    assert __debug__ and os.getenv("DF_OFFLINE_PRICING_ACCEPTANCE") == "1"
    assert os.getenv("DF_PAYMENT_GATEWAY_ENABLED") == "false" and os.getenv("DF_GOOGLE_PLAY_IAP_ENABLE") == "false"
    assert urlsplit(os.environ["DATABASE_URL"]).hostname == "desifaces-db"
    assert os.getenv("JWT_ALG","HS256") == "HS256"
    webport, pricingport = map(int, sys.argv[2:4])
    assert all(1 <= x <= 65535 for x in (webport, pricingport))
    print("BILLING_RUNNER_INITIALIZED=PASS", flush=True)
    c = await asyncpg.connect(os.environ["DATABASE_URL"], server_settings={
        "default_transaction_read_only":"on","statement_timeout":"10000"})
    failures = []
    metrics = {}
    def gate(name, check):
        try:
            ok = bool(check())
        except Exception as exc:
            print("BILLING_GATE_EXCEPTION="+name+":"+type(exc).__name__, flush=True)
            ok = False
        print(name+"="+("PASS" if ok else "FAIL"), flush=True)
        if not ok:
            failures.append(name)
        return ok
    try:
        user = await c.fetchrow("SELECT id,country_code FROM core.users WHERE lower(email)=lower($1)",sys.argv[1])
        assert user is not None, "APPROVED_TEST_ACCOUNT_MISSING"
        print("BILLING_APPROVED_ACCOUNT_RESOLVED=PASS", flush=True)
        uid, now = str(user["id"]), int(time.time())
        claims = {"sub":uid,"iat":now,"exp":now+600,"iss":os.getenv("JWT_ISSUER","desifaces"),
                  "aud":os.getenv("JWT_AUDIENCE","desifaces_clients"),"token_type":"access","type":"access","roles":[]}
        token = sign_hs256(claims, os.environ["JWT_SECRET"])
        invalid = sign_hs256(claims, "offline-untrusted-key-"+str(now))
        web = "http://web:"+str(webport)+"/api/gateway/pricing"
        direct = "http://pricing:"+str(pricingport)
        path = "/api/payments/overview"
        def denied(label, base, auth=None, direct=False):
            status, _ = request(base, path, auth, direct)
            print("BILLING_HTTP_STATUS="+label+":"+str(status), flush=True)
            return status in (401,403)
        gate("AUTHENTICATED_BILLING_MISSING_AUTH_REJECTED", lambda:denied("WEB_MISSING",web))
        gate("AUTHENTICATED_BILLING_INVALID_SIGNATURE_REJECTED", lambda:denied("WEB_INVALID",web,invalid))
        # The production API has direct /pricing routes, so the service boundary
        # must also reject unauthenticated/invalid requests.
        gate("AUTHENTICATED_BILLING_API_MISSING_AUTH_REJECTED", lambda:denied("API_MISSING",direct,None,True))
        gate("AUTHENTICATED_BILLING_API_INVALID_SIGNATURE_REJECTED", lambda:denied("API_INVALID",direct,invalid,True))
        def fetch(label, path):
            status, data = request(web,path,token)
            print("BILLING_HTTP_STATUS="+label+":"+str(status), flush=True)
            metrics[label] = data
            return status == 200 and isinstance(data,dict)
        for label, path in (
            ("SUBSCRIPTION","/api/payments/subscriptions/current"),
            ("OVERVIEW","/api/payments/overview"),
            ("PLANS","/api/payments/plans/catalog"),
            ("TOPUPS","/api/payments/topups/catalog"),
            ("BALANCE","/api/credits/balance"),
        ):
            gate("AUTHENTICATED_BILLING_"+label+"_HTTP", lambda l=label,p=path:fetch(l,p))
        def entitlement():
            curr, over, plans, packs = (metrics[k] for k in ("SUBSCRIPTION","OVERVIEW","PLANS","TOPUPS"))
            pc=lambda v:str(v).strip().lower()
            return (all(str(x["user_id"])==uid for x in (curr,over,packs))
                    and pc(curr["plan_code"])==pc(over["plan_code"])==pc(plans["current_plan_code"])==pc(packs["current_plan_code"])
                    and over["currency"]==plans["currency"]==packs["currency"]
                    and re.fullmatch("[A-Z]{3}",over["currency"]) and bool(plans["items"]) and bool(packs["items"]))
        gate("AUTHENTICATED_BILLING_ENTITLEMENT_CATALOG",entitlement)
        wallet=await c.fetchrow("SELECT balance_credits,reserved_credits FROM public.pricing_credit_accounts WHERE user_id=$1",user["id"])
        def balance():
            value=metrics["BALANCE"]
            b,r=Decimal(str(wallet["balance_credits"])),Decimal(str(wallet["reserved_credits"]))
            return (Decimal(str(value["balance_credits"]))==b and Decimal(str(value["reserved_credits"]))==r
                    and Decimal(str(value["available_credits"]))==b-r)
        gate("AUTHENTICATED_BILLING_CREDIT_BALANCE", balance)
    finally:
        await c.close()
    print("AUTHENTICATED_BILLING_READONLY="+("FAIL" if failures else "PASS"), flush=True)
    if failures:
        raise SystemExit(2)
asyncio.run(main())
'''

def prior_failure(log):
    # Emit fixed labels only; never show raw private logs, JWTs or response bodies.
    if re.search(r"ModuleNotFoundError: No module named ['\"]jwt['\"]", log):
        return "MISSING_JWT_TEST_RUNNER_DEPENDENCY"
    if "ModuleNotFoundError:" in log:
        return "OTHER_TEST_RUNNER_IMPORT_ERROR"
    if "GATEWAY_AUTHORIZATION_REVIEW" in log:
        return "AUTHORIZATION_REVIEW"
    if re.search(r"BILLING_HTTP_\d+", log):
        return "BILLING_HTTP_FAILURE"
    return "PRIVATE_ERROR_UNCLASSIFIED"

def prior_check(p, qual, evidence, backup_sha):
    assert p["git_revision"] == PRIOR_SHA and p["activation_authorized"] is False
    assert p["cleanup"] is True and p["live_database_modified"] is False
    assert p["billing_readonly"] == "FAIL" and not p.get("error")
    assert p["qualification"] == str(qual) and p["evidence"] == str(evidence)
    assert p["backup_sha256"] == backup_sha
    assert p["migration"]["tables_preserved"] == 192 and p["migration"]["pilot_idempotent"] is True
    assert p["migration"]["pilot_effects"] == {"route_changed":True,"tts_revision_delta":1}
    pay = p["payment"]
    assert pay["issues"] == [] and pay["old_switches"] == pay["candidate_switches"] == {"apple":False,"google":False,"stripe":False}
    assert p["mount_resolution"]["unresolved"] == []

def restore_billing(db, backup, expected, pw, migration):
    clone=q.create("db",db["Image"],["--cpus","0.75","--memory","1g","--network-alias","desifaces-db",
        "--env-file",q.envfile("db",{"POSTGRES_USER":"desifaces_admin","POSTGRES_DB":"desifaces","POSTGRES_PASSWORD":pw})])
    for _ in range(60):
        if q.run(*q.D,"exec",clone,"pg_isready","-h","127.0.0.1","-U","desifaces_admin","-d","desifaces",check=False).returncode==0:
            break
        time.sleep(2)
    else:
        raise RuntimeError("ISOLATED_DATABASE_NOT_READY")
    with backup.open("rb") as src,(q.OUT/"private-restore.log").open("wb") as log:
        subprocess.run([*q.D,"exec","-i",clone,"pg_restore","--exit-on-error","--single-transaction",
            "--no-owner","--no-privileges","-U","desifaces_admin","-d","desifaces"],
            stdin=src,stdout=log,stderr=subprocess.STDOUT,timeout=900,check=True)
    restored=q.run(*q.D,"exec",clone,"pg_dump","--schema-only","--no-owner","--no-privileges","-U","desifaces_admin","-d","desifaces",timeout=120)
    assert b.normalize(restored)==b.normalize(expected),"RESTORED_SCHEMA_MISMATCH"
    before=b.fingerprint(clone,PROTECTED)
    route=q.PRE/"additive-pilot-route.sql"
    def apply(sql):
        q.run(*q.D,"exec","-i",clone,"psql","-X","-q","-v","ON_ERROR_STOP=1","-U","desifaces_admin","-d","desifaces",data=sql,timeout=180)
    apply(q.DDL.read_bytes())
    pilot_before=b.pilot_snapshot(clone)
    policy=b.pilot_trigger_policy(b.pilot_triggers(clone))
    apply(b"SET application_name='desifaces_prod_route_pilot_migration';\n"+route.read_bytes())
    effects=b.validate_pilot_transition(pilot_before,b.pilot_snapshot(clone),b.approved_route(route.read_text()),policy)
    assert effects==migration["pilot_effects"],"PILOT_EFFECT_DRIFT"
    b.compare_fingerprints(before,b.fingerprint(clone,PROTECTED),"REHEARSAL_MIGRATION_FINANCIAL_DRIFT")
    q.say("SAME_VERIFIED_BACKUP_RESTORED_AND_MIGRATED=PASS")
    return clone,before

def snapshots():
    return {n:q.inspect(n)["Id"] for n in q.run(*q.D,"ps","--format","{{.Names}}").decode().splitlines()}

def main():
    assert __debug__ and len(sys.argv)==6
    assert socket.gethostname().split(".")[0]==q.LOCK["production"]["host"]
    os.umask(0o077)
    q.CANDIDATE, qual, evidence, prior=map(lambda x:Path(x).resolve(),sys.argv[1:5])
    revision=sys.argv[5]
    assert re.fullmatch("[0-9a-f]{40}",revision)
    for p,prefix in zip((q.CANDIDATE,qual,evidence,prior),("desifaces-consolidated-stage-","desifaces-consolidated-pricing-recheck-","desifaces-final-cutover-evidence-","desifaces-activation-boundary-")):
        assert p.parent==q.HOME and p.name.startswith(prefix)
    q.OUT=Path(tempfile.mkdtemp(prefix="desifaces-billing-boundary-resume-",dir=q.HOME))
    q.say("BILLING_RESUME_DIRECTORY="+str(q.OUT))
    q.PLAN=q.jsonread(q.STAGE/"candidate-manifest.json")
    db=q.verify_live()
    q.LIVE_SNAPSHOT=snapshots()
    q.LIVE_VOLUMES={m["Name"] for n in q.LIVE_SNAPSHOT for m in q.inspect(n).get("Mounts",[]) if m["Type"]=="volume"}
    man=q.jsonread(q.CANDIDATE/"inactive-release-manifest.json")
    final=q.jsonread(q.CANDIDATE/"final-container-set.json")
    r=q.jsonread(qual/"qualification-receipt.json")
    e=q.jsonread(evidence/"cutover-evidence-receipt.json")
    pp=prior/"activation-boundary-receipt.json"
    p=q.jsonread(pp)
    q.validate_candidate(man,final,q.jsonread(q.CANDIDATE/"candidate-image-receipt.json"),db)
    f.check_receipt(r,man,q.CANDIDATE)
    assert e["automation_git_revision"]==EVIDENCE_SHA and e["candidate_manifest_sha256"]==r["candidate_manifest_sha256"]
    assert e["production_schema_baseline_match"] and e["activation_authorized"] is False
    backup=Path(e["backup"]["path"])
    assert backup==evidence/"production-precutover.dump" and q.digest(backup)==e["backup"]["sha256"]
    prior_check(p,qual,evidence,e["backup"]["sha256"])
    assert q.digest(q.DDL)==p["migration"]["ddl_sha256"] and q.digest(q.PRE/"additive-pilot-route.sql")==p["migration"]["route_sha256"]
    ingress=q.run("sudo","-n","cat","/etc/nginx/sites-enabled/desifaces-production-ingress.conf")
    assert hashlib.sha256(ingress).hexdigest()==p["topology"]["ingress_sha256"]==e["queue"]["ingress"]["ingress_config_sha256"]
    expected=(evidence/"current-production-schema.sql").read_bytes()
    actual=q.run(*q.D,"exec",q.LOCK["production"]["database_container"],"sh","-ec",'pg_dump --schema-only --no-owner --no-privileges --lock-wait-timeout=5000 -U "$POSTGRES_USER" -d "$POSTGRES_DB"',timeout=120)
    assert b.normalize(actual)==b.normalize(expected),"LIVE_SCHEMA_DRIFT"
    plan=Path(p["mount_resolution"]["plan"])
    assert plan==prior/"production-bind-plan.json" and q.digest(plan)==p["mount_resolution"]["sha256"]
    mounts=q.jsonread(plan)
    assert mounts["unresolved"]==[] and mounts["qualified_manifest_unchanged"] is True
    for action in mounts["actions"]:
        if action["source"] is not None:
            assert b.root_mount_type(action["source"]) in ("directory","regular file"),"RESOLVED_BIND_DRIFT"
    assert int(re.search(r"MemAvailable:\s+(\d+)",Path("/proc/meminfo").read_text()).group(1))>=8*1024*1024
    assert shutil.disk_usage("/").free>=15*1024**3
    q.say("PREVIOUS_MIGRATION_PAYMENT_AND_MOUNT_CERTIFICATION_RETAINED=PASS")
    cause=prior_failure((prior/"private-authenticated-billing.log").read_text(errors="replace"))
    q.say("PREVIOUS_BILLING_FAILURE_CLASS="+cause)
    out=dict(p)
    out.update(git_revision=revision,previous_boundary_receipt=str(pp),previous_boundary_sha256=q.digest(pp),
               previous_billing_failure_class=cause,billing_readonly="FAIL",billing_gates={},activation_authorized=False)
    try:
        q.PREFIX="df-billing-resume-"+secrets.token_hex(5)
        net=q.PREFIX+"-net"
        q.run(*q.D,"network","create","--internal","--label","desifaces.run="+q.PREFIX,net)
        q.NET=net
        ni=json.loads(q.run(*q.D,"network","inspect",net))[0]
        assert ni["Internal"] and not ni.get("Containers")
        pw=secrets.token_urlsafe(32)
        clone,before=restore_billing(db,backup,expected,pw,p["migration"])
        redis=q.inspect("df-redis-recovery-stage")
        q.create("redis",redis["Image"],["--cpus","0.2","--memory","256m","--network-alias","desifaces-redis"],["redis-server","--save","","--appendonly","no"])
        running=q.api_stack(man,final,pw,only={"pricing","core","web"})
        assert set(running)=={"pricing","core","web"} and all(q.RESULT.get(n+"_health")=="PASS" for n in running)
        assert q.RESULT.get("pricing_openapi")==q.RESULT.get("core_openapi")=="PASS"
        b.compare_fingerprints(before,b.fingerprint(clone,PROTECTED),"STARTUP_FINANCIAL_DRIFT")
        q.say("BILLING_STARTUP_FINANCIAL_RECORDS_UNCHANGED=PASS")
        proc=q.run(*q.D,"exec","-i",running["pricing"][0],"python","-",q.ACCOUNT,str(running["web"][1]),str(running["pricing"][1]),data=BILLING_TEST.encode(),timeout=420,check=False)
        (q.OUT/"private-authenticated-billing.log").write_bytes(proc.stdout+b"\n"+proc.stderr)
        for line in proc.stdout.decode(errors="replace").splitlines():
            if re.fullmatch(r"(AUTHENTICATED_[A-Z_]+|BILLING_(?:RUNNER_INITIALIZED|APPROVED_ACCOUNT_RESOLVED))=(PASS|FAIL)",line):
                q.say(line)
                key,value=line.split("=",1)
                out["billing_gates"][key]=value
            elif re.fullmatch(r"BILLING_HTTP_STATUS=[A-Z_]+:\d{3}",line) or re.fullmatch(r"BILLING_GATE_EXCEPTION=[A-Z_]+:[A-Za-z][A-Za-z0-9_]*",line):
                q.say(line)
        b.compare_fingerprints(before,b.fingerprint(clone,PROTECTED),"BILLING_READONLY_FINANCIAL_DRIFT")
        q.say("BILLING_READONLY_FINANCIAL_RECORDS_UNCHANGED=PASS")
        required={"BILLING_RUNNER_INITIALIZED","BILLING_APPROVED_ACCOUNT_RESOLVED",
                  "AUTHENTICATED_BILLING_MISSING_AUTH_REJECTED","AUTHENTICATED_BILLING_INVALID_SIGNATURE_REJECTED",
                  "AUTHENTICATED_BILLING_API_MISSING_AUTH_REJECTED","AUTHENTICATED_BILLING_API_INVALID_SIGNATURE_REJECTED",
                  "AUTHENTICATED_BILLING_ENTITLEMENT_CATALOG","AUTHENTICATED_BILLING_CREDIT_BALANCE","AUTHENTICATED_BILLING_READONLY"}
        required.update("AUTHENTICATED_BILLING_"+x+"_HTTP" for x in ("SUBSCRIPTION","OVERVIEW","PLANS","TOPUPS","BALANCE"))
        out["billing_readonly"]="PASS" if proc.returncode==0 and all(out["billing_gates"].get(k)=="PASS" for k in required) else "FAIL"
        if out["billing_readonly"]=="FAIL":
            q.say("AUTHENTICATED_BILLING_FAILURE_LOG="+str(q.OUT/"private-authenticated-billing.log"))
    except Exception as exc:
        out["error"]=type(exc).__name__
        (q.OUT/"private-resume-error.txt").write_text(traceback.format_exc())
        message=str(exc)
        q.say("BILLING_RESUME_ERROR="+(message if re.fullmatch("[A-Z][A-Z_0-9]{0,100}",message) else type(exc).__name__))
    finally:
        q.cleanup()
        q.verify_live()
        assert snapshots()==q.LIVE_SNAPSHOT,"LIVE_CONTAINER_IDENTITY_CHANGED"
        f.check_receipt(r,man,q.CANDIDATE)
        out["cleanup"]="OFFLINE_CLEANUP_REVIEW" not in q.BLOCKERS
        out["live_database_modified"]=False
        (q.OUT/"activation-boundary-receipt.json").write_text(json.dumps(out,indent=2))
        q.say("ACTIVATION_BOUNDARY_RECEIPT="+str(q.OUT/"activation-boundary-receipt.json"))
        q.say("PRODUCTION_CONTAINERS_UNCHANGED=PASS")
        q.say("LIVE_DATABASE_MODIFIED=NO")
        q.say("REAL_PROVIDER_OR_PAYMENT_TRANSACTION=NO")
        q.say("PRODUCTION_DEPLOYMENT=NOT_STARTED")
    return 0 if not out.get("error") and out["billing_readonly"]=="PASS" and out["cleanup"] else 2

def self_test():
    import base64
    import hmac
    import unittest
    class Tests(unittest.TestCase):
        def test_standard_library_signing(self):
            scope={}
            exec(JWT_SIGN,scope)
            token=scope["sign_hs256"]({"sub":"offline-test","exp":123},"synthetic")
            a,b,c=token.split(".")
            decode=lambda s:base64.urlsafe_b64decode(s+"="*((-len(s))%4))
            self.assertEqual(json.loads(decode(a)),{"alg":"HS256","typ":"JWT"})
            self.assertEqual(json.loads(decode(b)),{"sub":"offline-test","exp":123})
            self.assertTrue(hmac.compare_digest(decode(c),hmac.new(b"synthetic",(a+"."+b).encode(),hashlib.sha256).digest()))
            self.assertNotEqual(token,scope["sign_hs256"]({"sub":"offline-test","exp":123},"different"))
        def test_private_error_classification(self):
            self.assertEqual(prior_failure("ModuleNotFoundError: No module named 'jwt'"),"MISSING_JWT_TEST_RUNNER_DEPENDENCY")
            self.assertEqual(prior_failure("arbitrary sensitive message"),"PRIVATE_ERROR_UNCLASSIFIED")
        def test_embedded_probe_compiles(self):
            compile(BILLING_TEST,"billing_probe","exec")
            self.assertNotIn("import asyncpg,jwt",BILLING_TEST)
            self.assertIn("AUTHENTICATED_BILLING_API_INVALID_SIGNATURE_REJECTED",BILLING_TEST)
    result=unittest.TextTestRunner(verbosity=2).run(unittest.defaultTestLoader.loadTestsFromTestCase(Tests))
    return 0 if result.wasSuccessful() else 2

if __name__=="__main__":
    raise SystemExit(self_test() if sys.argv[1:]==["--self-test"] else main())
