#!/usr/bin/env python3
"""Read-only production billing audit and immutable image qualification.

All production account data stays on production. This does not run the new image
against a live DB, change entitlements, rotate keys, or create a Stripe object.
"""
import argparse
import ast
import asyncio
import hashlib
import json
import os
from pathlib import Path
import re
import runpy
import socket
import subprocess
import sys
import tempfile

HERE=Path(__file__).resolve().parent
HOME=Path.home()
PRICING="df-svc-pricing"
PROD_IMAGE="sha256:4c726164bb2d8b8f931e11097b39a50f5fa7d13ebb685a411444c29160b742fc"
PROD_BASE={
    "api/routes/payments.py":"d827480c78f0e41bbd5a949a09f9dda9810c1285",
    "api/routes/payment_webhooks.py":"760620018d3ca5dc9d6167bc95d12b6c18e80137",
    "services/gateways/stripe_gateway.py":"9bf8a002d12428fc60535e4f4f042e3f9e74be64",
    "services/payments/wallet_fulfillment_service.py":"b8c742dcba42ecbd3beb0d4834780fe3304b9b1f",
}
PROBE=r'''
import asyncio, json
from collections import Counter
from app.config import settings
from app.db import ensure_db_pool
from app.api.routes import payments as p
from app.services.gateways.stripe_gateway import StripeGateway, StripeGatewayError

ACTIVE_SQL="""(subscription_state IN ('trialing','active','past_due','unpaid','paused','incomplete')
                  OR entitlement_state IN ('active','grace'))"""
async def main():
    # Use only the active production Stripe key, never print/transfer it.
    gw=StripeGateway()
    assert gw.is_enabled() and p._stripe_live(gw)
    account=await gw._request("GET","/v1/account")
    assert account.get("id")=="acct_1TIIxvPA22bn06oY" and account.get("charges_enabled") is True
    pool=await ensure_db_pool()
    async with pool.acquire() as conn:
        async with conn.transaction(readonly=True):
            target=await conn.fetch("select id from core.users where lower(full_name)=lower($1)",target_name)
            rows=await conn.fetch("select user_id,gateway_provider,gateway_customer_id,gateway_subscription_id,"
                "plan_code,subscription_state,entitlement_state,(current_period_end<now()) as period_ended,"
                "metadata_json->>'livemode' as recorded_livemode "
                "from payment_plan_subscriptions where gateway_provider='stripe' and "+ACTIVE_SQL+
                " order by user_id,gateway_subscription_id")
            targets={str(r["id"]) for r in target}
            evidence={}
            for uid in {r["user_id"] for r in rows}|{r["id"] for r in target}:
                ent=await p.fetch_effective_billing_entitlement(conn,user_id=uid)
                ranked=await p._get_latest_subscription_row(conn,user_id=uid)
                rails=await conn.fetch("select gateway_provider,plan_code,subscription_state,entitlement_state,"
                    "(current_period_end<now()) as period_ended from payment_plan_subscriptions where user_id=$1 and "
                    +ACTIVE_SQL+" order by gateway_provider,plan_code",uid)
                # No customer identifier, user id, email, payment ids or metadata in output.
                evidence[str(uid)]={"entitlement_provider":p._entitlement_provider(ent) or "unknown",
                    "entitlement_plan":ent.get("plan_code") if ent else None,
                    "currently_selected_provider":p._subscription_provider(ranked) or "unknown",
                    "currently_selected_plan":ranked.get("plan_code") if ranked else None,
                    "active_rails":[dict(r) for r in rails]}
    await pool.close()

    async def lookup(row):
        sid=str(row["gateway_subscription_id"] or "")
        cid=str(row["gateway_customer_id"] or "")
        if not sid.startswith("sub_") or not cid.startswith("cus_"):return "INVALID_REFERENCE"
        try:
            sub=await gw.retrieve_subscription(sid)
        except StripeGatewayError as exc:
            code=str(exc).split(":",1)[0]
            return code if code in {"stripe_http_404","stripe_http_403","stripe_http_401","stripe_http_429","stripe_http_503"} else "REMOTE_ERROR"
        except Exception:return "REMOTE_ERROR"
        customer=sub.get("customer")
        if isinstance(customer,dict):customer=customer.get("id")
        owner=str((sub.get("metadata") or {}).get("df_user_id") or "")
        if sub.get("id")!=sid or sub.get("livemode") is not True or customer!=cid or (owner and owner!=str(row["user_id"])):
            return "REMOTE_IDENTITY_MISMATCH"
        try: await p._validate_stripe_customer(gw,cid,row["user_id"])
        except Exception:return "CUSTOMER_VERIFICATION_FAILED"
        status=sub.get("status")
        return "VERIFIED_"+status if status in {"active","trialing","past_due","unpaid","paused","canceled","incomplete","incomplete_expired"} else "UNKNOWN_REMOTE_STATE"

    result=[]
    for r in rows:
        item=dict(evidence[str(r["user_id"])])
        item.update({"target_account":len(targets)==1 and str(r["user_id"]) in targets,
                     "local_stripe_plan":r["plan_code"],"local_stripe_state":r["subscription_state"],
                     "local_period_ended":r["period_ended"],
                     "recorded_mode":r["recorded_livemode"] if r["recorded_livemode"] in ("true","false") else "unknown",
                     "live_lookup":await lookup(r)})
        result.append(item)
    out={"target_match_count":len(targets),
         "target_authority":evidence[next(iter(targets))] if len(targets)==1 else None,
         "active_local_stripe_records":len(rows),
         "live_lookup_counts":dict(Counter(x["live_lookup"] for x in result)),
         "record_results":result}
    print("RECONCILIATION_EVIDENCE="+json.dumps(out,default=str,sort_keys=True),flush=True)
asyncio.run(main())
'''

