#!/usr/bin/env python3
"""Run genuine Stripe test Checkout/Portal flows against exact candidate and temporary DEV DB.

No production access. No live DEV application writes. No public listener.
Stripe event objects are retrieved from the dedicated test account and delivered
to the actual candidate ASGI webhook route with an isolated locally generated
signature. This verifies handling, not Stripe-to-public-ingress delivery.
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import hmac
import json
import os
import re
import secrets
import socket
import stat
import subprocess
import sys
import tempfile
import time
from decimal import Decimal
from pathlib import Path
from uuid import UUID, uuid4

PREP_SHA = "965043dcb1a1be8bba8a402afe6c18e5fcc82530"
ACCOUNT = "acct_1UoSA0A3hT2FsS49"
LIVE = "acct_1TIIxvPA22bn06oY"
IMAGE = "sha256:6c3115f77d96d91714a2357593a2dcdf3e99566f91c01d5ec09e1597805c1376"
PREPARATION = Path.home() / "desifaces-stripe-sandbox-certification-e_ffh9tq/sandbox-preparation-receipt.json"
MARKER = "desifaces-billing-certification-v1"
BLOBS = {
    "api/routes/payment_webhooks.py": "760620018d3ca5dc9d6167bc95d12b6c18e80137",
    "api/routes/payments.py": "d827480c78f0e41bbd5a949a09f9dda9810c1285",
    "services/gateways/stripe_gateway.py": "9bf8a002d12428fc60535e4f4f042e3f9e74be64",
}
RET = "https://example.com/desifaces-sandbox-certification"
STAGES = []

def need(ok, why):
    if not ok:
        raise RuntimeError(why)

def emit(key, value="PASS"):
    print(key + "=" + (value if isinstance(value, str) else json.dumps(value, sort_keys=True, default=str)), flush=True)

def passed(key):
    STAGES.append(key)
    emit(key)

def secure_read(path):
    st = path.lstat()
    need(stat.S_ISREG(st.st_mode) and st.st_uid == os.getuid() and not st.st_mode & 0o077,
         "PRIVATE_FILE_PERMISSIONS")
    return json.loads(path.read_text())

def blob(data):
    return hashlib.sha1(b"blob "+str(len(data)).encode()+b"\0"+data).hexdigest()

def command(*args, data=None, timeout=90, check=True):
    p = subprocess.run(args, input=data, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout)
    if check and p.returncode:
        raise RuntimeError("DOCKER_COMMAND_FAILED:" + str(args[1]))
    return p

def inspect(name):
    return json.loads(command("docker", "inspect", name).stdout)[0]

def envfile(path, values):
    for k,v in values.items():
        need(re.fullmatch("[A-Z_][A-Z0-9_]*",k) and isinstance(v,str) and not any(x in v for x in "\n\r\x00"), "ENV_INVALID")
    path.write_text("".join(k+"="+v+"\n" for k,v in sorted(values.items())))
    path.chmod(0o600)
    return str(path)

def verify_preparation(p):
    need(p.get("git_sha")==PREP_SHA and p.get("candidate_image")==IMAGE and p.get("source_blobs")==BLOBS
         and p.get("sandbox_account")==ACCOUNT and p.get("activation_allowed") is False, "PREPARATION_RECEIPT_DRIFT")
    need(len(p.get("catalog",{}))==14 and set(p.get("portals",{}))=={"management","acknowledged_plan_change"}
         and len(set(p["portals"].values()))==2, "PREPARATION_CATALOG_DRIFT")
    for k,row in p["catalog"].items():
        need(k==row["code"]+":"+row["currency"] and row["currency"] in ("USD","INR")
             and type(row["amount_minor"]) is int and row["amount_minor"]>0
             and re.fullmatch("price_[A-Za-z0-9]+",row["price_id"]), "PRICE_RECEIPT_INVALID")

def validate_url(value, host):
    from urllib.parse import urlsplit
    u=urlsplit(value)
    need(u.scheme=="https" and u.netloc==host and not u.username and not u.password, "HOSTED_URL_INVALID")
    return value

def signing(secret, body, timestamp):
    return "t="+str(timestamp)+",v1="+hmac.new(secret.encode(),str(timestamp).encode()+b"."+body,hashlib.sha256).hexdigest()

def declined_intent_matches(obj, intent_id, customer_id, amount, marker):
    return (obj.get("id")==intent_id and obj.get("livemode") is False
            and obj.get("customer")==customer_id and obj.get("amount")==amount
            and obj.get("currency")=="usd" and obj.get("status")=="requires_payment_method"
            and obj.get("amount_received")==0
            and (obj.get("metadata") or {}).get("df_certification_token")==marker
            and (obj.get("last_payment_error") or {}).get("code")=="card_declined")


def refund_matches(refund, intent_id, charge_id, amount):
    # Stripe Refund objects do not have a mandatory livemode attribute. The
    # parent PaymentIntent, Charge and event independently attest test mode.
    return (refund.get("object")=="refund" and refund.get("livemode",False) is False
            and refund.get("payment_intent")==intent_id and refund.get("charge")==charge_id
            and refund.get("amount")==amount and refund.get("currency")=="usd"
            and refund.get("status")=="succeeded"
            and re.fullmatch(r"re_[A-Za-z0-9]+",refund.get("id") or "") is not None)


def self_test():
    assert signing("whsec_fixture",b"{}",1700000000).startswith("t=1700000000,v1=")
    val=validate_url("https://checkout.stripe.com/c/pay/test","checkout.stripe.com")
    assert val.startswith("https://checkout.stripe.com/")
    try:
        validate_url("https://checkout.stripe.com.evil.example/","checkout.stripe.com")
    except RuntimeError: pass
    else: raise AssertionError("url validation")
    assert ACCOUNT!=LIVE
    fixture={"id":"pi_test", "livemode":False, "customer":"cus_test", "amount":999,
             "currency":"usd", "status":"requires_payment_method", "amount_received":0,
             "metadata":{"df_certification_token":"test"},"last_payment_error":{"code":"card_declined"}}
    assert declined_intent_matches(fixture,"pi_test","cus_test",999,"test")
    for key,value in (("id","pi_other"),("livemode",True),("customer","cus_other"),
                      ("amount",1000),("currency","inr"),("status","succeeded"),("amount_received",999),
                      ("metadata",{}),("last_payment_error",{})):
        assert not declined_intent_matches({**fixture,key:value},"pi_test","cus_test",999,"test")
    emit("DECLINE_EXACT_EVENT_CORRELATION_SELF_TEST")
    refund={"id":"re_test","object":"refund","payment_intent":"pi_test","charge":"ch_test",
            "amount":999,"currency":"usd","status":"succeeded"}
    assert refund_matches(refund,"pi_test","ch_test",999)
    for key,value in (("livemode",True),("payment_intent","pi_other"),("charge","ch_other"),
                      ("amount",998),("currency","inr"),("status","pending")):
        assert not refund_matches({**refund,key:value},"pi_test","ch_test",999)
    emit("REFUND_RESPONSE_WITHOUT_LIVEMODE_SELF_TEST")
    emit("SANDBOX_E2E_RUNNER_SELF_TEST")

def host_main(resume=None):
    need(socket.gethostname().split(".")[0]=="desifaces-dev", "WRONG_DEV_HOST")
    need(resume or sys.stdin.isatty(), "INTERACTIVE_TERMINAL_REQUIRED")
    if resume:
        need(len(resume)==2 and len(set(resume))==2 and all(
            re.fullmatch(r"cs_test_[A-Za-z0-9]+",x) for x in resume),"RESUME_TEST_SESSION_IDS")

    pre=secure_read(PREPARATION)
    verify_preparation(pre)
    credential=secure_read(Path.home()/".desifaces-secrets/stripe-billing-certification-sandbox.json")
    key=credential.get("secret_key","")
    need(credential.get("purpose")==MARKER and credential.get("account_id")==ACCOUNT
         and re.fullmatch(r"(sk|rk)_test_[A-Za-z0-9_]+", key), "SANDBOX_CREDENTIAL_IDENTITY")
    # Never inspect or export the DEV app's credentials. Only use its image ID and paths.
    source_db=inspect("desifaces-db")
    running=inspect("df-svc-pricing")
    need(source_db["State"]["Running"] and running["State"]["Running"], "DEV_SERVICES_NOT_RUNNING")
    base=command("docker","image","inspect",IMAGE)
    need(json.loads(base.stdout)[0]["Id"]==IMAGE, "CANDIDATE_IMAGE_MISSING")
    # Runtime: verify three exact source files before network is enabled.
    probe="import json,pathlib,hashlib\np="+repr(list(BLOBS))+"\na={}\nfor f in p:\n b=(pathlib.Path('/app/app')/f).read_bytes();a[f]=hashlib.sha1(b'blob '+str(len(b)).encode()+b'\\0'+b).hexdigest()\nprint(json.dumps(a))"
    out=command("docker","run","--rm","--network","none","--entrypoint","python",IMAGE,"-c",probe).stdout
    need(json.loads(out)==BLOBS,"CANDIDATE_RUNTIME_BLOB_DRIFT")
    emit("EXACT_SANDBOX_CANDIDATE_SOURCE_LOCK")
    root=Path(tempfile.mkdtemp(prefix="desifaces-stripe-e2e-",dir=Path.home()))
    emit("SANDBOX_E2E_DIRECTORY",str(root))
    token=uuid4().hex[:12]
    db="df-stripe-cert-db-"+token
    runner="df-stripe-cert-runner-"+token
    net="df-stripe-cert-net-"+token
    dbname="stripe_cert_"+token
    label="desifaces.stripe.certification="+token
    passwd=secrets.token_hex(24)
    jwtsecret=secrets.token_hex(32)
    webhook="whsec_"+secrets.token_hex(32)
    outdir=root/"result";outdir.mkdir(mode=0o700)
    paths=[x.split("=",1)[1] for x in running["Config"].get("Env",[]) if x.startswith("PYTHONPATH=")]
    py=paths[0] if paths else "/app"
    need(len(paths)<=1 and len(py)<1000 and all(re.fullmatch(r"/[A-Za-z0-9_/.-]+",part) for part in py.split(":") if part),"PYTHONPATH_REVIEW")
    py=py.rstrip(":")+":/app"
    dbfile=root/"db.env";appfile=root/"app.env"
    envfile(dbfile,{"POSTGRES_USER":"desifaces_admin","POSTGRES_DB":dbname,"POSTGRES_PASSWORD":passwd})
    # Explicitly do not reuse existing service env, credentials, or mount paths.
    planmap={}
    for r in pre["catalog"].values():
        if r["interval"]:
            planmap.setdefault(r["code"],{"tier_code":r["code"].split("_")[0],"interval":r["interval"],"prices":{}})["prices"][r["currency"]]=r["price_id"]
    envfile(appfile,{
        "DF_PLAN_PRICE_MAP_JSON":json.dumps(planmap,separators=(",",":")),
        "DATABASE_URL":f"postgresql://desifaces_admin:{passwd}@stripe-cert-db:5432/{dbname}",
        "DF_DATABASE_URL":f"postgresql://desifaces_admin:{passwd}@stripe-cert-db:5432/{dbname}",
        "DF_PAYMENT_GATEWAY_ENABLED":"true","DF_PAYMENT_GATEWAY_PROVIDER":"stripe",
        "STRIPE_SECRET_KEY":key,"STRIPE_PUBLISHABLE_KEY":"","STRIPE_WEBHOOK_SECRET":webhook,
        "STRIPE_API_VERSION":"2025-03-31.basil","STRIPE_BILLING_PORTAL_ENABLED":"true",
        "DF_STRIPE_PORTAL_MANAGEMENT_CONFIG_ID":pre["portals"]["management"],
        "DF_STRIPE_PORTAL_PLAN_CHANGE_CONFIG_ID":pre["portals"]["acknowledged_plan_change"],
        "DF_PAYMENT_SUCCESS_URL_BASE":RET,"DF_PAYMENT_CANCEL_URL_BASE":RET,
        "DF_APPLE_IAP_ENABLE":"false","DF_GOOGLE_PLAY_IAP_ENABLE":"false",
        "DF_NOTIFICATIONS_URL":"","DF_CORE_URL":"","SVC_CORE_URL":"",
        "DF_NOTIFICATIONS_BEARER":"","SVC_TO_SVC_BEARER":"","DF_PRICING_INTERNAL_BEARER":"",
        "JWT_SECRET":jwtsecret,"JWT_HMAC_SECRET":jwtsecret,"JWT_ALG":"HS256",
        "JWT_ISSUER":"desifaces","JWT_AUDIENCE":"desifaces_clients",
        "REQUIRE_AUTH":"true","REQUIRE_X_USER_ID":"true","DB_POOL_MIN_SIZE":"1","DB_POOL_MAX_SIZE":"4",
        "PYTHONPATH":py,"PYTHONDONTWRITEBYTECODE":"1","HTTP_PROXY":"","HTTPS_PROXY":"","ALL_PROXY":"","NO_PROXY":"*",
        "STRIPE_CERT_CATALOG":json.dumps(pre["catalog"],separators=(",",":")),
        "STRIPE_CERT_TOKEN":token,"STRIPE_CERT_DB":dbname,"STRIPE_CERT_SANDBOX_ACCOUNT":ACCOUNT,
        "STRIPE_CERT_RESUME_SESSIONS":json.dumps(resume or []),
    })
    def remove_owned(name):
        p=command("docker","inspect",name,check=False)
        if p.returncode:return
        obj=json.loads(p.stdout)[0]
        if obj["Config"]["Labels"].get("desifaces.stripe.certification")!=token:
            raise RuntimeError("CLEANUP_OWNERSHIP_REVIEW")
        command("docker","rm","-f","-v",name,timeout=60)
    try:
        command("docker","network","create","--label",label,net)
        command("docker","run","-d","--name",db,"--label",label,"--network",net,"--network-alias","stripe-cert-db",
                "--env-file",str(dbfile),source_db["Image"],timeout=120)
        for _ in range(60):
            if command("docker","exec",db,"pg_isready","-U","desifaces_admin","-d",dbname,check=False).returncode==0:
                break
            time.sleep(2)
        else: raise RuntimeError("CLONE_DB_NOT_READY")
        need(not inspect(db)["HostConfig"].get("PortBindings"),"CLONE_DB_PORT_EXPOSURE")
        # Only a streaming logical read from the live DEV database; no host copy, no source volume mount.
        with (root/"private-restore.log").open("wb") as log:
            src=subprocess.Popen(["docker","exec","desifaces-db","sh","-ec",
                'export PGOPTIONS="-c default_transaction_read_only=on"; exec pg_dump -Fc --no-owner --no-privileges -U "$POSTGRES_USER" -d "$POSTGRES_DB"'],
                stdout=subprocess.PIPE,stderr=log)
            try:
                dst=subprocess.Popen(["docker","exec","-i",db,"pg_restore","--exit-on-error","--single-transaction",
                    "--no-owner","--no-privileges","-U","desifaces_admin","-d",dbname],
                    stdin=src.stdout,stdout=log,stderr=log)
                src.stdout.close()
                try: rc=dst.wait(timeout=900)
                except BaseException:
                    dst.kill();dst.wait();raise
                s=src.wait(timeout=60)
                need(rc==0 and s==0,"DEV_READONLY_CLONE_RESTORE_FAILED")
            finally:
                if src.poll() is None:src.kill();src.wait()
        # Independent marker checked by the runner before its first DB mutation.
        marker="CREATE TABLE public.stripe_certification_boundary (token text PRIMARY KEY); INSERT INTO public.stripe_certification_boundary VALUES ('"+token+"');"
        command("docker","exec","-i",db,"psql","-X","-v","ON_ERROR_STOP=1","-U","desifaces_admin","-d",dbname,data=marker.encode())
        emit("DEV_READONLY_CLONE_RESTORE")
        # No port mapping, no production volumes, no shared DEV network. TTY
        # only for presenting sandbox URLs and accepting completion acknowledgements.
        p=subprocess.run(["docker","run","--rm",*([] if resume else ["-it"]),"--name",runner,"--label",label,"--network",net,
            "--env-file",str(appfile),"--workdir","/tmp","--entrypoint","python",
            "--mount","type=bind,source="+str(Path(__file__).resolve())+",target=/opt/stripe-cert.py,readonly",
            "--mount","type=bind,source="+str(outdir)+",target=/cert-result",
            IMAGE,"-u","/opt/stripe-cert.py","--inside"])
        need(p.returncode==0,"SANDBOX_E2E_GATE_FAILED")
        report=json.loads((outdir/"result.json").read_text())
        need(report.get("status")=="PASS" and report.get("sandbox_account")==ACCOUNT
             and report.get("candidate_image")==IMAGE and report.get("delivery")=="AUTHENTIC_PROVIDER_EVENT_LOCAL_SIGNED_REPLAY"
             and report.get("production_activation_allowed") is False,"SANDBOX_REPORT_INVALID")
        if resume:
            need(report.get("scope")=="REFUND_RESUME" and report.get("provider_writes") is False
                 and "REAL_TEST_REFUND_REVIEW_NO_CREDIT_REVERSAL" in report.get("stages",[]),"REFUND_RESUME_REPORT_INVALID")
            emit("SANDBOX_REFUND_RESUME_RECEIPT",str(outdir/"result.json"))
        else:
            emit("SANDBOX_E2E_RECEIPT",str(outdir/"result.json"))
    finally:
        for f in (appfile,dbfile):
            f.unlink(missing_ok=True)
        remove_owned(runner)
        remove_owned(db)
        n=command("docker","network","inspect",net,check=False)
        if n.returncode==0:
            need(json.loads(n.stdout)[0]["Labels"].get("desifaces.stripe.certification")==token,"NETWORK_CLEANUP_OWNERSHIP")
            command("docker","network","rm",net)
        need(inspect("df-svc-pricing")["Id"]==running["Id"] and inspect("desifaces-db")["Id"]==source_db["Id"],
             "DEV_CONTAINER_IDENTITY_DRIFT")
        emit("DISPOSABLE_DEV_CONTAINERS_REMOVED")
        emit("DEV_LIVE_PRICING_MODIFIED","NO")
        emit("PRODUCTION_MODIFIED","NO")
        emit("LIVE_GATEWAY_ACTIVATION","NOT_PERFORMED")

async def inside():
    import asyncpg
    import httpx
    import jwt
    from urllib.parse import urlsplit
    from app.config import settings
    from app.db import ensure_db_pool, close_db_pool
    from app.main import create_app
    from app.services.gateways.stripe_gateway import StripeGateway, StripeGatewayError
    from app.api.routes import payment_webhooks as webhooks
    from app.api.routes import payments
    resume=json.loads(os.environ.get("STRIPE_CERT_RESUME_SESSIONS","[]"))
    if resume:
        # Apply to all instances, including the real app's webhook gateway:
        # the resumed test is strictly read-only against Stripe.
        original_request=StripeGateway._request
        async def readonly_request(self,method,path,**kwargs):
            need(method.upper()=="GET","REFUND_RESUME_STRIPE_WRITE_BLOCKED")
            return await original_request(self,method,path,**kwargs)
        StripeGateway._request=readonly_request
    gw=StripeGateway()
    token=os.environ["STRIPE_CERT_TOKEN"]
    dbname=os.environ["STRIPE_CERT_DB"]
    dsn=os.environ["DATABASE_URL"]
    need(re.fullmatch("[a-f0-9]{12}",token) and dbname=="stripe_cert_"+token
         and urlsplit(dsn).hostname=="stripe-cert-db" and urlsplit(dsn).path=="/"+dbname
         and settings.DATABASE_URL==dsn and gw.secret_key.startswith(("sk_test_","rk_test_"))
         and os.environ["STRIPE_CERT_SANDBOX_ACCOUNT"]==ACCOUNT
         and ACCOUNT!=LIVE and gw.is_enabled() and gw.api_version=="2025-03-31.basil",
         "ISOLATED_RUNTIME_REQUIRED")
    for f,sha in BLOBS.items():
        need(blob((Path("/app/app")/f).read_bytes())==sha,"RUNTIME_BLOB_DRIFT")
    acct=await gw._request("GET","/v1/account")
    need(acct["id"]==ACCOUNT,"SANDBOX_ACCOUNT_MISMATCH")
    endpoints=await gw._request("GET","/v1/webhook_endpoints",params={"limit":100})
    need(not endpoints["data"] and endpoints["has_more"] is False,"SANDBOX_WEBHOOK_DESTINATION_PRESENT")
    await gw._request("GET","/v1/events",params={"limit":1})
    need(not webhooks._notifications_base_url() and not payments._notifications_base_url(),"NOTIFICATIONS_NOT_ISOLATED")
    catalog=json.loads(os.environ["STRIPE_CERT_CATALOG"])
    need(len(catalog)==14,"CATALOG_COUNT")
    for k,r in catalog.items():
        v=await gw._request("GET","/v1/prices/"+r["price_id"])
        need(v["livemode"] is False and v["active"] is True and v["unit_amount"]==r["amount_minor"]
             and v["currency"]==r["currency"].lower() and v["product"]==r["product_id"]
             and (v.get("metadata") or {}).get("desifaces_release")==MARKER
             and (v.get("metadata") or {}).get("catalog_key")==k
             and (v.get("recurring") or {}).get("interval")==r["interval"],"SANDBOX_PRICE_CHANGED")
    passed("REAL_TEST_ACCOUNT_AND_ALL_14_PRICES")
    conn=await asyncpg.connect(dsn,command_timeout=30)
    uid=uuid4()
    start=int(time.time())-5
    step="PREPARATION"
    prior_topup=prior_pro=prior_sub=None
    try:
        if resume:
            need(len(resume)==2 and len(set(resume))==2 and all(re.fullmatch(r"cs_test_[A-Za-z0-9]+",x) for x in resume),
                 "RESUME_TEST_SESSION_IDS")
            prior_topup=await gw.retrieve_checkout_session(resume[0])
            prior_pro=await gw.retrieve_checkout_session(resume[1])
            md=prior_topup.get("metadata") or {}
            uid=UUID(md["df_user_id"])
            order=UUID(md["df_wallet_order_id"])
            customer=prior_topup.get("customer")
            need(prior_topup["livemode"] is False and prior_pro["livemode"] is False
                 and prior_topup["status"]==prior_pro["status"]=="complete"
                 and prior_topup["payment_status"]==prior_pro["payment_status"]=="paid"
                 and prior_topup["mode"]=="payment" and prior_pro["mode"]=="subscription"
                 and prior_topup["client_reference_id"]==str(order) and md["df_order_type"]=="wallet_topup"
                 and md["df_pack_code"]=="PACK_USD_1000" and md["df_credits_to_grant"]=="1000"
                 and (prior_pro.get("metadata") or {}).get("df_user_id")==str(uid)
                 and (prior_pro.get("metadata") or {}).get("df_plan_code")=="pro_monthly_v1"
                 and prior_pro.get("customer")==customer and re.fullmatch(r"cus_[A-Za-z0-9]+",customer or ""),
                 "RESUME_PAID_SESSION_BINDING")
            customer_obj=await gw.retrieve_customer(customer)
            need(customer_obj.get("livemode") is False and customer_obj.get("id")==customer
                 and (customer_obj.get("metadata") or {}).get("df_user_id")==str(uid),"RESUME_CUSTOMER_BINDING")
            prior_sub=await gw.retrieve_subscription(prior_pro["subscription"])
            subcustomer=prior_sub.get("customer")
            if isinstance(subcustomer,dict):subcustomer=subcustomer.get("id")
            need(prior_sub.get("livemode") is False and subcustomer==customer
                 and (prior_sub.get("metadata") or {}).get("df_user_id")==str(uid)
                 and prior_sub.get("status")=="active" and prior_sub.get("cancel_at_period_end") is True
                 and len(prior_sub["items"]["data"])==1
                 and prior_sub["items"]["data"][0]["price"]["id"]==catalog["business_monthly_v1:USD"]["price_id"]
                 and (prior_sub.get("latest_invoice") or {}).get("status")=="paid",
                 "RESUME_BUSINESS_CANCELLATION_BINDING")
            start=min(prior_topup["created"],prior_pro["created"])-5
            passed("PRIOR_SANDBOX_PAID_SESSIONS_AND_BUSINESS_CANCELLATION_VERIFIED")
        need(await conn.fetchval("SELECT current_database()")==dbname and
             await conn.fetchval("SELECT token FROM public.stripe_certification_boundary")==token,"CLONE_DB_BOUNDARY")
        # Only replace provider identifiers in isolated pricing catalog; monetary and credit values
        # must exactly match the actual certified USD/INR price rows, never adjust them to pass.
        async with conn.transaction():
            for k,r in catalog.items():
                if r["interval"]:
                    found=await conn.fetch("""SELECT price_money,interval_code FROM pricing_plan_prices
                        WHERE plan_code=$1 AND upper(currency)=$2 AND is_active AND is_public AND self_serve AND NOT contact_sales""",r["code"],r["currency"])
                    need(found and all(Decimal(str(x["price_money"]))*100==r["amount_minor"] for x in found),"DEV_PLAN_AMOUNT_DRIFT:"+k)
                    await conn.execute("""UPDATE pricing_plan_prices SET stripe_price_id=$3,
                        metadata_json=coalesce(metadata_json,'{}'::jsonb)||jsonb_build_object('stripe_price_id',$3::text)
                        WHERE plan_code=$1 AND upper(currency)=$2 AND is_active AND is_public AND self_serve AND NOT contact_sales""",
                        r["code"],r["currency"],r["price_id"])
                else:
                    found=await conn.fetch("""SELECT price_money,credits FROM pricing_credit_packs
                        WHERE upper(code)=upper($1) AND upper(currency)=$2 AND is_active""",r["code"],r["currency"])
                    need(found and all(Decimal(str(x["price_money"]))*100==r["amount_minor"] and int(x["credits"])==r["credits"] for x in found),
                         "DEV_PACK_AMOUNT_OR_CREDITS_DRIFT:"+k)
                    await conn.execute("""UPDATE pricing_credit_packs SET metadata_json=
                        coalesce(metadata_json,'{}'::jsonb)||jsonb_build_object('stripe_price_id',$3::text,
                        'stripe_account_id',$4::text,'stripe_mode','test')
                        WHERE upper(code)=upper($1) AND upper(currency)=$2 AND is_active""",r["code"],r["currency"],r["price_id"],ACCOUNT)
            # Never reuse an existing DEV user or identify them to Stripe.
            await conn.execute("""INSERT INTO core.users(id,email,password_hash,full_name,tier,is_active,is_email_verified,country_code)
                VALUES($1,$2,$3,'Stripe certification','free',true,true,'US')""",
                uid,"cert-"+uid.hex+"@example.invalid","!sandbox-disabled-"+secrets.token_hex(32))
        passed("CLONE_CATALOG_MAPPING_AND_SYNTHETIC_USER")
        pool=await ensure_db_pool()
        # ASGITransport invokes the actual FastAPI application/routes/middleware and
        # auth dependency. Deliberately no lifespan startup or background reconciler.
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app(),raise_app_exceptions=True),
                base_url="http://stripe-cert.invalid",timeout=90) as api:
            jwtkey=os.environ["JWT_SECRET"]
            def headers(country="US",valid=True):
                now=int(time.time())
                t=jwt.encode({"sub":str(uid),"iat":now,"exp":now+900,"iss":"desifaces","aud":"desifaces_clients"},
                    jwtkey if valid else "not-the-signing-key",algorithm="HS256")
                return {"Authorization":"Bearer "+t,"X-User-Id":str(uid),"X-Pricing-Country-Code":country}
            async def call(path,body=None,country="US",expected=200,valid=True):
                r=await api.request("GET" if body is None else "POST",path,json=body,headers=headers(country,valid))
                if r.status_code!=expected:
                    print("UNEXPECTED_HTTP_STATUS="+str(r.status_code)+":"+path,flush=True)
                    # detail may contain provider data; only print simple machine codes
                    try:
                        detail=r.json().get("detail")
                        if isinstance(detail,dict):detail=detail.get("code")
                        if isinstance(detail,str) and re.fullmatch("[a-zA-Z0-9_:-]{1,120}",detail):
                            emit("HTTP_ERROR_CODE",detail)
                    except Exception:pass
                    raise RuntimeError("CANDIDATE_HTTP_STATUS:"+path)
                return r.json()
            async def event(event_type,predicate):
                # Read only from dedicated sandbox. Never construct provider objects by hand.
                for _ in range(30):
                    page=await gw._request("GET","/v1/events",params={"type":event_type,"created[gte]":start,"limit":100})
                    need(page.get("has_more") is False,"EVENT_WINDOW_TOO_LARGE")
                    for e in page["data"]:
                        if e.get("livemode") is False and e.get("type")==event_type and predicate(e["data"]["object"]):
                            return e
                    await asyncio.sleep(2)
                raise RuntimeError("REAL_PROVIDER_EVENT_NOT_FOUND:"+event_type)
            async def deliver(e,expect=200,bad=False):
                raw=json.dumps(e,separators=(",",":"),ensure_ascii=False).encode()
                sig=signing(gw.webhook_secret,raw,int(time.time()))
                r=await api.post("/api/payments/webhooks/stripe",content=raw,
                    headers={"Content-Type":"application/json","Stripe-Signature":("t="+str(int(time.time()))+",v1="+"0"*64) if bad else sig})
                need(r.status_code==expect,"WEBHOOK_HTTP_"+str(r.status_code)+":"+e["type"])
                return r.json()
            async def inbox(e,status="processed",reason=None):
                row=await conn.fetchrow("SELECT process_status,failure_reason FROM payment_gateway_webhook_events WHERE gateway_event_id=$1",e["id"])
                need(row and row["process_status"]==status and row["failure_reason"]==reason,"WEBHOOK_INBOX_STATE:"+e["type"])
            async def replay(e,reason=None):
                await deliver(e);await inbox(e,reason=reason)
                settled=await ledger()
                r=await deliver(e)
                need(r.get("duplicate") is True and await ledger()==settled,"WEBHOOK_DUPLICATE_NOT_DETECTED_OR_LEDGER_DRIFT")
            async def lots(bucket):
                return int(await conn.fetchval("""SELECT coalesce(sum(remaining_amount),0) FROM pricing_credit_lots
                    WHERE user_id=$1 AND bucket_type=$2 AND status='active'""",uid,bucket))
            async def ledger():
                rows=await conn.fetch("SELECT id,credits_delta FROM pricing_credit_ledger_events WHERE user_id=$1 ORDER BY id",uid)
                return [(str(x["id"]),str(x["credits_delta"])) for x in rows]
            async def order_status(order):
                return await conn.fetchrow("SELECT payment_state,fulfillment_state FROM payment_wallet_orders WHERE id=$1 AND user_id=$2",UUID(order),uid)
            async def subscription(sub):
                return await gw.retrieve_subscription(sub)
            async def local_plan(code,cap):
                v=await call("/api/payments/overview")
                need(v.get("plan_code")==code and int(v["credits"]["included_available"])==cap
                     and int(v["credits"]["wallet_available"])==1000,"BILLING_OVERVIEW_OR_CREDIT_PARITY")
                need(await lots("included")==cap and await lots("purchased")==1000,"CREDIT_LOT_PLAN_PARITY")
            async def paid_session(sid,mode,code):
                v=await gw.retrieve_checkout_session(sid)
                r=catalog[code+":USD"]
                need(v.get("id")==sid and v.get("livemode") is False and v.get("mode")==mode
                     and v.get("status")=="complete" and v.get("payment_status")=="paid"
                     and v.get("currency")=="usd" and v.get("amount_subtotal")==r["amount_minor"]
                     and v.get("amount_total")==r["amount_minor"]
                     and v.get("metadata",{}).get("df_user_id")==str(uid),"CHECKOUT_NOT_PAID_OR_AMOUNT_MISMATCH")
                lines=await gw._request("GET","/v1/checkout/sessions/"+sid+"/line_items",params={"limit":100})
                need(len(lines["data"])==1 and lines["has_more"] is False
                     and lines["data"][0]["price"]["id"]==r["price_id"],"CHECKOUT_PRICE_ID_MISMATCH")
                return v
            await call("/api/payments/overview",expected=401,valid=False)
            passed("ACTUAL_HTTP_JWT_AUTH_REJECTION")
            # Canonical resolver + actual catalog route for both currencies
            for country,currency in (("US","USD"),("IN","INR")):
                plans=await call("/api/payments/plans/catalog",country=country)
                packs=await call("/api/payments/topups/catalog",country=country)
                need(plans["currency"]==currency and packs["currency"]==currency,"CATALOG_CURRENCY")
                for k,row in catalog.items():
                    if row["currency"]!=currency:continue
                    if row["interval"]:
                        found=next((x for x in plans["items"] if x["plan_code"]==row["code"]),None)
                    else:
                        found=next((x for x in packs["items"] if x["pack_code"].upper()==row["code"].upper()),None)
                        need(found and found["amount_minor"]==row["amount_minor"] and found["credits_to_grant"]==row["credits"],"PACK_CATALOG_DRIFT")
                    need(found and found["stripe_price_id"]==row["price_id"],"CATALOG_PROVIDER_PRICE_DRIFT")
                passed("ACTUAL_CATALOG_"+currency)
            if resume:
                step="REFUND_RESUME_RECONSTRUCT"
                # The previous disposable DB was removed. Reconstruct only its
                # provider-bound synthetic user/customer/order, never a live DEV user.
                # The actual paid Checkout webhook creates the ledger and purchased lot.
                paid=await paid_session(resume[0],"payment","PACK_USD_1000")
                await paid_session(resume[1],"subscription","pro_monthly_v1")
                order=UUID(paid["metadata"]["df_wallet_order_id"])
                customer=paid["customer"]
                amount=catalog["PACK_USD_1000:USD"]["amount_minor"]
                need(await lots("purchased")==0,"RESUME_SYNTHETIC_WALLET_NOT_EMPTY")
                initial_ledger=await ledger()
                async with conn.transaction():
                    await conn.execute("""INSERT INTO payment_gateway_customers(user_id,gateway_provider,gateway_customer_id,is_default,created_at,updated_at)
                        VALUES($1,'stripe',$2,true,now(),now())""",uid,customer)
                    await conn.execute("""INSERT INTO payment_wallet_orders(id,user_id,order_type,currency,amount_minor,
                        credits_to_grant,gateway_provider,gateway_checkout_session_id,payment_state,fulfillment_state,
                        idempotency_key,metadata_json,created_at,updated_at)
                        VALUES($1,$2,'topup','USD',$3,1000,'stripe',$4,'pending','pending',$5,'{}'::jsonb,now(),now())""",
                        order,uid,amount,resume[0],token+"-resume-topup")
                    await conn.execute("""INSERT INTO payment_gateway_checkout_sessions(user_id,gateway_provider,
                        gateway_checkout_session_id,gateway_customer_id,mode,purpose,local_order_id,currency,amount_minor,
                        status,success_url,cancel_url,expires_at,idempotency_key,metadata_json,created_at,updated_at)
                        VALUES($1,'stripe',$2,$3,'payment','wallet_topup',$4,'USD',$5,'open',$6,$6,to_timestamp($7),$8,'{}'::jsonb,now(),now())""",
                        uid,resume[0],customer,str(order),amount,RET,paid["expires_at"],token+"-resume-topup")
                e=await event("checkout.session.completed",lambda v:v.get("id")==resume[0])
                await deliver(e,expect=400,bad=True)
                need(await lots("purchased")==0 and await ledger()==initial_ledger,"RESUME_INVALID_SIGNATURE_MUTATED_CREDITS")
                await replay(e)
                row=await order_status(str(order))
                need(row["payment_state"] in ("succeeded","paid","completed") and row["fulfillment_state"] in ("granted","fulfilled")
                     and await lots("purchased")==1000,"RESUME_TOPUP_SETTLEMENT")
                grant=await conn.fetchrow("""SELECT count(*) AS n,coalesce(sum(credits_delta),0) AS total FROM pricing_credit_ledger_events
                    WHERE user_id=$1 AND idempotency_key=$2""",uid,"wallet_topup_grant:"+str(order))
                need(int(grant["n"])==1 and int(grant["total"])==1000,"RESUME_TOPUP_LEDGER_GRANT")
                passed("REFUND_RESUME_REAL_TOPUP_RECONSTRUCTED")
                e=await event("customer.subscription.updated",lambda v:v.get("id")==prior_sub["id"] and v.get("cancel_at_period_end") is True)
                await replay(e)
                current=await call("/api/payments/subscriptions/current")
                need(current["cancel_at_period_end"] is True,"RESUME_CANCEL_NOT_SCHEDULED")
                await local_plan("business_monthly_v1",2000)
                passed("REFUND_RESUME_BUSINESS_ENTITLEMENT_RECONSTRUCTED")
                step="RISK_EVENT_RESUME"
                pi=paid["payment_intent"]
                need(re.fullmatch(r"pi_[A-Za-z0-9]+",pi or "") is not None,"RESUME_INTENT_ID")
                intent=await gw._request("GET","/v1/payment_intents/"+pi)
                charge=intent.get("latest_charge")
                need(intent.get("livemode") is False and intent.get("customer")==customer
                     and intent.get("id")==pi and intent.get("amount_received")==amount
                     and re.fullmatch(r"ch_[A-Za-z0-9]+",charge or "") is not None,"RESUME_INTENT_BINDING")
                charge_obj=await gw._request("GET","/v1/charges/"+charge)
                need(charge_obj.get("livemode") is False and charge_obj.get("id")==charge
                     and charge_obj.get("payment_intent")==pi and charge_obj.get("customer")==customer
                     and charge_obj.get("refunded") is True and charge_obj.get("amount_refunded")==amount,"RESUME_CHARGE_REFUND_BINDING")
                refunds=await gw._request("GET","/v1/refunds",params={"payment_intent":pi,"limit":100})
                need(refunds.get("has_more") is False and len(refunds["data"])==1
                     and refund_matches(refunds["data"][0],pi,charge,amount),"RESUME_REFUND_NOT_EXACT")
                passed("EXISTING_REAL_TEST_REFUND_VERIFIED_WITHOUT_NEW_REFUND")
                e=await event("charge.refunded",lambda v:v.get("id")==charge and v.get("payment_intent")==pi
                    and v.get("livemode") is False and v.get("amount_refunded")==amount and v.get("refunded") is True)
                # Check durable risk inbox and exact financial-state invariance.
                # Query the real resolver too so an unresolved lookup cannot masquerade as a linked review.
                context=await webhooks._stripe_risk_context(conn,gw=gw,event_type=e["type"],obj=e["data"]["object"])
                need(context.get("resolution")=="linked_local" and context.get("matched_local_topups")==1,
                     "RESUME_REFUND_OWNERSHIP_NOT_RESOLVED")
                async def snapshot():
                    return {table:await conn.fetchval("SELECT coalesce(jsonb_agg(to_jsonb(x) ORDER BY to_jsonb(x)::text),'[]'::jsonb) FROM "+table+" x WHERE user_id=$1",uid)
                        for table in ("payment_wallet_orders","payment_gateway_checkout_sessions","payment_plan_subscriptions",
                                      "billing_entitlements","pricing_credit_accounts","pricing_credit_lots","pricing_credit_ledger_events")}
                before=await snapshot()
                await replay(e,reason="stripe_risk_review_required")
                need(await snapshot()==before,"REFUND_REVIEW_MUTATED_FINANCIAL_STATE")
                await local_plan("business_monthly_v1",2000)
                passed("REAL_TEST_REFUND_REVIEW_NO_CREDIT_REVERSAL")
                report={"status":"PASS","scope":"REFUND_RESUME","provider_writes":False,
                    "candidate_image":IMAGE,"preparation_sha":PREP_SHA,"sandbox_account":ACCOUNT,
                    "delivery":"AUTHENTIC_PROVIDER_EVENT_LOCAL_SIGNED_REPLAY","actual_public_webhook_delivery":"NOT_TESTED",
                    "stages":STAGES,"prior_interactive_stages":"REPORTED_PASS_IN_PREVIOUS_TERMINAL_LOG",
                    "production_activation_allowed":False}
                p=Path("/cert-result/result.json")
                p.write_text(json.dumps(report,indent=2)+"\n");p.chmod(0o644)
                emit("SANDBOX_REFUND_RESUME","PASS")
                return
            step="EXPIRED_CHECKOUT"
            topup={"pack_code":"PACK_USD_1000","currency":"USD","success_url":RET,"cancel_url":RET}
            before=await ledger()
            initial=await lots("purchased")
            need(initial==0,"SYNTHETIC_WALLET_NOT_EMPTY")
            fail=await call("/api/payments/wallet/topups/create-checkout-session",{**topup,"idempotency_key":token+"-expired"})
            fs=fail["checkout_session_id"]
            need(fs.startswith("cs_test_"),"NOT_TEST_CHECKOUT")
            expired=await gw._request("POST","/v1/checkout/sessions/"+fs+"/expire",
                         idempotency_key=token+"-expire")
            need(expired.get("livemode") is False and expired.get("status")=="expired","CHECKOUT_NOT_EXPIRED")
            e=await event("checkout.session.expired",lambda v:v.get("id")==fs)
            await replay(e)
            row=await order_status(fail["wallet_order_id"])
            need(row["payment_state"]=="canceled" and row["fulfillment_state"]=="pending" and await ledger()==before
                 and await lots("purchased")==0,"EXPIRED_CHECKOUT_MUTATED_CREDITS")
            passed("REAL_EXPIRED_CHECKOUT_NO_CREDIT_GRANT")
            # Deterministic provider decline, separate from the hosted success flow.
            # Stripe does not allow direct confirmation of a Checkout-owned PaymentIntent.
            # Use a standalone synthetic intent and a fixture order in the disposable DB.
            step="DECLINED_PAYMENT_INTENT"
            customer=expired.get("customer")
            need(re.fullmatch(r"cus_[A-Za-z0-9]+",customer or "") is not None,"DECLINE_CUSTOMER_MISSING")
            current_customer=await gw.retrieve_customer(customer)
            need(current_customer.get("livemode") is False and current_customer.get("id")==customer,
                 "DECLINE_CUSTOMER_MODE")
            amount=catalog["PACK_USD_1000:USD"]["amount_minor"]
            pm=await gw._request("POST","/v1/payment_methods/pm_card_chargeCustomerFail/attach",
                form={"customer":customer},idempotency_key=token+"-decline-attach")
            pmid=pm.get("id")
            need(pm.get("livemode") is False and pm.get("customer")==customer
                 and re.fullmatch(r"pm_[A-Za-z0-9_]+",pmid or "") is not None,"DECLINE_TEST_METHOD_BINDING")
            try:
                intent=await gw._request("POST","/v1/payment_intents",form={
                    "amount":amount,"currency":"usd","customer":customer,"payment_method":pmid,
                    "payment_method_types":["card"],"metadata":{"df_certification_token":token}},
                    idempotency_key=token+"-decline-intent")
                pi=intent.get("id")
                need(intent.get("livemode") is False and intent.get("customer")==customer
                     and intent.get("amount")==amount and intent.get("currency")=="usd"
                     and intent.get("amount_received")==0
                     and (intent.get("metadata") or {}).get("df_certification_token")==token
                     and re.fullmatch(r"pi_[A-Za-z0-9]+",pi or "") is not None,"DECLINE_INTENT_BINDING")
                fixture_order=await conn.fetchval("""INSERT INTO payment_wallet_orders(
                    user_id,order_type,currency,amount_minor,credits_to_grant,gateway_provider,
                    gateway_payment_intent_id,payment_state,fulfillment_state,idempotency_key,metadata_json,created_at,updated_at)
                    VALUES($1,'topup','USD',$2,1000,'stripe',$3,'pending','pending',$4,
                    jsonb_build_object('stripe_certification_fixture',true),now(),now()) RETURNING id""",
                    uid,amount,pi,token+"-decline-fixture")
                try:
                    await gw._request("POST","/v1/payment_intents/"+pi+"/confirm",form={"payment_method":pmid},
                        idempotency_key=token+"-decline-confirm")
                except StripeGatewayError as exc:
                    # Inspect but never print the raw provider response.
                    code,sep,body=str(exc).partition(":")
                    need(sep and code=="stripe_http_402","DECLINE_UNEXPECTED_HTTP_ERROR")
                    error=json.loads(body).get("error") or {}
                    need(error.get("code")=="card_declined","DECLINE_UNEXPECTED_PROVIDER_ERROR")
                else:
                    raise RuntimeError("DECLINE_TEST_PAYMENT_UNEXPECTEDLY_SUCCEEDED")
                remote=await gw._request("GET","/v1/payment_intents/"+pi)
                need(declined_intent_matches(remote,pi,customer,amount,token),"DECLINE_INTENT_STATE")
                declined=await event("payment_intent.payment_failed",lambda v:declined_intent_matches(v,pi,customer,amount,token))
                await replay(declined)
                row=await order_status(str(fixture_order))
                need(row and row["payment_state"]=="failed" and row["fulfillment_state"]=="pending"
                     and await lots("purchased")==0 and await ledger()==before,"DECLINED_PAYMENT_MUTATED_CREDITS")
                passed("REAL_DECLINED_PAYMENT_NO_CREDIT_GRANT")
                canceled=await gw._request("POST","/v1/payment_intents/"+pi+"/cancel",idempotency_key=token+"-decline-cancel")
                need(canceled.get("livemode") is False and canceled.get("status")=="canceled"
                     and canceled.get("amount_received")==0,"DECLINE_INTENT_CLEANUP")
            finally:
                detached=await gw._request("POST","/v1/payment_methods/"+pmid+"/detach",idempotency_key=token+"-decline-detach")
                need(detached.get("livemode") is False and detached.get("customer") is None,"DECLINE_METHOD_CLEANUP")
            step="TOPUP_CHECKOUT"
            req={**topup,"idempotency_key":token+"-topup"}
            t=await call("/api/payments/wallet/topups/create-checkout-session",req)
            dup=await call("/api/payments/wallet/topups/create-checkout-session",req)
            sid=t["checkout_session_id"]
            need(sid.startswith("cs_test_") and dup["checkout_session_id"]==sid and dup["wallet_order_id"]==t["wallet_order_id"],"CHECKOUT_CREATE_IDEMPOTENCY")
            passed("REAL_CHECKOUT_CREATE_IDEMPOTENCY")
            print("\n[1/4] SANDBOX TOP-UP: open this test-only checkout. Use 4242 4242 4242 4242, future expiry and any CVC. The declined-payment test already ran automatically.\n"+
                validate_url(t["checkout_url"],"checkout.stripe.com"),flush=True)
            input("After test payment succeeds, press Enter: ")
            paid=await paid_session(sid,"payment","PACK_USD_1000")
            e=await event("checkout.session.completed",lambda v:v.get("id")==sid)
            await deliver(e,expect=400,bad=True)
            need(await lots("purchased")==0 and await ledger()==before,"BAD_SIGNATURE_MUTATED_CREDITS")
            passed("ACTUAL_WEBHOOK_INVALID_SIGNATURE_REJECTION")
            await replay(e)
            row=await order_status(t["wallet_order_id"])
            grant=await conn.fetchrow("""SELECT count(*) AS n,coalesce(sum(credits_delta),0) AS total FROM pricing_credit_ledger_events
                WHERE user_id=$1 AND idempotency_key=$2""",uid,"wallet_topup_grant:"+t["wallet_order_id"])
            need(row["payment_state"] in ("paid","succeeded","completed") and row["fulfillment_state"] in ("granted","fulfilled")
                 and int(grant["n"])==1 and int(grant["total"])==1000 and await lots("purchased")==1000,
                 "TOPUP_EXACTLY_ONCE_SETTLEMENT")
            passed("REAL_TOPUP_1000_CREDITS_AND_DUPLICATE_EVENT")
            step="NEW_SUBSCRIPTION"
            req={"plan_code":"pro_monthly_v1","success_url":RET,"cancel_url":RET,"idempotency_key":token+"-pro",
                 "credit_reset_acknowledged":True}
            s=await call("/api/payments/subscriptions/create-checkout-session",req)
            ss=s["checkout_session_id"]
            need(ss.startswith("cs_test_"),"NOT_TEST_SUBSCRIPTION_CHECKOUT")
            print("\n[2/4] SANDBOX PRO MONTHLY: open this test-only checkout and use the SAME test card.\n"+
                validate_url(s["checkout_url"],"checkout.stripe.com"),flush=True)
            input("After test subscription succeeds, press Enter: ")
            completed=await paid_session(ss,"subscription","pro_monthly_v1")
            sub=completed["subscription"]
            need(re.fullmatch("sub_[A-Za-z0-9]+",sub),"STRIPE_SUBSCRIPTION_ID")
            remote=await subscription(sub)
            inv=remote.get("latest_invoice") or {}
            need(remote["livemode"] is False and remote["status"]=="active" and inv.get("status")=="paid"
                 and inv.get("amount_paid")==catalog["pro_monthly_v1:USD"]["amount_minor"],"PRO_SUBSCRIPTION_NOT_PAID")
            # Real provider deliveries can be reordered; invoice first, then
            # subscription creation and Checkout completion must grant only once.
            e=await event("invoice.paid",lambda v:v.get("id")==inv["id"])
            await replay(e)
            already_granted=await ledger()
            e=await event("customer.subscription.created",lambda v:v.get("id")==sub)
            await replay(e)
            e=await event("checkout.session.completed",lambda v:v.get("id")==ss)
            await replay(e)
            need(await ledger()==already_granted,"SAME_SUBSCRIPTION_CYCLE_LEDGER_DRIFT")
            procap=await conn.fetchval("SELECT included_credit_cap FROM pricing_plan_credit_guardrails WHERE plan_code='pro_monthly_v1' AND is_active")
            need(int(procap)==500,"APPROVED_PRO_CAP_DRIFT")
            await local_plan("pro_monthly_v1",500)
            passed("REAL_PRO_SUBSCRIPTION_AND_500_INCLUDED_CREDITS")
            # Duplicate new subscription request cannot create a second subscription.
            await call("/api/payments/subscriptions/create-checkout-session",{**req,"idempotency_key":token+"-duplicate-sub"},expected=409)
            passed("ACTIVE_SUBSCRIPTION_DUPLICATE_CHECKOUT_BLOCKED")
            step="PORTAL_UPGRADE"
            upgrade={"return_url":RET,"target_plan_code":"business_monthly_v1"}
            await call("/api/payments/customer-portal/create-session",upgrade,expected=409)
            u=await call("/api/payments/customer-portal/create-session",{**upgrade,"credit_reset_acknowledged":True})
            print("\n[3/4] SANDBOX UPGRADE: review and confirm the Pro-to-Business monthly change in this test portal.\n"+
                validate_url(u["portal_url"],"billing.stripe.com"),flush=True)
            input("After the upgrade is confirmed, press Enter: ")
            remote=await subscription(sub)
            inv=remote.get("latest_invoice") or {}
            target=catalog["business_monthly_v1:USD"]["price_id"]
            need(remote["livemode"] is False and remote["status"]=="active" and len(remote["items"]["data"])==1
                 and remote["items"]["data"][0]["price"]["id"]==target and inv.get("status")=="paid"
                 and int(inv.get("amount_paid") or 0)>0,"UPGRADE_NOT_PAID")
            e=await event("customer.subscription.updated",lambda v:v.get("id")==sub and
                any(x.get("price",{}).get("id")==target for x in (v.get("items") or {}).get("data",[])))
            await replay(e)
            already_granted=await ledger()
            e=await event("invoice.paid",lambda v:v.get("id")==inv["id"])
            await replay(e)
            need(await ledger()==already_granted,"SAME_UPGRADE_CYCLE_LEDGER_DRIFT")
            cap=await conn.fetchval("SELECT included_credit_cap FROM pricing_plan_credit_guardrails WHERE plan_code='business_monthly_v1' AND is_active")
            need(int(cap)==2000,"APPROVED_BUSINESS_CAP_DRIFT")
            await local_plan("business_monthly_v1",2000)
            emit("SANDBOX_UPGRADE_PAID_MINOR_UNITS",int(inv["amount_paid"]))
            passed("REAL_PORTAL_UPGRADE_2000_INCLUDED_WALLET_PRESERVED")
            await call("/api/payments/customer-portal/create-session",{"return_url":RET,"target_plan_code":"pro_monthly_v1","credit_reset_acknowledged":True},expected=409)
            passed("PAID_DOWNGRADE_BLOCKED")
            step="CANCEL_AT_PERIOD_END"
            c=await call("/api/payments/subscriptions/cancel",{"return_url":RET})
            need(c.get("status")=="portal_required","CANCELLATION_PORTAL_REQUIRED")
            print("\n[4/4] SANDBOX CANCELLATION: open the management portal and schedule cancellation at period end.\n"+
                validate_url(c["portal_url"],"billing.stripe.com"),flush=True)
            input("After cancellation is scheduled, press Enter: ")
            remote=await subscription(sub)
            need(remote["livemode"] is False and remote["status"]=="active" and remote["cancel_at_period_end"] is True,"CANCELLATION_NOT_SCHEDULED")
            e=await event("customer.subscription.updated",lambda v:v.get("id")==sub and v.get("cancel_at_period_end") is True)
            await replay(e)
            current=await call("/api/payments/subscriptions/current")
            need(current["cancel_at_period_end"] is True,"LOCAL_CANCELLATION_NOT_SCHEDULED")
            await local_plan("business_monthly_v1",2000)
            passed("CANCELLATION_PERIOD_END_ENTITLEMENT_AND_WALLET_PRESERVED")
            step="RISK_EVENT"
            # One real test-mode refund of the synthetic top-up to exercise
            # charge.refunded. Policy is manual review only: never claw back.
            pi=paid["payment_intent"]
            need(re.fullmatch("pi_[A-Za-z0-9]+",pi),"TEST_PAYMENT_INTENT_MISSING")
            intent=await gw._request("GET","/v1/payment_intents/"+pi)
            charge=intent.get("latest_charge")
            need(intent["livemode"] is False and intent["customer"]==paid["customer"]
                 and re.fullmatch("ch_[A-Za-z0-9]+",charge),"TEST_REFUND_BINDING")
            before=await ledger()
            refund=await gw._request("POST","/v1/refunds",form={"payment_intent":pi},idempotency_key=token+"-test-refund")
            need(refund_matches(refund,pi,charge,catalog["PACK_USD_1000:USD"]["amount_minor"]),
                 "TEST_REFUND_NOT_SUCCEEDED")
            e=await event("charge.refunded",lambda v:v.get("id")==charge)
            await replay(e,reason="stripe_risk_review_required")
            need(await ledger()==before,"REFUND_REVIEW_MUTATED_LEDGER")
            await local_plan("business_monthly_v1",2000)
            passed("REAL_TEST_REFUND_REVIEW_NO_CREDIT_REVERSAL")
            report={"status":"PASS","candidate_image":IMAGE,"preparation_sha":PREP_SHA,"sandbox_account":ACCOUNT,
                    "delivery":"AUTHENTIC_PROVIDER_EVENT_LOCAL_SIGNED_REPLAY","actual_public_webhook_delivery":"NOT_TESTED",
                    "decline_test":"REAL_SANDBOX_PAYMENT_INTENT_WITH_ISOLATED_FIXTURE_ORDER",
                    "currency_payment_tested":"USD","catalog_currencies_tested":["USD","INR"],
                    "stages":STAGES,"production_activation_allowed":False}
            p=Path("/cert-result/result.json")
            p.write_text(json.dumps(report,indent=2)+"\n")
            # Host directory is mode 0700, this receipt contains no secrets.
            p.chmod(0o644)
            emit("SANDBOX_PAYMENT_E2E","PASS")
    except Exception:
        emit("FAILED_E2E_STAGE",step)
        raise
    finally:
        await conn.close()
        await close_db_pool()

if __name__=="__main__":
    os.umask(0o077)
    a=argparse.ArgumentParser()
    a.add_argument("--self-test",action="store_true")
    a.add_argument("--inside",action="store_true")
    a.add_argument("--resume-refund",nargs=2,metavar=("TOPUP_SESSION","PRO_SESSION"))
    args=a.parse_args()
    try:
        if args.self_test:self_test()
        elif args.inside:asyncio.run(inside())
        else:host_main(args.resume_refund)
    except Exception as exc:
        # Never print raw provider exceptions, DSNs, or keys.
        msg=str(exc)
        emit("SANDBOX_E2E_BLOCKED",msg if isinstance(exc,RuntimeError) and re.fullmatch(r"[A-Za-z0-9_:/.-]{1,200}",msg) else type(exc).__name__)
        sys.exit(1)