def need(ok,code):
    if not ok:raise RuntimeError(code)
def run(*args,data=None,timeout=120):
    p=subprocess.run(args,input=data,stdout=subprocess.PIPE,stderr=subprocess.PIPE,timeout=timeout)
    need(p.returncode==0,"COMMAND_FAILED:"+str(args[0])+":"+str(p.returncode))
    return p.stdout
def inspect(d,name):return json.loads(run(*d,"inspect",name))[0]
def live(d):
    return {n:inspect(d,n)["Id"] for n in run(*d,"ps","--format","{{.Names}}").decode().splitlines()}
def emit(k,v="PASS"):
    print(k+"="+(v if isinstance(v,str) else json.dumps(v,sort_keys=True)),flush=True)

def self_test():
    compile(PROBE,"<read-only-reconciliation-probe>","exec")
    need("conn.transaction(readonly=True)" in PROBE,"READONLY_DB_GUARD")
    need("gw._request(\"GET\",\"/v1/account\")" in PROBE,"LIVE_ACCOUNT_GET")
    for x in ("create_customer(", "create_billing_portal_session(", "reactivate_subscription(", "conn.execute("):
        need(x not in PROBE,"UNEXPECTED_MUTATION")
    emit("RECONCILIATION_RUNNER_SELF_TEST")

def execute(role,source):
    host=socket.gethostname().split(".")[0]
    need(host==("desifaces-dev" if role=="dev" else "desifaces-clean-os-20261110"),"WRONG_HOST")
    q=runpy.run_path(str(HERE/"qualify-production-stripe.py"))
    d=("docker",) if role=="dev" else ("sudo","-n","docker")
    current=inspect(d,PRICING)
    need(current["State"]["Running"],"PRICING_NOT_RUNNING")
    before=live(d)
    if role=="prod":
        journal=json.loads((HOME/"desifaces-production-activation-y998arw3/journal.json").read_text())
        expected={n:x["id"] for n,x in journal["new"].items()}|journal["data_ids"]
        need(journal["phase"]=="ACTIVE" and len(expected)==29 and expected==before and current["Image"]==PROD_IMAGE,
             "PRODUCTION_BASELINE_DRIFT")
        q["verify_runtime"].__globals__["BASE"]=PROD_BASE
    q["verify_runtime"](d,PRICING,current)
    root=Path(tempfile.mkdtemp(prefix="desifaces-subscription-authority-"+role+"-",dir=HOME))
    emit("QUALIFICATION_DIRECTORY",str(root))
    if role=="prod":
        # Exact display name from the signed-in UI. Do not guess identity if not unique.
        # Output contains only provider, plan, state, period age and aggregate lookup classes.
        script="target_name="+repr("Apple IAP Test User")+"\n"+PROBE
        raw=run(*d,"exec","-i",PRICING,"python","-",data=script.encode(),timeout=240).decode()
        lines=[l for l in raw.splitlines() if l.startswith("RECONCILIATION_EVIDENCE=")]
        need(len(lines)==1,"READONLY_PROBE_EVIDENCE_MISSING")
        evidence=json.loads(lines[0].split("=",1)[1])
        (root/"readonly-reconciliation-evidence.json").write_text(json.dumps(evidence,indent=2))
        emit("READONLY_RECONCILIATION_EVIDENCE",evidence)
        emit("TARGET_ACCOUNT_UNIQUE_BY_DISPLAY_NAME",evidence["target_match_count"]==1)
    # Build candidate on existing exact local image using Git-controlled source.
    # Ephemeral test container is network-none; no live database or credentials.
    im,blobs=q["build_and_test"](d,current,source.resolve(),root,HERE/"test_stripe_boundary.py")
    need(live(d)==before,"RUNNING_CONTAINER_IDENTITY_DRIFT")
    receipt={"role":role,"parent_image":current["Image"],"parent_container":current["Id"],
             "image":im,"source_blobs":blobs,"boundary_tests":"PASS","activation_allowed":False}
    if role=="prod":receipt["read_only_evidence"]=evidence
    path=root/"qualification-receipt.json"
    path.write_text(json.dumps(receipt,indent=2))
    emit("QUALIFICATION_RECEIPT",str(path))
    emit("RUNNING_CONTAINERS_UNCHANGED")
    emit("LIVE_DATABASE_MODIFIED","NO")
    emit("STRIPE_WRITE_OR_PAYMENT","NO")
    emit("ACTIVATION","NOT_PERFORMED")

if __name__=="__main__":
    os.umask(0o077)
    ap=argparse.ArgumentParser()
    ap.add_argument("--self-test",action="store_true")
    ap.add_argument("--role",choices=["dev","prod"])
    ap.add_argument("--source",type=Path)
    args=ap.parse_args()
    try:
        if args.self_test:self_test()
        else:
            need(args.role and args.source,"ROLE_AND_SOURCE_REQUIRED")
            self_test()
            execute(args.role,args.source)
    except Exception as exc:
        # Only top-level reviewed error code or exception class, never raw secrets.
        msg=str(exc)
        print("QUALIFICATION_BLOCKED="+(msg if re.fullmatch(r"[A-Z0-9_:./-]+",msg) else type(exc).__name__),flush=True)
        sys.exit(1)
